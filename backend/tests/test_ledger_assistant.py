"""Exercise the normal authenticated API, including the real MySQL idempotent insert."""
from uuid import uuid4

import ledger_assistant
from test_query_agent import prepare, save, tool


def test_draft_revise_confirm_retry_and_account_boundary(client, account, monkeypatch):
    alice, bob = account(), account()
    for owner in (alice, bob):
        prepare(client, owner)
    save(client, alice, "1200.00", counterparty="小王")
    save(client, bob, "10000", counterparty="小王")
    fields = {"type": "expense", "category": "人情", "day": "2026-11-15", "amount": "800",
              "counterparty": "小王", "event": "婚礼"}
    def draft(action, values):
        msg = tool(action=action, fields=values)
        msg["tool_calls"][0]["function"]["name"] = "draft_entry"
        return msg
    final = {"role": "assistant", "content": "请核对结果。"}
    replies = iter([draft("create", fields), tool(person="小王", type="expense"), final,
                    draft("revise", {**fields, "amount": "600"}), final, tool(person="小王", type="expense"), final])
    async def model(*args, **kwargs):
        return next(replies)
    monkeypatch.setattr(ledger_assistant, "call_chat_message", model)
    def ask(text, context=None, owner=alice):
        return client.post("/api/agent/chat", headers=owner["headers"], json={"question": text, "context": context})
    first = ask("记一笔婚礼，算上这笔一共多少？").json()
    assert first["projection"]["projected_cents"] == 200000
    assert len(client.get("/api/ledger", headers=alice["headers"]).json()) == 1
    assert ask("查询", first["context"], bob).status_code == 422
    assert ask("查询", str(uuid4())).status_code == 422
    second = ask("改成600", first["context"]).json()
    assert second["draft"]["id"] == first["draft"]["id"]
    assert second["projection"]["projected_cents"] == 180000
    for _ in range(2):
        assert client.post("/api/ledger", headers=alice["headers"], json=[second["draft"]]).status_code == 200
    third = ask("确认后给小王的总支出？", second["context"]).json()
    assert third["query"]["expense_cents"] == 180000 and third["draft"] is None
    assert len(client.get("/api/ledger", headers=alice["headers"]).json()) == 2
