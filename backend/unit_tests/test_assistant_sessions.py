"""Normal HTTP entry point, signed continuation and read-only tools on an isolated DB."""
import json
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import ledger_assistant
from database import get_db
from key_management import cipher
from main import app
from models import Base, LoginSession, User, UserAPIKey, now
from security import token_hash


def one_call(name, args):
    async def chat(messages, config, **kwargs):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "已整理。"}
        return {"role": "assistant", "tool_calls": [{"id": "call1", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]}
    return chat


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("KEY_ENCRYPTION_SECRET", Fernet.generate_key().decode())
    with Session(engine) as db:
        for name in ("alice", "bob"):
            key = UserAPIKey(id=name, user_id=name, label=name, provider="sdu", model="test",
                             vision_model=None, suffix="fake", encrypted_key=cipher().encrypt(b"fake").decode())
            db.add_all([User(id=name, username=name, password_hash="unused", default_key_id=key.id), key,
                        LoginSession(token_hash=token_hash(name), user_id=name, expires_at=now() + timedelta(days=1))])
        db.commit()

    def session():
        with Session(engine) as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    # No application lifespan here: production startup explicitly verifies MySQL migration state.
    ledger_assistant._chat_hits.clear()
    http = TestClient(app)
    yield http
    ledger_assistant._chat_hits.clear()
    http.close()
    engine.dispose()


def send(client, question, context=None, owner="alice"):
    return client.post("/api/agent/chat", json={"question": question, "context": context},
                       headers={"Authorization": "Bearer " + owner})


def test_continuation_owner_draft_identity_and_discard(client, monkeypatch):
    fields = {"type": "expense", "category": "饮食", "amount": "30.50", "day": "2026-11-02"}
    def reply(action, data=None):
        args = {"action": action}
        if data:
            args["fields"] = data
        monkeypatch.setattr(ledger_assistant, "call_chat_message", one_call("draft_entry", args))
    reply("create", fields)
    first = send(client, "午饭30.50").json()
    assert send(client, "改金额", first["context"], "bob").status_code == 422
    assert send(client, "查询", first["context"][:-7]).status_code == 422
    reply("revise", {**fields, "amount": "20"})
    amended = send(client, "改成20", first["context"]).json()
    assert amended["draft"]["id"] == first["draft"]["id"]
    assert amended["draft"]["amount"] == "20"
    reply("discard")
    assert send(client, "取消", amended["context"]).json()["draft"] is None
    assert client.get("/api/ledger", headers={"Authorization": "Bearer alice"}).json() == []


@pytest.mark.parametrize("name,args", [
    ("query_ledger", {"user_id": "bob"}),
    ("compare_spending", {"baseline": {"start": "2026-11-02", "end": "2026-11-01"},
                          "current": {"start": "2026-12-01", "end": "2026-12-31"}}),
    ("compare_spending", {"baseline": {"start": "2026-10-01", "end": "2026-10-31"},
                          "current": {"start": "2026-12-01", "end": "2026-12-31"},
                          "exclude_id": "00000000-0000-0000-0000-000000000001"}),
    ("draft_entry", {"action": "create", "fields": {"type": "expense", "amount": "2.001",
                                                       "category": "其他", "day": "2026-11-02"}}),
    ("save_entry", {}),
])
def test_invalid_operations_return_no_ledger_result(client, monkeypatch, name, args):
    monkeypatch.setattr(ledger_assistant, "call_chat_message", one_call(name, args))
    result = send(client, "测试参数").json()
    assert [{k: step[k] for k in ("tool", "status")} for step in result["steps"]] == [{"tool": name, "status": "error"}]
    assert result["draft"] is None and "query" not in result and "comparison" not in result


def test_unauthenticated_cannot_start_session(client):
    assert client.post("/api/agent/chat", json={"question": "查账"}).status_code == 401


def test_chat_rate_limit_isolates_per_user(client, monkeypatch):
    monkeypatch.setattr(ledger_assistant, "CHAT_RATE_LIMIT", 2)
    monkeypatch.setattr(ledger_assistant, "CHAT_RATE_WINDOW", 60)
    async def ok_reply(messages, config, **kwargs):
        return {"role": "assistant", "content": "好的。"}
    monkeypatch.setattr(ledger_assistant, "call_chat_message", ok_reply)
    assert send(client, "你好", owner="alice").status_code == 200
    assert send(client, "你好", owner="alice").status_code == 200
    assert send(client, "你好", owner="alice").status_code == 429
    # Another account has its own quota bucket.
    assert send(client, "你好", owner="bob").status_code == 200
