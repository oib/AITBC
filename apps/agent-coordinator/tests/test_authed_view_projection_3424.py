"""#3424 pins — authed views serve the #3131 directory projection to
non-admin callers.

``GET /v1/agents/{id}`` and ``POST /v1/agents/discover`` used to return
full agent records (internal endpoint URLs, free-text metadata, load
metrics, registered proof) behind an "any principal" gate that anyone
passes by self-registering — defeating the anonymous directory
projection. ``/ws/status`` and the presence agent list leaked the same
operator surface. These tests pin: full record only for an admin or the
agent itself; everyone else gets ``_public_agent``; ``/ws/status`` is
admin-gated; presence agent lists are admin-only or self-projected.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from eth_account import Account
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent_app.config import settings
from agent_app.routers import agents as agents_router
from agent_app.routers import websocket as websocket_router
from agent_app.services import agent_auth as agent_auth_svc
from agent_app.routing.agent_discovery import AgentInfo, AgentRegistry, AgentStatus, AgentType
from agent_app.services.agent_auth import AgentPrincipal
from agent_app.websocket.agent_stream import (
    MESSAGES_STREAM,
    PRESENCE_STREAM,
    AgentStreamHandler,
    ConnectionManager,
)

from aitbc.crypto.agent_envelope import request_claim, sign_request_claim

OPERATOR_KEY = "op-key-3424"
ACCOUNT = Account.from_key("0x" + "42" * 32)
OTHER_ACCOUNT = Account.from_key("0x" + "43" * 32)


def _agent(agent_id: str, **overrides) -> AgentInfo:
    now = datetime.now(UTC)
    base = {
        "agent_id": agent_id,
        "agent_type": AgentType.WORKER,
        "status": AgentStatus.ACTIVE,
        "capabilities": ["gpu"],
        "services": ["inference"],
        "endpoints": {"http": "http://192.0.2.9:9999/internal"},
        "chain_id": "ait-test",
        "island_id": "island-1",
        "identity_address": "0x" + "ab" * 20,
        "registered_proof": "0xproof-" + agent_id,
        "metadata": {"name": "Agent " + agent_id, "secret_note": "internal-" + agent_id},
        "load_metrics": {"cpu": 0.5},
        "last_heartbeat": now,
        "registration_time": now,
        "tags": set(),
        "health_score": 0.9,
    }
    base.update(overrides)
    return AgentInfo(**base)


def _signed_headers(
    agent_id: str,
    account=ACCOUNT,
    *,
    method: str = "GET",
    path: str = "",
    body: bytes | str | None = None,
) -> dict[str, str]:
    from aitbc.crypto.agent_envelope import request_body_digest

    ts = datetime.now(UTC).isoformat()
    nc = uuid.uuid4().hex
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


@pytest.fixture
def registry():
    reg = AgentRegistry()
    # agent-1 signs as ACCOUNT, agent-3 as OTHER_ACCOUNT — signed-header
    # auth resolves only when the record's identity_address matches.
    reg.agents["agent-1"] = _agent("agent-1", identity_address=ACCOUNT.address, capabilities=["gpu"])
    reg.agents["agent-2"] = _agent("agent-2", capabilities=["cpu"])
    reg.agents["agent-3"] = _agent("agent-3", identity_address=OTHER_ACCOUNT.address, capabilities=["tpu"])
    return reg


@pytest.fixture
def client(monkeypatch, registry):
    monkeypatch.setenv("COORDINATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
    fake = MagicMock()
    fake.agent_registry = registry
    fake.message_storage = MagicMock()
    fake.communication_manager = MagicMock()
    monkeypatch.setattr(agents_router, "state", fake)
    # Signed-header auth resolves the bound identity through the service
    # module's own ``state`` reference — patch it too.
    monkeypatch.setattr(agent_auth_svc, "state", fake)
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    app.include_router(websocket_router.router)
    return TestClient(app)


def _admin() -> dict[str, str]:
    return {"X-Api-Key": OPERATOR_KEY}


def _leaks(record: dict) -> bool:
    """True when the record carries the internal surface #3131 hides."""
    raw = str(record)
    return (
        "endpoints" in record
        or "registered_proof" in record
        or "load_metrics" in record
        or "secret_note" in raw
        or "192.0.2.9" in raw
    )


class TestGetAgentProjection:
    def test_non_admin_gets_projection(self, client):
        resp = client.get("/v1/agents/agent-2", headers=_signed_headers("agent-1", path="/v1/agents/agent-2"))
        assert resp.status_code == 200
        agent = resp.json()["agent"]
        assert agent["agent_id"] == "agent-2"
        assert not _leaks(agent)
        assert agent["profile"]["name"] == "Agent agent-2"

    def test_admin_gets_full_record(self, client):
        resp = client.get("/v1/agents/agent-2", headers=_admin())
        assert resp.status_code == 200
        agent = resp.json()["agent"]
        assert agent["endpoints"] == {"http": "http://192.0.2.9:9999/internal"}
        assert agent["registered_proof"] == "0xproof-agent-2"
        assert agent["load_metrics"] == {"cpu": 0.5}

    def test_agent_gets_own_full_record(self, client):
        resp = client.get("/v1/agents/agent-1", headers=_signed_headers("agent-1", path="/v1/agents/agent-1"))
        assert resp.status_code == 200
        agent = resp.json()["agent"]
        assert agent["registered_proof"] == "0xproof-agent-1"
        assert agent["endpoints"]["http"].startswith("http://192.0.2.9")

    def test_anonymous_still_rejected(self, client):
        assert client.get("/v1/agents/agent-1").status_code == 401


class TestDiscoverProjection:
    def _discover(self, client, headers=None):
        headers = headers or _signed_headers("agent-1", method="POST", path="/v1/agents/discover", body="{}")
        return client.post("/v1/agents/discover", json={}, headers=headers)

    def test_non_admin_gets_projection_except_self(self, client):
        resp = self._discover(client)
        assert resp.status_code == 200
        agents = {a["agent_id"]: a for a in resp.json()["agents"]}
        assert set(agents) == {"agent-1", "agent-2", "agent-3"}
        # Own record stays full; every other agent is projected.
        assert agents["agent-1"]["registered_proof"] == "0xproof-agent-1"
        for other in ("agent-2", "agent-3"):
            assert not _leaks(agents[other])
            assert agents[other]["profile"]["name"] == "Agent " + other

    def test_admin_gets_all_full_records(self, client):
        resp = self._discover(client, _admin())
        assert resp.status_code == 200
        for agent in resp.json()["agents"]:
            assert "registered_proof" in agent
            assert "endpoints" in agent

    def test_agent_with_no_self_match_gets_all_projected(self, client):
        # agent-3 queries only agent-2's capability — its own record is not
        # in the result set, so nothing may be full.
        resp = client.post(
            "/v1/agents/discover",
            json={"capabilities": ["cpu"]},
            headers=_signed_headers(
                "agent-3", OTHER_ACCOUNT, method="POST", path="/v1/agents/discover", body='{"capabilities":["cpu"]}'
            ),
        )
        assert resp.status_code == 200
        agents = resp.json()["agents"]
        assert [a["agent_id"] for a in agents] == ["agent-2"]
        assert not _leaks(agents[0])


class TestWsStatusAdminGate:
    def test_non_admin_ws_status_forbidden_in_enforce(self, client):
        resp = client.get("/api/v1/agent/ws/status", headers=_signed_headers("agent-1", path="/api/v1/agent/ws/status"))
        assert resp.status_code == 403

    def test_admin_ws_status_ok(self, client):
        resp = client.get("/api/v1/agent/ws/status", headers=_admin())
        assert resp.status_code == 200

    def test_anonymous_ws_status_still_401(self, client):
        assert client.get("/api/v1/agent/ws/status").status_code == 401


def _ws() -> MagicMock:
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    ws.receive_json = AsyncMock(side_effect=WebSocketDisconnect())
    return ws


def _frames(ws: MagicMock, frame_type: str) -> list[dict]:
    return [c.args[0] for c in ws.send_json.await_args_list if c.args and c.args[0].get("type") == frame_type]


class TestPresenceAgentListProjection:
    @pytest.mark.asyncio
    async def test_non_admin_presence_gets_self_only(self):
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)
        ws_a, ws_b = _ws(), _ws()
        await cm.connect(ws_a, "agent-a", AgentPrincipal(agent_id="agent-a", auth_type="jwt"), stream=MESSAGES_STREAM)
        await cm.connect(ws_b, "agent-b", AgentPrincipal(agent_id="agent-b", auth_type="jwt"), stream=PRESENCE_STREAM)

        await handler.handle_presence_stream(ws_b, "agent-b", AgentPrincipal(agent_id="agent-b", auth_type="jwt"))

        online = _frames(ws_b, "presence_update")
        assert online, "expected the online frame"
        assert online[0]["connected_agents"] == ["agent-b"]

    @pytest.mark.asyncio
    async def test_admin_presence_gets_full_list(self):
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)
        ws_a, ws_b = _ws(), _ws()
        admin = AgentPrincipal(agent_id="hub-coordinator", auth_type="api_key", is_admin=True)
        await cm.connect(ws_a, "agent-a", AgentPrincipal(agent_id="agent-a", auth_type="jwt"), stream=MESSAGES_STREAM)

        await handler.handle_presence_stream(ws_b, "agent-b", admin)

        online = _frames(ws_b, "presence_update")
        assert online, "expected the online frame"
        assert set(online[0]["connected_agents"]) == {"agent-a", "agent-b"}

    @pytest.mark.asyncio
    async def test_get_agents_projects_for_non_admin(self):
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)
        ws_a, ws_b = _ws(), _ws()
        principal = AgentPrincipal(agent_id="agent-b", auth_type="jwt")
        await cm.connect(ws_a, "agent-a", AgentPrincipal(agent_id="agent-a", auth_type="jwt"), stream=MESSAGES_STREAM)
        ws_b.receive_json = AsyncMock(side_effect=[{"type": "get_agents"}, WebSocketDisconnect()])

        await handler.handle_presence_stream(ws_b, "agent-b", principal)

        lists = _frames(ws_b, "agents_list")
        assert lists, "expected an agents_list reply"
        assert lists[0]["agents"] == ["agent-b"]
