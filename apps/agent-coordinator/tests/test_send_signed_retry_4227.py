"""#4227 pins: idempotent /send retries must survive the nonce gate.

Defect pinned (dies on the unfixed code): ``POST /send`` promises
idempotent retries by ``message_id``, but enforce mode verified the
signature — and consumed the ``(sender, nonce)`` dedup marker — BEFORE the
idempotency lookup. A byte-identical retry after a lost 200 or after the
#3439 503 (neither WS-delivered nor persisted) answered 403
``nonce_replayed`` and never reached the stored record.

The fix binds the nonce marker to the client ``message_id``: the identical
signed retry reports ``"same"`` and falls through to
``_existing_message_response`` — returning the stored record, or
re-driving a send whose first attempt died before persisting. A replay
presenting a different or absent ``message_id`` still fails.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("eth_account", reason="envelope signing tests need eth-account")
pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routers import messages as messages_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentRegistry  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402

from tests.test_agent_message_signatures import (  # noqa: E402
    ACCOUNT,
    _issue_nonce,
    _registration_fields,
    _signed_send_fields,
)


@pytest.fixture(autouse=True)
def _clear_nonce_store():
    nonce_store.get_nonce_store()._memory.clear()
    yield
    nonce_store.get_nonce_store()._memory.clear()


@pytest.fixture
def registry():
    return AgentRegistry()


@pytest.fixture
def fake_storage():
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)
    return storage


@pytest.fixture
def fake_connection_manager():
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=True)
    return cm


def _app(monkeypatch, registry, fake_storage, fake_connection_manager):
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    app.include_router(messages_router.router)
    monkeypatch.setattr(
        messages_router,
        "state",
        MagicMock(message_storage=fake_storage, agent_registry=registry),
    )
    monkeypatch.setattr(
        agents_router,
        "state",
        MagicMock(agent_registry=registry),
    )
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: fake_connection_manager)
    return TestClient(app)


def _register_sender(client: TestClient, registry) -> None:
    agent_id = "agent-sender"
    nonce = _issue_nonce(client, agent_id)
    fields = _registration_fields(agent_id, ACCOUNT, nonce)
    resp = client.post("/v1/agents/register", json={"agent_id": agent_id, "agent_type": "worker", **fields})
    assert resp.status_code == 200
    assert registry.agents[agent_id].identity_address == ACCOUNT.address


class TestIdempotentSignedRetry:
    def test_identical_retry_returns_stored_record(self, monkeypatch, registry, fake_storage, fake_connection_manager):
        """Headline: byte-identical retry after a lost 200 → 200 with the
        same message_id, not 403 nonce_replayed."""
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        client = _app(monkeypatch, registry, fake_storage, fake_connection_manager)
        _register_sender(client, registry)

        req = _signed_send_fields(ACCOUNT, message_id="msg-idem-1", nonce="nonce-idem")
        first = client.post("/api/v1/agent/messages/send", json=req)
        assert first.status_code == 200

        # The stored record now exists — the retry must reach the
        # idempotency lookup and return it.
        stored_record = {
            "sender": "agent-sender",
            "recipient": "agent-recipient",
            "encrypted": "False",
            "ws_delivered": "True",
            "status": "delivered",
            "signature_status": "verified",
            "sent_at": datetime.now(UTC).isoformat(),
        }
        fake_storage.get_message = AsyncMock(return_value=stored_record)

        retry = client.post("/api/v1/agent/messages/send", json=req)
        assert retry.status_code == 200
        assert retry.json()["message_id"] == "msg-idem-1"
        assert retry.json()["message_status"] == "delivered"
        # The idempotent path must not re-store or re-deliver.
        assert fake_storage.store_message.await_count == 1

    def test_identical_retry_after_503_redrives_send(self, monkeypatch, registry, fake_storage, fake_connection_manager):
        """The #3439 503 path: first attempt neither persisted nor
        delivered. The identical retry must get through the nonce gate and
        complete the send — pre-fix it died on nonce_replayed."""
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        client = _app(monkeypatch, registry, fake_storage, fake_connection_manager)
        _register_sender(client, registry)

        fake_storage.store_message = AsyncMock(return_value=False)
        fake_connection_manager.send_personal_message = AsyncMock(return_value=False)

        req = _signed_send_fields(ACCOUNT, message_id="msg-idem-503", nonce="nonce-idem-503")
        first = client.post("/api/v1/agent/messages/send", json=req)
        assert first.status_code == 503

        # Storage recovers; the identical retry must now succeed.
        fake_storage.store_message = AsyncMock(return_value=True)
        fake_connection_manager.send_personal_message = AsyncMock(return_value=True)

        retry = client.post("/api/v1/agent/messages/send", json=req)
        assert retry.status_code == 200
        assert retry.json()["message_id"] == "msg-idem-503"

    def test_same_nonce_different_message_id_still_rejected(
        self, monkeypatch, registry, fake_storage, fake_connection_manager
    ):
        """Regression: the nonce binding must not weaken replay protection —
        same sender+nonce under a DIFFERENT message_id is still a replay."""
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        client = _app(monkeypatch, registry, fake_storage, fake_connection_manager)
        _register_sender(client, registry)

        first = _signed_send_fields(ACCOUNT, message_id="msg-a", nonce="nonce-shared")
        assert client.post("/api/v1/agent/messages/send", json=first).status_code == 200

        second = _signed_send_fields(ACCOUNT, message_id="msg-b", nonce="nonce-shared")
        resp = client.post("/api/v1/agent/messages/send", json=second)
        assert resp.status_code == 403
        assert resp.json()["detail"] == "nonce_replayed"

    def test_same_nonce_without_message_id_still_rejected(self, monkeypatch, registry, fake_storage, fake_connection_manager):
        """A retry with no client message_id is NOT idempotent — the auto-
        generated id differs per call, so the nonce must stay one-time."""
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        client = _app(monkeypatch, registry, fake_storage, fake_connection_manager)
        _register_sender(client, registry)

        first = _signed_send_fields(ACCOUNT, message_id=None, nonce="nonce-noid")
        assert client.post("/api/v1/agent/messages/send", json=first).status_code == 200

        second = _signed_send_fields(ACCOUNT, message_id=None, nonce="nonce-noid")
        resp = client.post("/api/v1/agent/messages/send", json=second)
        assert resp.status_code == 403
        assert resp.json()["detail"] == "nonce_replayed"
