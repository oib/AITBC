"""#3439 pins: /send and /broadcast must not claim success for unpersisted sends.

``/send`` ignored ``store_message``'s result — with storage absent or both
backends failing it still answered 200 ``success``/``pending`` and stamped
escrow evidence for a message that left no durable trace. ``/broadcast``'s
helper set ``stored = True`` unconditionally, listing every matched agent
as a recipient even when the persist failed. Now: 503 (no evidence stamp)
when a message is neither WS-delivered nor persisted, and broadcast
recipients reflect the real store result.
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


def test_send_503_when_store_fails_and_no_ws(client, monkeypatch):
    c, storage, _ = client
    storage.store_message = AsyncMock(return_value=False)
    evidence = MagicMock()
    monkeypatch.setattr(messages_router, "_note_task_escrow_evidence", evidence)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 503
    evidence.assert_not_called()


def test_send_503_when_storage_absent(client, monkeypatch):
    c, storage, _ = client
    messages_router.state.message_storage = None
    evidence = MagicMock()
    monkeypatch.setattr(messages_router, "_note_task_escrow_evidence", evidence)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 503
    evidence.assert_not_called()


def test_send_200_when_ws_delivered_despite_store_failure(client):
    """WS delivery counts as delivery — only the neither-case is a 503."""
    c, storage, cm = client
    storage.store_message = AsyncMock(return_value=False)
    cm.send_personal_message = AsyncMock(return_value=True)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    assert resp.json()["ws_delivered"] is True


def test_send_200_pending_when_stored(client):
    c, storage, _ = client
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    assert resp.json()["message_status"] == "pending"


def test_send_stamps_evidence_on_success(client, monkeypatch):
    c, _, _ = client
    evidence = MagicMock()
    monkeypatch.setattr(messages_router, "_note_task_escrow_evidence", evidence)
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200
    evidence.assert_called_once()


class _FakeAgent:
    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id


def test_broadcast_excludes_unpersisted_recipients(client, monkeypatch):
    """store_message False → agent is not listed as a broadcast recipient."""
    c, storage, _ = client
    state = messages_router.state
    state.agent_registry = MagicMock()
    state.agent_registry.discover_agents = AsyncMock(return_value=[_FakeAgent("a1"), _FakeAgent("a2")])
    state.communication_manager = MagicMock()
    state.communication_manager.send_message = AsyncMock(return_value=None)
    # First store fails, second succeeds.
    storage.store_message = AsyncMock(side_effect=[False, True])

    resp = c.post(
        "/api/v1/agent/messages/broadcast",
        json={"message_type": "status_update", "payload": {"s": 1}},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["recipients"] == ["a2"]
