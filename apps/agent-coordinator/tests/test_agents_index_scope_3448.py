"""#3448: index lookups must not return heartbeat-reaped INACTIVE agents.

``/agents/service/{s}``, ``/agents/capability/{c}`` and ``get_agents_by_type``
returned every index match unbounded — including INACTIVE agents retained for
read auth — against the #2367 discovery contract, and the sync handlers
iterated registry sets the event loop mutates. The lookups now snapshot under
the registry lock, drop INACTIVE unless a status is explicitly requested, and
clamp like ``discover_agents``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("eth_account", reason="signed-header tests need eth-account")
pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from eth_account import Account  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app import state as app_state  # noqa: E402
from agent_app.main import app  # noqa: E402
from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentRegistry,
    AgentStatus,
    AgentType,
    create_agent_info,
)
from agent_app.services import nonce_store  # noqa: E402

from aitbc.crypto.agent_envelope import request_claim, sign_request_claim  # noqa: E402

PRIVATE_KEY = "0x" + "42" * 32
ACCOUNT = Account.from_key(PRIVATE_KEY)


@pytest.fixture(autouse=True)
def _clear_nonce_store():
    nonce_store.get_nonce_store()._memory.clear()
    yield
    nonce_store.get_nonce_store()._memory.clear()


@pytest.fixture
def registry():
    return AgentRegistry()


async def _register(
    registry: AgentRegistry,
    agent_id: str,
    *,
    service: str = "compute",
    capability: str = "gpu",
    inactive: bool = False,
) -> None:
    agent = create_agent_info(
        agent_id=agent_id,
        agent_type="worker",
        capabilities=[capability],
        services=[service],
        endpoints={},
        identity_address=ACCOUNT.address,
        registered_proof="0xregistered-proof",
    )
    if inactive:
        agent.status = AgentStatus.INACTIVE
        agent.last_heartbeat = datetime.now(UTC) - timedelta(hours=2)
    assert await registry.register_agent(agent) is True


class TestIndexLookupsDropInactive:
    async def test_service_lookup_excludes_inactive(self, registry):
        await _register(registry, "agent-live-3448", service="svc-x")
        await _register(registry, "agent-dead-3448", service="svc-x", inactive=True)

        agents = await registry.get_agents_by_service("svc-x")

        assert [a.agent_id for a in agents] == ["agent-live-3448"]

    async def test_capability_lookup_excludes_inactive(self, registry):
        await _register(registry, "agent-live-3448", capability="cap-x")
        await _register(registry, "agent-dead-3448", capability="cap-x", inactive=True)

        agents = await registry.get_agents_by_capability("cap-x")

        assert [a.agent_id for a in agents] == ["agent-live-3448"]

    async def test_type_lookup_excludes_inactive(self, registry):
        await _register(registry, "agent-live-3448")
        await _register(registry, "agent-dead-3448", inactive=True)

        agents = await registry.get_agents_by_type(AgentType.WORKER)

        assert "agent-dead-3448" not in {a.agent_id for a in agents}
        assert "agent-live-3448" in {a.agent_id for a in agents}

    async def test_explicit_status_still_returns_inactive(self, registry):
        """``status`` asked for explicitly is the ops-inspection escape hatch."""
        await _register(registry, "agent-dead-3448", service="svc-y", inactive=True)

        agents = await registry.get_agents_by_service("svc-y", status=AgentStatus.INACTIVE)

        assert [a.agent_id for a in agents] == ["agent-dead-3448"]

    async def test_result_is_clamped(self, registry):
        for i in range(3):
            await _register(registry, f"agent-clamp-{i}-3448", service="svc-z")

        agents = await registry.get_agents_by_service("svc-z", limit=2)

        assert len(agents) == 2


def _signed_headers(
    agent_id: str,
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
        "X-Agent-Signature": sign_request_claim(claim, ACCOUNT.key.hex()),
        "X-Agent-Timestamp": ts,
        "X-Agent-Nonce": nc,
    }


class TestDirectoryRoutes:
    def test_service_route_excludes_inactive(self, registry, monkeypatch):
        async def seed():
            await _register(registry, "agent-live-3448", service="svc-route")
            await _register(registry, "agent-dead-3448", service="svc-route", inactive=True)

        import asyncio

        asyncio.run(seed())
        monkeypatch.setattr(app_state, "agent_registry", registry)

        client = TestClient(app)
        resp = client.get(
            "/api/v1/agent/messages/agents/service/svc-route",
            headers=_signed_headers("agent-live-3448", path="/api/v1/agent/messages/agents/service/svc-route"),
        )

        assert resp.status_code == 200, resp.text
        ids = [a["agent_id"] for a in resp.json()["agents"]]
        assert "agent-live-3448" in ids
        assert "agent-dead-3448" not in ids

    def test_service_route_status_param_returns_inactive(self, registry, monkeypatch):
        async def seed():
            await _register(registry, "agent-caller-3448", service="svc-other")
            await _register(registry, "agent-dead-3448", service="svc-route2", inactive=True)

        import asyncio

        asyncio.run(seed())
        monkeypatch.setattr(app_state, "agent_registry", registry)

        client = TestClient(app)
        resp = client.get(
            "/api/v1/agent/messages/agents/service/svc-route2?status=inactive",
            headers=_signed_headers("agent-caller-3448", path="/api/v1/agent/messages/agents/service/svc-route2"),
        )

        assert resp.status_code == 200, resp.text
        ids = [a["agent_id"] for a in resp.json()["agents"]]
        assert ids == ["agent-dead-3448"]

    def test_service_route_rejects_bad_status(self, registry, monkeypatch):
        async def seed():
            await _register(registry, "agent-caller-3448", service="svc-other")

        import asyncio

        asyncio.run(seed())
        monkeypatch.setattr(app_state, "agent_registry", registry)
        client = TestClient(app)
        resp = client.get(
            "/api/v1/agent/messages/agents/service/anything?status=bogus",
            headers=_signed_headers("agent-caller-3448", path="/api/v1/agent/messages/agents/service/anything"),
        )
        assert resp.status_code == 400, resp.text
