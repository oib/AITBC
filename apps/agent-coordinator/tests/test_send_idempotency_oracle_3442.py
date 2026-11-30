"""#3442 pins: /send idempotency is not an oracle; /id routes authenticate first.

The /send idempotency lookup ran before envelope verification, so anyone who
guessed a ``message_id`` read back the stored sender/recipient/status — and a
registered agent could squat an id a victim was about to use. The ``/id``
routes answered 404 for missing ids before the party check, so anonymous
callers could probe existence (404 vs 401/403). These tests pin the fixed
contract: signature verification precedes the idempotency lookup, the stored
record is only replayed to the original sender (409 otherwise), and the /id
routes reject anonymous callers before touching storage in advisory/enforce.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent_app.config import settings
from agent_app.routers import messages as messages_router


@pytest.fixture
def messaging_app():
    app = FastAPI()
    app.include_router(messages_router.router)
    return app


@pytest.fixture
def client(monkeypatch, messaging_app):
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)  # #3445 send-path interface
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=True)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    return TestClient(messaging_app), storage, cm


def _send_payload(**overrides):
    payload = {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": {"text": "hello"},
        "message_type": "direct",
        "encrypt": False,
        "message_id": "msg-oracle-1",
    }
    payload.update(overrides)
    return payload


_EXISTING = {
    "sender": "agent-a",
    "recipient": "agent-b",
    "encrypted": "False",
    "ws_delivered": "True",
    "status": "delivered",
    "sent_at": "2026-08-21T12:00:00+00:00",
}


class TestSendIdempotencySenderBinding:
    """The stored record replays only to its original sender."""

    def test_different_sender_gets_409_not_the_record(self, client):
        tc, storage, cm = client
        storage.get_message.return_value = _EXISTING

        resp = tc.post("/api/v1/agent/messages/send", json=_send_payload(sender="agent-evil"))

        assert resp.status_code == 409
        assert "agent-a" not in resp.text  # no sender/recipient leak
        storage.store_message.assert_not_called()
        cm.send_personal_message.assert_not_called()

    def test_same_sender_still_gets_idempotent_replay(self, client):
        tc, storage, _cm = client
        storage.get_message.return_value = _EXISTING

        resp = tc.post("/api/v1/agent/messages/send", json=_send_payload())

        assert resp.status_code == 200
        assert resp.json()["message_status"] == "delivered"
        storage.store_message.assert_not_called()

    def test_verify_runs_before_idempotency_lookup(self, client, monkeypatch):
        """Ordering pin: envelope verification precedes the idempotency read."""
        tc, storage, _cm = client
        calls: list[str] = []

        async def _verify(req, message_id):
            calls.append("verify")
            return None

        async def _idem(message_id, req):
            calls.append("idem")
            return None

        monkeypatch.setattr(messages_router, "_verify_and_gate_signature", _verify)
        monkeypatch.setattr(messages_router, "_existing_message_response", _idem)

        resp = tc.post("/api/v1/agent/messages/send", json=_send_payload())

        assert resp.status_code == 200
        assert calls == ["verify", "idem"]

    def test_enforce_rejects_bad_signature_before_replay(self, client, monkeypatch):
        """In enforce mode a forged replay dies at the gate, not the lookup."""
        tc, storage, _cm = client
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        storage.get_message.return_value = _EXISTING

        async def _verify(req, message_id):
            raise HTTPException(status_code=403, detail="invalid_signature")

        monkeypatch.setattr(messages_router, "_verify_and_gate_signature", _verify)

        resp = tc.post("/api/v1/agent/messages/send", json=_send_payload(sender="agent-evil"))

        assert resp.status_code == 403


class TestMessageIdRouteAuthBeforeLookup:
    """/id routes authenticate before the storage read in advisory/enforce."""

    @pytest.mark.parametrize("mode", ["advisory", "enforce"])
    def test_anonymous_get_message_401_not_404(self, client, monkeypatch, mode):
        tc, storage, _cm = client
        monkeypatch.setattr(settings, "agent_msg_signature_mode", mode)
        storage.get_message.return_value = None

        resp = tc.get("/api/v1/agent/messages/id/does-not-exist")

        assert resp.status_code == 401
        storage.get_message.assert_not_called()

    @pytest.mark.parametrize("mode", ["advisory", "enforce"])
    def test_anonymous_mark_read_401_not_404(self, client, monkeypatch, mode):
        tc, storage, _cm = client
        monkeypatch.setattr(settings, "agent_msg_signature_mode", mode)
        storage.get_message.return_value = None

        resp = tc.post("/api/v1/agent/messages/id/does-not-exist/read")

        assert resp.status_code == 401
        storage.get_message.assert_not_called()

    def test_disabled_mode_keeps_open_read(self, client):
        """disabled mode documents the open read — 404 for missing ids."""
        tc, storage, _cm = client
        storage.get_message.return_value = None

        resp = tc.get("/api/v1/agent/messages/id/does-not-exist")

        assert resp.status_code == 404
        storage.get_message.assert_called_once_with("does-not-exist")
