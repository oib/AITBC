"""#3438 pins: SQLite status updates must not create party-less stub rows.

Every ``delivered``/``read`` status update on a message SQLite never stored
INSERTed a ``(message_id, {"status": ...})`` stub with NULL sender/receiver/
timestamp. The timestamp purge never matched NULL, so stubs grew forever;
after the 7-day Redis TTL they resurfaced as content-less inbox/history
records and made idempotent ``/send`` retries report success without
storing. Now: UPDATE-only status writes, NULL-timestamp rows purged, and
sender-less stubs never surface as messages.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.config import settings
from agent_app.routers import messages as messages_router
from agent_app.storage.message_storage import MessageStorage


@pytest.fixture
def sqlite_storage(tmp_path):
    db_path = tmp_path / "messages.db"
    storage = MessageStorage(redis_url="redis://localhost:1", database_url=f"sqlite:///{db_path}")
    asyncio.run(storage.start())
    storage.redis = None  # SQLite-only path.
    yield storage
    asyncio.run(storage.stop())


def _msg(mid: str, **kw) -> dict:
    data = {
        "message_id": mid,
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": "hello",
        "timestamp": datetime.now(UTC).isoformat(),
        "status": "pending",
    }
    data.update(kw)
    return data


async def _count_rows(storage: MessageStorage, message_id: str) -> int:
    cursor = await storage.sqlite_conn.execute("SELECT COUNT(*) FROM messages WHERE message_id = ?", (message_id,))
    row = await cursor.fetchone()
    return row[0]


async def _insert_stub(storage: MessageStorage, message_id: str, status: str = "delivered") -> None:
    """Simulate a pre-fix stub row exactly as the old code wrote it."""
    await storage.sqlite_conn.execute(
        "INSERT INTO messages (message_id, data, status) VALUES (?, ?, ?)",
        (message_id, json.dumps({"status": status}), status),
    )
    await storage.sqlite_conn.commit()


def test_status_update_on_unknown_message_creates_no_stub(sqlite_storage):
    assert asyncio.run(sqlite_storage.update_message_status("ghost-1", "delivered")) is False
    assert asyncio.run(_count_rows(sqlite_storage, "ghost-1")) == 0
    assert asyncio.run(sqlite_storage.get_message("ghost-1")) is None


def test_status_update_still_works_for_stored_message(sqlite_storage):
    asyncio.run(sqlite_storage.store_message("m-1", _msg("m-1")))
    assert asyncio.run(sqlite_storage.update_message_status("m-1", "delivered")) is True
    assert asyncio.run(sqlite_storage.get_message("m-1"))["status"] == "delivered"


def test_preexisting_stub_is_hidden_and_purged(sqlite_storage):
    asyncio.run(_insert_stub(sqlite_storage, "stub-1"))
    # Hidden: a sender-less stub is not a message.
    assert asyncio.run(sqlite_storage.get_message("stub-1")) is None
    # Purged: the store path's expiry sweep now also removes NULL-timestamp rows.
    asyncio.run(sqlite_storage.store_message("m-2", _msg("m-2")))
    assert asyncio.run(_count_rows(sqlite_storage, "stub-1")) == 0


def test_get_all_skips_stub_rows(sqlite_storage):
    asyncio.run(_insert_stub(sqlite_storage, "stub-2"))
    asyncio.run(sqlite_storage.store_message("m-3", _msg("m-3")))
    all_msgs = asyncio.run(sqlite_storage.get_all_messages(limit=10))
    ids = {m.get("message_id") for m in all_msgs}
    assert "stub-2" not in ids
    assert "m-3" in ids


def test_idempotent_send_not_fooled_by_stub(sqlite_storage, monkeypatch):
    """A stub row must not make /send's idempotency check return early."""
    asyncio.run(_insert_stub(sqlite_storage, "msg-idem-1", status="delivered"))

    app = FastAPI()
    app.include_router(messages_router.router)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=False)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=sqlite_storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    client = TestClient(app)

    resp = client.post(
        "/api/v1/agent/messages/send",
        json={
            "sender": "agent-a",
            "recipient": "agent-b",
            "content": {"text": "hi"},
            "message_type": "direct",
            "encrypt": False,
            "message_id": "msg-idem-1",
        },
    )
    assert resp.status_code == 200
    # The real message was stored — not a replay of the stub.
    stored = asyncio.run(sqlite_storage.get_message("msg-idem-1"))
    assert stored is not None
    assert stored.get("sender") == "agent-a"
    assert stored.get("content")
