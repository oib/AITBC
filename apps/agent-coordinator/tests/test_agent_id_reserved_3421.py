"""#3421 pins — agent_id squatting.

Registration is anonymous and only refused re-binding an id that already
carries an ``identity_address``; nothing reserved the coordinator's own
identities, and an existing *unbound* record could be claimed by anyone's
proof. Now:

* ``hub-coordinator`` (the fixed operator principal), ``agent-coordinator``
  (this service), env-configured ``OPERATOR_AGENT_ID``/``AGENT_ID``/
  ``HERMES_AGENT_ID`` and the ``apikey:`` principal namespace are reserved —
  registration answers 403 before any binding logic.
* Binding an existing unbound record requires an admin principal; binding a
  genuinely new id still only needs the identity proof + nonce.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("eth_account", reason="wallet-login tests need eth-account")
pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from eth_account import Account  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentRegistry, AgentStatus, AgentType  # noqa: E402
from agent_app.services import agent_auth as agent_auth_svc  # noqa: E402
from agent_app.services.agent_auth import AgentPrincipal, optional_agent  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402

from aitbc.crypto.agent_envelope import identity_claim, sign_identity_claim  # noqa: E402

PRIVATE_KEY = "0x" + "42" * 32
ACCOUNT = Account.from_key(PRIVATE_KEY)
CHAIN_ID = "ait-test-chain"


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
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    fake_state = MagicMock(agent_registry=registry, message_storage=MagicMock())
    for module in (agents_router, agent_auth_svc):
        monkeypatch.setattr(module, "state", fake_state)
    return TestClient(app)


def _signed_register(client: TestClient, agent_id: str, account=ACCOUNT):
    resp = client.get(f"/v1/agents/nonce?agent_id={agent_id}")
    assert resp.status_code == 200
    nonce = resp.json()["nonce"]
    registered_at = datetime.now(UTC).isoformat()
    claim = identity_claim(
        agent_id=agent_id,
        identity_address=account.address,
        chain_id=CHAIN_ID,
        nonce=nonce,
        registered_at=registered_at,
    )
    return client.post(
        "/v1/agents/register",
        json={
            "agent_id": agent_id,
            "agent_type": "worker",
            "identity_address": account.address,
            "identity_proof": sign_identity_claim(claim, account.key.hex()),
            "identity_nonce": nonce,
            "registered_at": registered_at,
            "chain_id": CHAIN_ID,
        },
    )


def _unbound_agent(agent_id: str) -> AgentInfo:
    return AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType.WORKER,
        status=AgentStatus.ACTIVE,
        capabilities=[],
        services=[],
        endpoints={},
        metadata={},
        last_heartbeat=datetime.now(UTC),
        registration_time=datetime.now(UTC),
        chain_id=CHAIN_ID,
        identity_address=None,
        registered_proof=None,
    )


class TestReservedAgentIds:
    @pytest.mark.parametrize("agent_id", ["hub-coordinator", "agent-coordinator"])
    def test_operator_identities_refused(self, client, agent_id):
        resp = client.post("/v1/agents/register", json={"agent_id": agent_id, "agent_type": "worker"})
        assert resp.status_code == 403
        assert "reserved" in resp.json()["detail"]

    def test_env_configured_id_refused(self, client, monkeypatch):
        monkeypatch.setenv("AGENT_ID", "fleet-bot-7")
        resp = client.post("/v1/agents/register", json={"agent_id": "fleet-bot-7", "agent_type": "worker"})
        assert resp.status_code == 403
        assert "reserved" in resp.json()["detail"]

    def test_reserved_predicate_unit(self, monkeypatch):
        assert agents_router._reserved_agent_id("hub-coordinator") is True
        assert agents_router._reserved_agent_id("agent-coordinator") is True
        assert agents_router._reserved_agent_id("apikey:42") is True
        monkeypatch.setenv("OPERATOR_AGENT_ID", "custom-op")
        assert agents_router._reserved_agent_id("custom-op") is True
        assert agents_router._reserved_agent_id("ordinary-agent") is False


class TestUnboundRecordBinding:
    @pytest.mark.asyncio
    async def test_unbound_existing_bind_needs_admin(self, client, registry):
        """A legacy/advisory unbound record cannot be claimed by an
        anonymous identity proof — that is the squat."""
        await registry.register_agent(_unbound_agent("legacy-agent"))
        resp = _signed_register(client, "legacy-agent")
        assert resp.status_code == 403
        assert "admin" in resp.json()["detail"]
        # binding did not happen
        assert registry.agents["legacy-agent"].identity_address is None

    @pytest.mark.asyncio
    async def test_unbound_existing_bind_with_admin(self, client, registry):
        await registry.register_agent(_unbound_agent("legacy-agent2"))
        client.app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(
            agent_id="hub-coordinator", auth_type="api_key", is_admin=True
        )
        try:
            resp = _signed_register(client, "legacy-agent2")
        finally:
            client.app.dependency_overrides.clear()
        assert resp.status_code == 200, resp.text
        assert registry.agents["legacy-agent2"].identity_address == ACCOUNT.address

    @pytest.mark.asyncio
    async def test_new_id_bind_still_free(self, client, registry):
        """Control: a genuinely new agent_id binds with proof+nonce alone."""
        resp = _signed_register(client, "fresh-agent")
        assert resp.status_code == 200, resp.text
        assert registry.agents["fresh-agent"].identity_address == ACCOUNT.address

    @pytest.mark.asyncio
    async def test_unbound_reregistration_without_identity_allowed(self, client, registry, monkeypatch):
        """Unsigned re-registration of an unbound record is not a *bind* —
        advisory-mode agents still update their own record."""
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "advisory")
        await registry.register_agent(_unbound_agent("legacy-agent3"))
        resp = client.post(
            "/v1/agents/register",
            json={
                "agent_id": "legacy-agent3",
                "agent_type": "worker",
                "capabilities": ["gpu"],
            },
        )
        assert resp.status_code == 200, resp.text
        assert registry.agents["legacy-agent3"].capabilities == ["gpu"]
