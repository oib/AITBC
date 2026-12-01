"""#3444 pins — /history filtered totals and pair filters.

Pre-fix defects:
  - ``total`` was the system-wide ``get_message_count()`` for every
    filtered query.
  - ``receiver_id`` was silently ignored whenever ``sender_id`` was set
    (elif chain).
  - enforce mode 403'd a legitimate peer→me pair filter because each
    filter was required to equal the caller's agent_id.
  - the enforce own-history view reported the capped fetch size
    (``limit + offset``) as ``total``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("eth_account", reason="wallet-login tests need eth-account")
pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from eth_account import Account  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.routers import agent_auth as agent_auth_router  # noqa: E402
from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routers import messages as messages_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentRegistry  # noqa: E402
from agent_app.services import agent_auth as agent_auth_svc  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402

from aitbc.crypto.agent_envelope import (  # noqa: E402
    identity_claim,
    request_claim,
    sign_identity_claim,
    sign_request_claim,
)

PRIVATE_KEY = "0x" + "42" * 32
ACCOUNT = Account.from_key(PRIVATE_KEY)
OTHER_KEY = "0x" + "43" * 32
OTHER_ACCOUNT = Account.from_key(OTHER_KEY)
CHAIN_ID = "ait-test-chain"


def _registration_fields(agent_id: str, account, nonce: str) -> dict:
    registered_at = datetime.now(UTC).isoformat()
    claim = identity_claim(
        agent_id=agent_id,
        identity_address=account.address,
        chain_id=CHAIN_ID,
        nonce=nonce,
        registered_at=registered_at,
    )
    return {
        "identity_address": account.address,
        "identity_proof": sign_identity_claim(claim, account.key.hex()),
        "identity_nonce": nonce,
        "registered_at": registered_at,
        "chain_id": CHAIN_ID,
    }


def _signed_headers(
    agent_id: str,
    account,
    *,
    method: str = "GET",
    path: str = "",
    body: bytes | str | None = None,
) -> dict[str, str]:
    from aitbc.crypto.agent_envelope import request_body_digest

    ts = datetime.now(UTC).isoformat()
    nc = uuid4().hex
    claim = request_claim(
        agent_id=agent_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        body_sha256=request_body_digest(body),
    )
    return {
        "X-Agent-Id": agent_id,
        "X-Agent-Timestamp": ts,
        "X-Agent-Nonce": nc,
        "X-Agent-Signature": sign_request_claim(claim, account.key.hex()),
    }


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
    storage.get_messages_by_receiver = AsyncMock(return_value=[])
    storage.get_unread_messages_by_receiver = AsyncMock(return_value=[])
    storage.get_messages_by_sender = AsyncMock(return_value=[])
    storage.get_messages_by_pair = AsyncMock(return_value=[])
    storage.get_all_messages = AsyncMock(return_value=[])
    storage.get_message_count = AsyncMock(return_value=999)
    storage.get_message_count_by_sender = AsyncMock(return_value=0)
    storage.get_message_count_by_receiver = AsyncMock(return_value=0)
    storage.get_message_count_by_pair = AsyncMock(return_value=0)
    storage.get_own_message_count = AsyncMock(return_value=0)
    storage.add_subscription = AsyncMock(return_value=True)
    storage.remove_subscription = AsyncMock(return_value=True)
    storage.get_subscriptions = AsyncMock(return_value=[])
    return storage


@pytest.fixture
def client(monkeypatch, registry, fake_storage):
    monkeypatch.setenv("COORDINATOR_API_KEY", "test-operator-key")
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    app.include_router(agent_auth_router.router)
    app.include_router(messages_router.router)
    fake_state = MagicMock(agent_registry=registry, message_storage=fake_storage)
    for module in (agents_router, agent_auth_router, messages_router, agent_auth_svc):
        monkeypatch.setattr(module, "state", fake_state)
    return TestClient(app)


def _register_bound(client: TestClient, agent_id: str, account) -> None:
    nonce = client.get(f"/v1/agents/nonce?agent_id={agent_id}").json()["nonce"]
    resp = client.post(
        "/v1/agents/register",
        json={"agent_id": agent_id, "agent_type": "worker", **_registration_fields(agent_id, account, nonce)},
    )
    assert resp.status_code in (200, 201), resp.text


class TestFilteredHistoryTotals3444:
    """Disabled mode keeps the open record scope — the filtered-total and
    pair-filter fixes are observable without auth."""

    def test_sender_filter_total_is_filtered_count(self, client, fake_storage, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        fake_storage.get_messages_by_sender = AsyncMock(return_value=[{"sender": "agent-1", "recipient": "agent-2"}])
        fake_storage.get_message_count_by_sender = AsyncMock(return_value=3)
        fake_storage.get_message_count = AsyncMock(return_value=999)

        resp = client.get("/api/v1/agent/messages/history?sender_id=agent-1")

        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 3  # filtered count, not the 999 system-wide total
        fake_storage.get_message_count_by_sender.assert_awaited_once_with("agent-1")
        fake_storage.get_message_count.assert_not_called()

    def test_receiver_filter_total_is_filtered_count(self, client, fake_storage, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        fake_storage.get_messages_by_receiver = AsyncMock(return_value=[])
        fake_storage.get_message_count_by_receiver = AsyncMock(return_value=7)

        resp = client.get("/api/v1/agent/messages/history?receiver_id=agent-2")

        assert resp.status_code == 200
        assert resp.json()["total"] == 7
        fake_storage.get_message_count_by_receiver.assert_awaited_once_with("agent-2")

    def test_both_filters_use_pair_query(self, client, fake_storage, monkeypatch):
        """sender_id+receiver_id must intersect, not drop receiver_id."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        fake_storage.get_messages_by_pair = AsyncMock(return_value=[{"sender": "agent-1", "recipient": "agent-2"}])
        fake_storage.get_message_count_by_pair = AsyncMock(return_value=1)

        resp = client.get("/api/v1/agent/messages/history?sender_id=agent-1&receiver_id=agent-2")

        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        fake_storage.get_messages_by_pair.assert_awaited_once_with("agent-1", "agent-2", 100, 0)
        fake_storage.get_messages_by_sender.assert_not_called()
        fake_storage.get_messages_by_receiver.assert_not_called()


class TestEnforcePairScope3444:
    def test_peer_to_me_pair_filter_allowed(self, client, fake_storage, monkeypatch):
        """agent-1 may read sender_id=agent-2&receiver_id=agent-1 — it is a
        party to the pair. Pre-fix this 403'd on sender_id != agent-1."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        _register_bound(client, "agent-1", ACCOUNT)
        fake_storage.get_messages_by_pair = AsyncMock(return_value=[{"sender": "agent-2", "recipient": "agent-1"}])
        fake_storage.get_message_count_by_pair = AsyncMock(return_value=1)

        resp = client.get(
            "/api/v1/agent/messages/history?sender_id=agent-2&receiver_id=agent-1",
            headers=_signed_headers("agent-1", ACCOUNT, path="/api/v1/agent/messages/history"),
        )
        assert resp.status_code == 200
        assert resp.json()["count"] == 1
        fake_storage.get_messages_by_pair.assert_awaited_once_with("agent-2", "agent-1", 100, 0)

    def test_third_party_pair_filter_403(self, client, fake_storage, monkeypatch):
        """A pair where the caller is neither side stays out of scope."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        _register_bound(client, "agent-1", ACCOUNT)
        resp = client.get(
            "/api/v1/agent/messages/history?sender_id=agent-2&receiver_id=agent-3",
            headers=_signed_headers("agent-1", ACCOUNT, path="/api/v1/agent/messages/history"),
        )
        assert resp.status_code == 403

    def test_single_sided_peer_filter_still_403(self, client, fake_storage, monkeypatch):
        """sender_id=<peer> alone is not the caller's record — unchanged."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        _register_bound(client, "agent-1", ACCOUNT)
        resp = client.get(
            "/api/v1/agent/messages/history?sender_id=agent-2",
            headers=_signed_headers("agent-1", ACCOUNT, path="/api/v1/agent/messages/history"),
        )
        assert resp.status_code == 403

    def test_own_history_reports_real_total(self, client, fake_storage, monkeypatch):
        """Enforce unfiltered view: total comes from the storage count,
        not the capped limit+offset fetch."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        _register_bound(client, "agent-1", ACCOUNT)
        own = {"sender": "agent-1", "recipient": "agent-2", "timestamp": "2026-01-01T00:00:01+00:00"}
        fake_storage.get_messages_by_sender = AsyncMock(return_value=[own])
        fake_storage.get_messages_by_receiver = AsyncMock(return_value=[])
        fake_storage.get_own_message_count = AsyncMock(return_value=42)

        resp = client.get(
            "/api/v1/agent/messages/history?limit=1",
            headers=_signed_headers("agent-1", ACCOUNT, path="/api/v1/agent/messages/history"),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        assert body["total"] == 42
        fake_storage.get_own_message_count.assert_awaited_once_with("agent-1")
