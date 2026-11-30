"""#3445 pins — /send persists before the WebSocket push and the push
carries ``message_id``.

Pre-fix the WS copy went out with no message_id and before the record
was persisted: clients could not correlate/dedupe/mark-read, saw the
message twice (WS + inbox), and got 404 reacting before the store.
Now: store first (status pending), push with message_id, then
``mark_message_delivered`` flips the record.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.config import settings
from agent_app.routers import messages as messages_router


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(messages_router.router)
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=False)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    return TestClient(app), storage, cm


def _send_payload() -> dict:
    return {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": {"text": "hello"},
        "message_type": "direct",
        "encrypt": False,
    }


def test_ws_payload_carries_message_id(client):
    c, _, cm = client
    cm.send_personal_message = AsyncMock(return_value=True)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    message_id = resp.json()["message_id"]
    pushed = cm.send_personal_message.await_args.args[0]
    assert pushed["message_id"] == message_id


def test_store_precedes_ws_push(client):
    """Persist first — the record must exist before the client can react."""
    c, storage, cm = client
    cm.send_personal_message = AsyncMock(return_value=True)
    order: list[str] = []
    storage.store_message = AsyncMock(side_effect=lambda *a, **k: order.append("store") or True)
    cm.send_personal_message = AsyncMock(side_effect=lambda *a, **k: order.append("ws") or True)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    assert order == ["store", "ws"]


def test_delivered_marks_record(client):
    c, storage, cm = client
    cm.send_personal_message = AsyncMock(return_value=True)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    storage.mark_message_delivered.assert_awaited_once_with(resp.json()["message_id"])


def test_no_mark_when_ws_fails(client):
    c, storage, _ = client
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    assert resp.json()["message_status"] == "pending"
    storage.mark_message_delivered.assert_not_called()


def test_no_mark_when_store_fails(client):
    """Nothing persisted — nothing to mark, even though WS delivered."""
    c, storage, cm = client
    storage.store_message = AsyncMock(return_value=False)
    cm.send_personal_message = AsyncMock(return_value=True)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    storage.mark_message_delivered.assert_not_called()
