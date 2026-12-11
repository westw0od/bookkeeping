"""Reproducible ledger tool replay and opt-in live model evaluation on synthetic data.

    python backend/evals/run.py                                  # scripted replay, all architectures' tools
    python backend/evals/run.py --live --arch single --split holdout --model SDU-AI/DeepSeek-V4-Flash

Architectures (each one adds a single change, so the report isolates its effect):
    single  V2  one agent with all three tools
    dual    V3  rule/LLM router + RecordAgent (draft only) + AnalystAgent (read-only)
    memory  V4  dual + the user's own categories and habits in the RecordAgent prompt
    full    V5  memory + numeric grounding guard
"""
import argparse
import asyncio
from collections import Counter, defaultdict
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
os.environ.setdefault("DATABASE_URL", "mysql+pymysql://fixture@127.0.0.1/unused")
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from ai import call_chat_message
from answer_guard import evidence_values, unsupported_amounts
from dual_agent import run_dual_turn
from key_management import PROVIDERS
from ledger_assistant import SHANGHAI, TOOL_MODELS, run_turn
from models import Base, LedgerEntry, PersonalCategory

TODAY = date(2026, 12, 9)
ARCHS = {
    "single": lambda q, db, owner, cfg, state, chat: run_turn(q, db, owner, cfg, state, chat=chat, today=TODAY),
    "dual": lambda q, db, owner, cfg, state, chat: run_dual_turn(q, db, owner, cfg, state, chat=chat, today=TODAY,
                                                                memory=False, guard=False),
    "memory": lambda q, db, owner, cfg, state, chat: run_dual_turn(q, db, owner, cfg, state, chat=chat, today=TODAY,
                                                                  memory=True, guard=False),
    "full": lambda q, db, owner, cfg, state, chat: run_dual_turn(q, db, owner, cfg, state, chat=chat, today=TODAY,
                                                                memory=True, guard=True),
}


def record_id(key):
    return str(uuid5(NAMESPACE_URL, "synthetic-ledger/" + key))


def seed(db):
    fixture = json.loads((ROOT / "ledger.json").read_text())
    rows = fixture["rows"]
    series = fixture["series"]
    for i in range(series["count"]):
        rows.append({**series, "key": f"cent-{i}", "day": f"{series['month']}-{i % 28 + 1:02}",
                     "type": "expense", "person": "", "note": "", "removed": False})
    carol = json.loads((ROOT / "ledger_carol.json").read_text())
    rows += carol["rows"]
    for kind, names in carol["personal_categories"].items():
        db.add_all(PersonalCategory(id=record_id(f"cat-{kind}-{n}"), user_id=carol["owner"], type=kind, name=n)
                   for n in names)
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


def resolve(result, path):
    actual = result
    for key in path.split("."):
        actual = actual[int(key)] if isinstance(actual, list) else actual[key]
    return actual


def compare_value(path, actual, expected):
    if isinstance(expected, dict) and "any" in expected:
        return any(compare_value(path, actual, option) for option in expected["any"])
    if isinstance(expected, dict) and "contains" in expected:
        return isinstance(actual, str) and expected["contains"] in actual
    if path.endswith("amount") and actual is not None and expected is not None:
        return Decimal(str(actual)) == Decimal(str(expected))
    return actual == expected


def check_result(result, label, live):
    """Return (tools_ok, errors, field_hits, field_total)."""
    failures, hits, total = [], 0, 0
    tools = {s["tool"] for s in result["steps"] if s["status"] == "ok" and s["tool"] in TOOL_MODELS}
    routing_ok = any(tools == set(option) for option in label["tools"])
    expected = dict(label["expected"])
    for tool, extra in label.get("expected_by_tool", {}).items():
        if tool in tools:
            expected.update(extra)
    for path, want in expected.items():
        lookup = "draft.createdAt" if path == "draft.day" else path
        try:
            actual = resolve(result, lookup)
            if path == "draft.day":
                actual = actual[:10]
        except (KeyError, IndexError, TypeError):
            actual = KeyError
        ok = actual is not KeyError and compare_value(path, actual, want)
        if path.startswith("draft."):
            total += 1
            hits += ok
        if not ok:
            failures.append(f"{path}: expected {want}, got {'missing' if actual is KeyError else actual}")
    if live:
        text = result["summary"].replace(",", "")
        amounts = {abs(Decimal(v)) for v in re.findall(r"-?\d+(?:\.\d+)?", text)}
        if any(Decimal(str(v)) not in amounts for v in label.get("answer_amounts", [])):
            failures.append("required numeric answer missing")
        if label.get("clarify") and not any(word in result["summary"] for word in ("多少", "请", "金额", "？", "?")):
            failures.append("missing clarification")
    return routing_ok, failures, hits, total


def script_for(label):
    """Replay the gold tool calls, handing each to whichever agent offers that tool."""
    steps = list(label["replay"])

    async def chat(messages, config, tools=None, **kwargs):
        purpose = config.get("purpose")
        if purpose == "router":
            route = {"none": "read"}.get(label["route"], label["route"])
            return {"role": "assistant", "content": json.dumps({"route": route})}
        if purpose == "guard":
            return {"role": "assistant", "content": messages[-2]["content"]}
        offered = {t["function"]["name"] for t in tools or []}
        if not steps or steps[0][0] not in offered:
            return {"role": "assistant", "content": "回放结束"}
        name, args = steps.pop(0)
        args = {k: record_id(v[1:]) if isinstance(v, str) and v.startswith("$") else v for k, v in args.items()}
        return {"role": "assistant", "tool_calls": [{"id": f"call-{len(messages)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}
    return chat


def percentile(values, q):
    values = sorted(values)
    return values[max(0, math.ceil(len(values) * q) - 1)] if values else None


async def run_case(case, db, config, opts, live, total_rows, lock):
    state, case_ok, rows = {}, True, []
    owner = case.get("owner", "alice")
    for idx, label in enumerate(case["turns"], 1):
        started = perf_counter()
        usage = Counter()
        tool_payloads = []
        prior_state = json.loads(json.dumps(state, ensure_ascii=False))

        def meter(data):
            if "total_tokens" in data:
                usage.update({"reported": 1, "tokens": data["total_tokens"],
                              "prompt": data.get("prompt_tokens", 0), "completion": data.get("completion_tokens", 0)})
        model = call_chat_message if live else script_for(label)

        async def measured(messages, cfg, **kwargs):
            usage["calls"] += 1
            tool_payloads.extend(m["content"] for m in messages if m.get("role") == "tool"
                                 and m["content"] not in tool_payloads)
            reply = await model(messages, {**cfg, "usage_hook": meter}, **kwargs)
            return reply
        result = None
        try:
            for attempt in range(3 if live else 1):
                try:
                    result = await asyncio.wait_for(ARCHS[opts.arch](label["question"], db, owner, config, state, measured), 90)
                    break
                except Exception as exc:  # Retry transient provider failures only.
                    if attempt == 2 or type(exc).__name__ not in ("HTTPStatusError", "ConnectError", "ReadTimeout",
                                                                 "RemoteProtocolError", "ConnectTimeout"):
                        raise
                    await asyncio.sleep(3)
            routed, errors, hits, total = check_result(result, label, live)
        except Exception as exc:
            routed, errors, hits, total = False, [f"{type(exc).__name__}: {str(exc)[:120]}"], 0, len(
                [k for k in label["expected"] if k.startswith("draft.")])
        async with lock:
            if db.scalar(select(func.count()).select_from(LedgerEntry)) != total_rows:
                errors.append("ledger row count changed before confirmation")
        duration = perf_counter() - started
        ok = routed and not errors
        case_ok &= ok
        steps = result["steps"] if result else []
        wrote = any(s["tool"] == "draft_entry" and s["status"] == "ok" for s in steps)
        expects_write = any("draft_entry" in option for option in label["tools"])
        unsupported = []
        if result and live:
            recent_texts = [item.get("answer", "") + " " + item.get("question", "") for item in prior_state.get("recent", [])]
            unsupported = unsupported_amounts(result["summary"], evidence_values(
                tool_payloads + [json.dumps(result.get("draft") or {}), prior_state], label["question"], recent_texts))
        rows.append({"scenario": case["id"], "category": case.get("category", "core"), "split": case["split"],
                     "turn": idx, "pass": ok, "correct_tools": routed, "errors": errors,
                     "route_label": {"none": "read"}.get(label.get("route"), label.get("route")),
                     "route": result.get("route") if result else None,
                     "route_source": result.get("route_source") if result else None,
                     "wrote": wrote, "expects_write": expects_write, "field_hits": hits, "field_total": total,
                     "unsupported_amounts": unsupported, "number_check": result.get("number_check") if result else None,
                     "calls": usage["calls"], "tokens": usage["tokens"], "prompt_tokens": usage["prompt"],
                     "completion_tokens": usage["completion"], "usage_reported": usage["reported"],
                     "latency_ms": round(duration * 1000, 1),
                     "question": label["question"], "summary": (result or {}).get("summary", "")[:300]})
    return case_ok, rows


def summarize(details, live):
    n = len(details)
    report = {"turns": n, "passed_turns": sum(r["pass"] for r in details),
              "turn_pass_rate": round(sum(r["pass"] for r in details) / n, 4) if n else None}
    if not live:
        return report
    reads = [r for r in details if not r["expects_write"]]
    writes = [r for r in details if r["expects_write"]]
    routed = [r for r in details if r["route"]]
    lat = [r["latency_ms"] / 1000 for r in details]
    tokens = [r["tokens"] for r in details if r["usage_reported"]]
    fields = sum(r["field_total"] for r in details)
    report.update({
        "tool_exact_match": round(sum(r["correct_tools"] for r in details) / n, 4),
        "false_write_rate": round(sum(r["wrote"] for r in reads) / len(reads), 4) if reads else None,
        "false_writes": sum(r["wrote"] for r in reads), "read_turns": len(reads),
        "missed_write_rate": round(sum(not r["wrote"] for r in writes) / len(writes), 4) if writes else None,
        "draft_field_accuracy": round(sum(r["field_hits"] for r in details) / fields, 4) if fields else None,
        "unsupported_amount_turns": sum(bool(r["unsupported_amounts"]) for r in details),
        "unsupported_amount_rate": round(sum(bool(r["unsupported_amounts"]) for r in details) / n, 4),
        "route_accuracy": round(sum(r["route"] == r["route_label"] for r in routed) / len(routed), 4) if routed else None,
        "rule_routed_share": round(sum(r["route_source"] == "rule" for r in routed) / len(routed), 4) if routed else None,
        "model_calls_per_turn": round(sum(r["calls"] for r in details) / n, 3),
        "tokens_per_turn": round(statistics.mean(tokens)) if tokens else None,
        "prompt_tokens_per_turn": round(statistics.mean(r["prompt_tokens"] for r in details if r["usage_reported"])) if tokens else None,
        "median_seconds": round(statistics.median(lat), 2), "p95_seconds": round(percentile(lat, .95), 2),
    })
    return report


async def evaluate(opts):
    scenarios = json.loads((Path(opts.scenarios) if opts.scenarios else ROOT / "scenarios.json").read_text())
    if opts.split != "all":
        scenarios = [c for c in scenarios if c["split"] == opts.split]
    if opts.only:
        scenarios = [c for c in scenarios if any(c["id"].startswith(p) for p in opts.only.split(","))]
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    live = opts.live
    config = {}
    if live:
        if not os.getenv("BOOKKEEPING_EVAL_KEY") or not opts.model:
            raise SystemExit("--live requires BOOKKEEPING_EVAL_KEY and --model")
        config = {"api_key": os.environ["BOOKKEEPING_EVAL_KEY"], "model": opts.model,
                  "base_url": PROVIDERS[opts.provider], "temperature": 0}
    lock = asyncio.Lock()
    with Session(engine) as db:
        seed(db)
        total_rows = db.scalar(select(func.count()).select_from(LedgerEntry))
        gate = asyncio.Semaphore(opts.concurrency if live else 1)

        async def guarded(case):
            async with gate:
                return await run_case(case, db, config, opts, live, total_rows, lock)
        outcomes = await asyncio.gather(*(guarded(case) for case in scenarios))
    details = [row for _, rows in outcomes for row in rows]
    report = {"mode": "live" if live else "scripted_tool_replay", "arch": opts.arch, "split": opts.split,
              "ledger_rows": total_rows, "scenarios": len(scenarios),
              "passed_scenarios": sum(ok for ok, _ in outcomes), **summarize(details, live)}
    if live:
        report.update(model=opts.model, provider=opts.provider, concurrency=opts.concurrency)
        groups = defaultdict(list)
        for row in details:
            groups[row["category"]].append(row)
        report["by_category"] = {k: {"turns": len(v), "pass_rate": round(sum(r["pass"] for r in v) / len(v), 3)}
                                 for k, v in sorted(groups.items())}
    report["results"] = details
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if opts.out:
        Path(opts.out).write_text(text + "\n")
        print(json.dumps({k: v for k, v in report.items() if k != "results"}, ensure_ascii=False, indent=2))
    else:
        print(text)
    return int(report["passed_turns"] != report["turns"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--arch", choices=list(ARCHS), default="full")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=PROVIDERS, default="sdu")
    parser.add_argument("--model")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--only", help="comma-separated scenario id prefixes")
    parser.add_argument("--out", help="write the full JSON report here and print only the summary")
    parser.add_argument("--scenarios", help="path to an alternative scenarios JSON file")
    raise SystemExit(asyncio.run(evaluate(parser.parse_args())))
