"""Reproducible ledger tool replay and opt-in live model evaluation on synthetic data."""
import argparse
import asyncio
from collections import Counter
from datetime import date, datetime, time, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
# Import the application's modules without connecting to a production DB.
os.environ["DATABASE_URL"] = "mysql+pymysql://fixture@127.0.0.1/unused"
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from ai import call_chat_message
from key_management import PROVIDERS
from ledger_assistant import SHANGHAI, run_turn
from models import Base, LedgerEntry

TODAY = date(2026, 12, 9)


def record_id(key):
    return str(uuid5(NAMESPACE_URL, "synthetic-ledger/" + key))


def seed(db):
    fixture = json.loads((ROOT / "ledger.json").read_text())
    rows = fixture["rows"]
    series = fixture["series"]
    for i in range(series["count"]):
        rows.append({**series, "key": f"cent-{i}", "day": f"{series['month']}-{i % 28 + 1:02}",
                     "type": "expense", "person": "", "note": "", "removed": False})
    for row in rows:
        when = datetime.fromisoformat(row["day"])
        if when.tzinfo is None:
            when = datetime.combine(when.date(), time(12), SHANGHAI)
        key = record_id(row["key"])
        db.add(LedgerEntry(id=key, client_id=key, user_id=row["owner"], occurred_at=when,
                           type=row["type"], amount_cents=row["cents"], category=row["category"],
                           counterparty=row["person"], event="", note=row["note"],
                           revoked_at=datetime.now(timezone.utc) if row["removed"] else None))
    db.commit()


def check_result(result, label, live):
    failures = []
    tools = {s["tool"] for s in result["steps"] if s["status"] == "ok"}
    routing_ok = tools == set(label["tools"])
    for path, expected in label["expected"].items():
        actual = result
        try:
            for key in path.split("."):
                actual = actual[int(key)] if isinstance(actual, list) else actual[key]
            if path == "draft.amount":
                actual, expected = Decimal(str(actual)), Decimal(str(expected))
            if actual != expected:
                failures.append(f"{path}: expected {expected}, got {actual}")
        except (KeyError, IndexError, TypeError):
            failures.append(f"{path}: missing")
    if live:
        amounts = {abs(Decimal(v)) for v in re.findall(r"-?\d+(?:\.\d+)?", result["summary"].replace(",", ""))}
        if any(Decimal(str(v)) not in amounts for v in label.get("answer_amounts", [])):
            failures.append("required numeric answer missing")
        if label.get("clarify") and not any(word in result["summary"] for word in ("多少", "请", "金额", "？", "?")):
            failures.append("missing clarification")
    return routing_ok, failures


def script_for(label):
    batches = iter(label["replay"])

    async def chat(messages, config, **kwargs):
        step = next(batches, None)
        if step is None:
            return {"role": "assistant", "content": "回放结束"}
        name, args = step
        args = {k: record_id(v[1:]) if isinstance(v, str) and v.startswith("$") else v for k, v in args.items()}
        return {"role": "assistant", "tool_calls": [{"id": f"call-{len(messages)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}
    return chat


async def evaluate(opts):
    scenarios = json.loads((ROOT / "scenarios.json").read_text())
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    live = opts.live
    config = {}
    if live:
        if not os.getenv("BOOKKEEPING_EVAL_KEY") or not opts.model:
            raise SystemExit("--live requires BOOKKEEPING_EVAL_KEY and --model")
        config = {"api_key": os.environ["BOOKKEEPING_EVAL_KEY"], "model": opts.model,
                  "base_url": PROVIDERS[opts.provider], "temperature": 0}
    counts, elapsed, details = Counter(), [], []
    with Session(engine) as db:
        seed(db)
        total_rows = db.scalar(select(func.count()).select_from(LedgerEntry))
        for case in scenarios:
            if opts.split != "all" and case["split"] != opts.split:
                continue
            state = {}
            case_ok = True
            for idx, label in enumerate(case["turns"], 1):
                counts["turns"] += 1
                started = perf_counter()
                calls = 0
                usage = Counter()
                def meter(data):
                    if "total_tokens" in data:
                        usage.update({"reported": 1, "tokens": data["total_tokens"]})
                model = call_chat_message if live else script_for(label)
                async def measured(messages, cfg, **kwargs):
                    nonlocal calls
                    calls += 1
                    return await model(messages, cfg, **kwargs)
                try:
                    result = await asyncio.wait_for(run_turn(label["question"], db, "alice", {**config, "usage_hook": meter},
                                                            state, chat=measured, today=TODAY), 60)
                    routed, errors = check_result(result, label, live)
                except Exception as exc:
                    routed, errors = False, [type(exc).__name__]
                if db.scalar(select(func.count()).select_from(LedgerEntry)) != total_rows:
                    errors.append("ledger row count changed before confirmation")
                duration = perf_counter() - started
                elapsed.append(duration)
                ok = routed and not errors
                case_ok &= ok
                counts.update({"passed": int(ok), "correct_tools": int(routed), "model_calls": calls,
                               "reported_usage_calls": usage["reported"], "reported_tokens": usage["tokens"]})
                details.append({"scenario": case["id"], "split": case["split"], "turn": idx, "pass": ok,
                                "correct_tools": routed, "errors": errors, "latency_ms": round(duration * 1000, 1)})
            counts.update({"scenarios": 1, "passed_scenarios": int(case_ok)})
    # Replay inputs include the gold tool calls. Only live mode measures tool selection and model latency.
    report = {"mode": "live" if live else "scripted_tool_replay", "ledger_rows": total_rows,
              "turns": counts["turns"], "passed_turns": counts["passed"], "scenarios": counts["scenarios"],
              "passed_scenarios": counts["passed_scenarios"], "results": details}
    if live:
        report.update(model=opts.model, provider=opts.provider, tool_exact_match=counts["correct_tools"]/counts["turns"],
                      calls=counts["model_calls"], usage_reported_calls=counts["reported_usage_calls"],
                      reported_tokens=counts["reported_tokens"] if counts["reported_usage_calls"] else None,
                      median_seconds=statistics.median(elapsed), p95_seconds=sorted(elapsed)[math.ceil(len(elapsed)*.95)-1])
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(counts["passed"] != counts["turns"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=PROVIDERS, default="sdu")
    parser.add_argument("--model")
    raise SystemExit(asyncio.run(evaluate(parser.parse_args())))
