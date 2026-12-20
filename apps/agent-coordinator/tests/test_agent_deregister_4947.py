"""#4947 — ``POST /v1/agents/{agent_id}/deregister``.

``unregister_agent`` was reachable only from the inactive-retention sweep,
so ``aitbc operations agent deregister`` posted to a route that did not
exist and every call 404'd — a just-registered (still ACTIVE) agent could
never be removed on demand. The route is agent-scoped like
``status``/``heartbeat``: ``enforce`` requires a principal bound to
``agent_id`` (self-deregister) or an admin; the shared coordinator key
resolves to the is_admin ``OPERATOR_AGENT_ID`` principal.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("eth_account", reason="signed-header tests need eth-account")
pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from eth_account import Account  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentRegistry  # noqa: E402
from agent_app.services import agent_auth as agent_auth_svc  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402

from aitbc.auth.jwt import create_access_token  # noqa: E402
from aitbc.crypto.agent_envelope import (  # noqa: E402
    identity_claim,
    request_body_digest,
    request_claim,
    sign_identity_claim,
    sign_request_claim,
)

PRIVATE_KEY = "0x" + "42" * 32
ACCOUNT = Account.from_key(PRIVATE_KEY)
CHAIN_ID = "ait-test-chain"
OPERATOR_KEY = "test-operator-key"
AGENT_ID = "agent-dereg"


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


def _signed_headers(agent_id: str, account, method: str, path: str) -> dict[str, str]:
    ts = datetime.now(UTC).isoformat()
    nc = uuid4().hex
    claim = request_claim(
        agent_id=agent_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        body_sha256=request_body_digest(b""),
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
def client(monkeypatch, registry):
    monkeypatch.setenv("COORDINATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setattr(agent_auth_svc.settings, "agent_msg_signature_mode", "enforce")
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    fake_state = MagicMock(agent_registry=registry)
    for module in (agents_router, agent_auth_svc):
        monkeypatch.setattr(module, "state", fake_state)
    return TestClient(app)


def _register(client: TestClient, agent_id: str) -> None:
    """Register a bound agent — enforce mode requires the identity attestation."""
    nonce = client.get(f"/v1/agents/nonce?agent_id={agent_id}").json()["nonce"]
    payload = {"agent_id": agent_id, "agent_type": "worker", **_registration_fields(agent_id, ACCOUNT, nonce)}
    resp = client.post("/v1/agents/register", json=payload)
    assert resp.status_code == 200, resp.text


def test_deregister_removes_registered_agent(client, registry):
    """done_when: the operator key deregisters a just-registered agent."""
    _register(client, AGENT_ID)
    assert registry.get_agent_by_id(AGENT_ID) is not None

    resp = client.post(f"/v1/agents/{AGENT_ID}/deregister", headers={"X-API-Key": OPERATOR_KEY})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success"
    assert registry.get_agent_by_id(AGENT_ID) is None
    assert client.get(f"/v1/agents/{AGENT_ID}", headers={"X-API-Key": OPERATOR_KEY}).status_code == 404


def test_deregister_unknown_agent_404(client):
    resp = client.post("/v1/agents/never-registered/deregister", headers={"X-API-Key": OPERATOR_KEY})
    assert resp.status_code == 404


def test_deregister_no_credential_401_enforce(client):
    _register(client, AGENT_ID)
    resp = client.post(f"/v1/agents/{AGENT_ID}/deregister")
    assert resp.status_code == 401


def test_deregister_non_admin_jwt_403_enforce(client):
    """A valid client-role JWT is a principal but not admin/self → 403."""
    _register(client, AGENT_ID)
    token = create_access_token(user_id="user-1", role="client")
    resp = client.post(f"/v1/agents/{AGENT_ID}/deregister", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403


def test_deregister_self_via_signed_headers(client, registry):
    """agent_scope allows the agent itself to deregister (bound identity)."""
    _register(client, AGENT_ID)
    path = f"/v1/agents/{AGENT_ID}/deregister"
    resp = client.post(path, headers=_signed_headers(AGENT_ID, ACCOUNT, "POST", path))
    assert resp.status_code == 200, resp.text
    assert registry.get_agent_by_id(AGENT_ID) is None
