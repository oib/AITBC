"""#3485 pins — discover_agents query validation, 422 semantics, bounded log.

The audit found invalid filters (bad agent_type/status, non-numeric
min_health_score) turned into HTTP 200 with an empty list, a string
capabilities filter matched character-by-character, and the full
untrusted query was logged at INFO on every call.
"""

import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.routing.agent_discovery import (
    AgentInfo,
    AgentRegistry,
    AgentStatus,
    AgentType,
)
from agent_app.routers import agents as agents_router
from agent_app.routers import messages as messages_router

OPERATOR_KEY = "op-key-3485"


def _agent(agent_id: str, **overrides) -> AgentInfo:
    now = datetime.now(UTC)
    base = {
        "agent_id": agent_id,
        "agent_type": AgentType.WORKER,
        "status": AgentStatus.ACTIVE,
        "capabilities": ["gpu"],
        "services": ["inference"],
        "endpoints": {},
        "metadata": {},
        "last_heartbeat": now,
        "registration_time": now,
        "tags": {"shop"},
        "health_score": 0.9,
    }
    base.update(overrides)
    return AgentInfo(**base)


@pytest.fixture
def registry():
    reg = AgentRegistry()
    reg.agents["a1"] = _agent("a1")
    reg.agents["a2"] = _agent("a2", capabilities=["cpu"], tags={"retail"}, health_score=0.4)
    return reg


# --- registry-level validation: bad input raises, never silent [] -------


@pytest.mark.asyncio
async def test_bad_agent_type_raises(registry):
    with pytest.raises(ValueError, match="agent_type"):
        await registry.discover_agents({"agent_type": "nope"})


@pytest.mark.asyncio
async def test_bad_status_raises(registry):
    with pytest.raises(ValueError, match="status"):
        await registry.discover_agents({"status": "sleeping"})


@pytest.mark.asyncio
async def test_string_capabilities_rejected(registry):
    """set("gpu") used to become {'g','p','u'} — a string filter must not
    be iterated character-by-character."""
    with pytest.raises(ValueError, match="capabilities"):
        await registry.discover_agents({"capabilities": "gpu"})


@pytest.mark.asyncio
async def test_non_string_list_element_rejected(registry):
    with pytest.raises(ValueError, match="only strings"):
        await registry.discover_agents({"capabilities": ["gpu", 42]})


@pytest.mark.asyncio
async def test_non_numeric_min_health_score_raises(registry):
    with pytest.raises(ValueError, match="min_health_score"):
        await registry.discover_agents({"min_health_score": "high"})


@pytest.mark.asyncio
async def test_non_finite_min_health_score_raises(registry):
    import math

    for bad in (math.nan, math.inf):
        with pytest.raises(ValueError, match="min_health_score"):
            await registry.discover_agents({"min_health_score": bad})


@pytest.mark.asyncio
async def test_non_string_chain_id_raises(registry):
    with pytest.raises(ValueError, match="chain_id"):
        await registry.discover_agents({"chain_id": 7})


@pytest.mark.asyncio
async def test_valid_queries_still_work(registry):
    found = await registry.discover_agents({"capabilities": ["gpu"]})
    assert [a.agent_id for a in found] == ["a1"]
    found = await registry.discover_agents({"status": AgentStatus.ACTIVE, "min_health_score": 0.5})
    assert [a.agent_id for a in found] == ["a1"]
    found = await registry.discover_agents({"tags": ["retail"]})
    assert [a.agent_id for a in found] == ["a2"]


@pytest.mark.asyncio
async def test_non_dict_query_raises(registry):
    with pytest.raises(ValueError, match="dict"):
        await registry.discover_agents(["not", "a", "dict"])  # type: ignore[arg-type]


# --- bounded log --------------------------------------------------------


@pytest.mark.asyncio
async def test_log_does_not_contain_query_payload(registry, caplog):
    junk = "J" * 100_000
    with caplog.at_level(logging.INFO, logger="agent_app.routing.agent_discovery"):
        await registry.discover_agents({"unknown_filter": junk, "capabilities": ["gpu"]})
    for record in caplog.records:
        assert junk not in record.getMessage()
        assert "unknown_filter" not in record.getMessage()


# --- route-level: typed model -> 422 ------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("COORDINATOR_API_KEY", OPERATOR_KEY)
    fake = MagicMock()
    fake.agent_registry = AgentRegistry()
    fake.agent_registry.agents["a1"] = _agent("a1")
    fake.communication_manager = None
    fake.message_storage = None
    monkeypatch.setattr(agents_router, "state", fake)
    monkeypatch.setattr(messages_router, "state", fake)
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    # messages.router carries its own /api/v1/agent/messages prefix.
    app.include_router(messages_router.router)
    return TestClient(app)


def _auth() -> dict[str, str]:
    return {"X-Api-Key": OPERATOR_KEY}


def test_post_discover_bad_agent_type_422(client):
    r = client.post("/v1/agents/discover", json={"agent_type": "nope"}, headers=_auth())
    assert r.status_code == 422


def test_post_discover_string_capabilities_422(client):
    r = client.post("/v1/agents/discover", json={"capabilities": "gpu"}, headers=_auth())
    assert r.status_code == 422


def test_post_discover_non_numeric_health_422(client):
    r = client.post("/v1/agents/discover", json={"min_health_score": "abc"}, headers=_auth())
    assert r.status_code == 422


def test_post_discover_valid_200(client):
    r = client.post("/v1/agents/discover", json={"capabilities": ["gpu"], "limit": 10}, headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "success"
    assert body["count"] == 1
    assert body["agents"][0]["agent_id"] == "a1"


def test_get_messages_discover_bad_agent_type_422(client):
    r = client.get("/api/v1/agent/messages/discover", params={"agent_type": "nope"}, headers=_auth())
    assert r.status_code == 422


def test_get_messages_discover_valid(client):
    r = client.get("/api/v1/agent/messages/discover", params={"agent_type": "worker"}, headers=_auth())
    assert r.status_code == 200
    assert r.json()["count"] == 1
