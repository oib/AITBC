"""#3131 HUB2-REGISTRY-1: public agent directory endpoints.

Anonymous callers get a whitelist projection — identity/capability/status —
and never endpoints, proofs, load metrics or unfiltered metadata.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.routers import agents as agents_router
from agent_app.routing.agent_discovery import AgentRegistry, AgentStatus, create_agent_info


@pytest.fixture
def registry():
    return AgentRegistry()


@pytest.fixture
def client(monkeypatch, registry):
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    fake_state = MagicMock(agent_registry=registry, message_storage=MagicMock())
    monkeypatch.setattr(agents_router, "state", fake_state)
    return TestClient(app)


def _seed(registry: AgentRegistry, **overrides):
    info = create_agent_info(
        agent_id=overrides.pop("agent_id", "agent-1"),
        agent_type=overrides.pop("agent_type", "worker"),
        capabilities=overrides.pop("capabilities", ["inference"]),
        services=overrides.pop("services", ["llm"]),
        endpoints=overrides.pop("endpoints", {"http": "http://10.0.0.5:8107/internal"}),
        chain_id="ait-mainnet",
        island_id=overrides.pop("island_id", "island-1"),
        identity_address=overrides.pop("identity_address", "0x" + "ab" * 20),
        registered_proof=overrides.pop("registered_proof", "0xproof"),
    )
    info.metadata = overrides.pop(
        "metadata",
        {
            "name": "Shop Agent",
            "reputation": 0.9,
            "version": "1.2",
            "endpoint": "http://10.0.0.5:8107",
            "secret_note": "internal",
        },
    )
    info.status = overrides.pop("status", AgentStatus.ACTIVE)
    for k, v in overrides.items():
        setattr(info, k, v)
    asyncio.run(registry.register_agent(info))
    return info


class TestPublicDirectory:
    def test_directory_lists_whitelisted_fields_only(self, client, registry):
        _seed(registry)
        resp = client.get("/v1/agents/directory")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success"
        assert body["count"] == 1
        agent = body["agents"][0]
        # Public fields present
        assert agent["agent_id"] == "agent-1"
        assert agent["identity_address"] == "0x" + "ab" * 20
        assert agent["identity_verified"] is True
        assert agent["island_id"] == "island-1"
        assert agent["capabilities"] == ["inference"]
        assert agent["profile"]["name"] == "Shop Agent"
        # Internal fields absent — endpoints carry hostnames, proof is the attestation
        raw = str(agent)
        assert "endpoints" not in agent
        assert "10.0.0.5" not in raw
        assert "registered_proof" not in agent
        assert "load_metrics" not in agent
        assert "secret_note" not in raw
        # metadata.endpoint is an internal URL — not allowlisted
        assert "endpoint" not in agent["profile"]

    def test_unverified_agent_reports_identity_verified_false(self, client, registry):
        _seed(registry, agent_id="agent-2", registered_proof=None, identity_address=None)
        agent = client.get("/v1/agents/directory").json()["agents"][0]
        assert agent["identity_verified"] is False
        assert agent["identity_address"] is None

    def test_capability_filter_round_trip(self, client, registry):
        _seed(registry, agent_id="gpu-agent", capabilities=["gpu-compute"], services=["inference"])
        _seed(registry, agent_id="text-agent", capabilities=["inference"], services=["llm"])
        resp = client.get("/v1/agents/directory", params={"capability": "gpu-compute"})
        assert resp.status_code == 200
        agents = resp.json()["agents"]
        assert [a["agent_id"] for a in agents] == ["gpu-agent"]

    def test_service_and_status_filters(self, client, registry):
        _seed(registry, agent_id="a1", services=["llm"], status=AgentStatus.ACTIVE)
        _seed(registry, agent_id="a2", services=["tts"], status=AgentStatus.BUSY)
        resp = client.get("/v1/agents/directory", params={"service": "tts"})
        assert [a["agent_id"] for a in resp.json()["agents"]] == ["a2"]
        resp = client.get("/v1/agents/directory", params={"status": "busy"})
        assert [a["agent_id"] for a in resp.json()["agents"]] == ["a2"]

    def test_invalid_enum_filter_is_422_not_silent_empty(self, client, registry):
        _seed(registry)
        assert client.get("/v1/agents/directory", params={"agent_type": "bogus"}).status_code == 422
        assert client.get("/v1/agents/directory", params={"status": "bogus"}).status_code == 422

    def test_inactive_agents_hidden_by_default(self, client, registry):
        _seed(registry, agent_id="live", status=AgentStatus.ACTIVE)
        _seed(registry, agent_id="dead", status=AgentStatus.INACTIVE)
        agents = client.get("/v1/agents/directory").json()["agents"]
        assert [a["agent_id"] for a in agents] == ["live"]

    def test_empty_registry_returns_empty_list(self, client):
        body = client.get("/v1/agents/directory").json()
        assert body["agents"] == []
        assert body["count"] == 0


class TestPublicProfile:
    def test_profile_returns_same_whitelist(self, client, registry):
        _seed(registry)
        resp = client.get("/v1/agents/directory/agent-1")
        assert resp.status_code == 200
        agent = resp.json()["agent"]
        assert agent["agent_id"] == "agent-1"
        assert "endpoints" not in agent
        assert "10.0.0.5" not in str(agent)

    def test_profile_404_for_unknown_agent(self, client):
        assert client.get("/v1/agents/directory/nope").status_code == 404
