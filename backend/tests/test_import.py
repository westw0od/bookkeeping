from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from sqlalchemy import select
from database import SessionLocal
from models import LedgerEntry
from models import ImportBatch, now

def document(**extra):
    return {"format": "bookkeeping.v1", "source": "历史人情账本", "records": [
        {"external_id": "gift-1", "date": "2026-10-01", "type": "expense", "amount": "500.00", "category": "人情", "counterparty": "张三", "event": "婚礼", "note": "随礼"},
        {"external_id": "gift-2", "date": "2026-11-01", "type": "income", "amount": "300.00", "category": "人情", "counterparty": "张三", "event": "生日", "note": "收到礼金"},
    ], **extra}

def test_preview_commit_retry_and_user_isolation(client, account):
    alice, bob = account(), account()
    body = document()
    preview = client.post("/api/ledger/import", headers=alice["headers"], json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["dry_run"] and preview.json()["new_count"] == 2
    assert preview.json()["income"] == 300 and preview.json()["expense"] == 500
    assert client.get("/api/ledger", headers=alice["headers"]).json() == []
    url = "/api/ledger/import?dry_run=false"
    first = client.post(url, headers=alice["headers"], json=body)
    assert first.status_code == 200 and first.json()["imported_count"] == 2
    repeat = client.post(url, headers=alice["headers"], json=body)
    assert repeat.json()["imported_count"] == 0 and repeat.json()["duplicate_count"] == 2
    rows = client.get("/api/ledger", headers=alice["headers"]).json()
    assert len(rows) == 2 and rows[0]["counterparty"] == "张三"
    assert "2026-11-01" in rows[0]["createdAt"]
    assert client.get("/api/ledger", headers=bob["headers"]).json() == []
    assert client.post(url, headers=bob["headers"], json=body).json()["imported_count"] == 2
    assert client.post(url, json=body).status_code == 401

def test_invalid_or_conflicting_batch_never_partly_imports_and_deleted_rows_stay_deleted(client, account):
    owner = account()
    body = document()
    url = "/api/ledger/import?dry_run=false"
    bad = document(records=[body["records"][0], {**body["records"][1], "amount": "-1"}])
    assert client.post(url, headers=owner["headers"], json=bad).status_code == 422
    assert client.get("/api/ledger", headers=owner["headers"]).json() == []
    assert client.post(url, headers=owner["headers"], json=body).status_code == 200
    rows = client.get("/api/ledger", headers=owner["headers"]).json()
    assert client.delete(f"/api/ledger/{rows[0]['id']}", headers=owner["headers"]).status_code == 200
    preview = client.post("/api/ledger/import", headers=owner["headers"], json=body).json()
    assert preview["removed_count"] == 1 and preview["duplicate_count"] == 1
    assert client.post(url, headers=owner["headers"], json=body).json()["imported_count"] == 0
    conflict = document(records=[{**body["records"][0], "external_id": "new-3"}, {**body["records"][1], "amount": "999.00"}])
    assert client.post(url, headers=owner["headers"], json=conflict).status_code == 409
    with SessionLocal() as db:
        assert len(db.scalars(select(LedgerEntry).where(LedgerEntry.user_id == owner["id"])).all()) == 2
    assert client.post(url, headers=owner["headers"], json=document(records=[body["records"][0]] * 2)).status_code == 422

def test_concurrent_imports_deduplicate_and_template_is_versioned(client, account):
    owner = account()
    assert client.get("/api/ledger/import/template", headers=owner["headers"]).json()["format"] == "bookkeeping.v1"
    def submit(_):
        response = client.post("/api/ledger/import?dry_run=false", headers=owner["headers"], json=document())
        assert response.status_code == 200, response.text
        return response.json()["imported_count"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        counts = list(pool.map(submit, range(3)))
    assert sum(counts) == 2
    assert len(client.get("/api/ledger", headers=owner["headers"]).json()) == 2


def test_undo_only_removes_fresh_records_in_that_batch(client, account):
    owner, other = account(), account()
    body = document()
    url = "/api/ledger/import?dry_run=false"
    # An earlier import contains one record. A later file overlaps it.
    old = client.post(url, headers=owner["headers"], json=document(records=[body["records"][0]])).json()
    preview = client.post("/api/ledger/import", headers=owner["headers"], json=body).json()
    assert preview["batch"] is None
    assert len(client.get("/api/ledger/import/batches", headers=owner["headers"]).json()) == 1
    latest = client.post(url, headers=owner["headers"], json=body).json()
    assert latest["imported_count"] == 1 and latest["duplicate_count"] == 1
    batch = latest["batch"]
    assert batch["imported_count"] == 1 and batch["can_undo"]
    repeat = client.post(url, headers=owner["headers"], json=body).json()
    assert repeat["batch"] is None and repeat["imported_count"] == 0
    assert len(client.get("/api/ledger/import/batches", headers=owner["headers"]).json()) == 2
    other_import = client.post(url, headers=other["headers"], json=body).json()
    undo = f"/api/ledger/import/batches/{batch['id']}/undo"
    assert client.post(undo, headers=other["headers"]).status_code == 404
    assert client.post(undo).status_code == 401
    assert client.get("/api/ledger/import/batches", headers=other["headers"]).json()[0]["id"] == other_import["batch"]["id"]
    result = client.post(undo, headers=owner["headers"])
    assert result.status_code == 200 and result.json()["revoked_count"] == 1
    assert not result.json()["batch"]["can_undo"]
    remaining = client.get("/api/ledger", headers=owner["headers"]).json()
    assert len(remaining) == 1 and remaining[0]["externalId"] == "gift-1"
    assert len(client.get("/api/ledger", headers=other["headers"]).json()) == 2
    assert client.post(undo, headers=owner["headers"]).json()["revoked_count"] == 0
    history = {b["id"]: b for b in client.get("/api/ledger/import/batches", headers=owner["headers"]).json()}
    assert history[batch["id"]]["revoked_at"] and history[old["batch"]["id"]]["can_undo"]


def test_batch_undo_preserves_individual_deletes_and_subsequent_restores(client, account):
    owner = account()
    imported = client.post("/api/ledger/import?dry_run=false", headers=owner["headers"], json=document()).json()
    rows = client.get("/api/ledger", headers=owner["headers"]).json()
    assert client.delete(f"/api/ledger/{rows[0]['id']}", headers=owner["headers"]).status_code == 200
    # Edited records still belong to the batch and are included in the confirmation.
    with SessionLocal() as db:
        entry = db.get(LedgerEntry, rows[1]["id"])
        entry.note = "edited after import"
        db.commit()
    history = client.get("/api/ledger/import/batches", headers=owner["headers"]).json()
    assert history[0]["active_count"] == 1
    undo = f"/api/ledger/import/batches/{imported['batch']['id']}/undo"
    assert client.post(undo, headers=owner["headers"]).json()["revoked_count"] == 1
    assert len(client.get("/api/ledger/revoked", headers=owner["headers"]).json()) == 2
    assert client.post(f"/api/ledger/{rows[1]['id']}/restore", headers=owner["headers"]).status_code == 200
    assert client.post(undo, headers=owner["headers"]).json()["revoked_count"] == 0
    assert len(client.get("/api/ledger", headers=owner["headers"]).json()) == 1
    batch = client.get("/api/ledger/import/batches", headers=owner["headers"]).json()[0]
    assert batch["active_count"] == 1 and not batch["can_undo"]


def test_concurrent_undo_is_atomic_and_idempotent(client, account):
    owner = account()
    imported = client.post("/api/ledger/import?dry_run=false", headers=owner["headers"], json=document()).json()
    url = f"/api/ledger/import/batches/{imported['batch']['id']}/undo"
    def submit(_):
        response = client.post(url, headers=owner["headers"])
        assert response.status_code == 200, response.text
        return response.json()["revoked_count"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        counts = list(pool.map(submit, range(3)))
    assert sum(counts) == 2
    assert client.get("/api/ledger", headers=owner["headers"]).json() == []
    assert client.post("/api/ledger/import?dry_run=false", headers=owner["headers"], json=document()).json()["removed_count"] == 2


def test_legacy_entries_and_manual_entries_are_never_attached_to_new_batch(client, account):
    owner = account()
    body = document()
    with SessionLocal() as db:
        from ledger_import import identity, occurred, ImportRecord
        record = ImportRecord(**body["records"][0])
        db.add(LedgerEntry(user_id=owner["id"], client_id=identity(body["source"],record.external_id),
            type=record.type, amount_cents=50000, category=record.category, note=record.note,
            counterparty=record.counterparty, event=record.event, import_source=body["source"],
            external_id=record.external_id, occurred_at=occurred(record)))
        db.add(LedgerEntry(user_id=owner["id"],client_id=str(uuid4()), type="expense",amount_cents=123,
            category="饮食",note="manual",occurred_at=now()))
        db.commit()
    imported = client.post("/api/ledger/import?dry_run=false", headers=owner["headers"], json=body).json()
    assert imported["batch"]["imported_count"] == 1
    assert client.post(f"/api/ledger/import/batches/{imported['batch']['id']}/undo", headers=owner["headers"]).json()["revoked_count"] == 1
    rows = client.get("/api/ledger", headers=owner["headers"]).json()
    assert len(rows) == 2 and {row["note"] for row in rows} == {"manual", "随礼"}
