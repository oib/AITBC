"""#3965 pins — island_id fallback and nonce echo.

Agents never reported island_id, so the topology page grouped everything
under 'unassigned'. The coordinator's dead DEFAULT_ISLAND_ID knob is now
the documented fallback — correct for the per-island coordinator
architecture — and the nonce endpoint echoes it so agents without chain
access can report the island explicitly. An explicit agent report always
wins over the fallback.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app import config as agent_config  # noqa: E402
from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentRegistry  # noqa: E402
from agent_app.services import agent_auth as agent_auth_svc  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402

ISLAND = "bc-2-island"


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
    monkeypatch.setattr(agent_config.settings, "default_island_id", ISLAND)
    # the router captured the settings object at import — same object, but the
    # attribute write above is what both see
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    fake_state = MagicMock(agent_registry=registry, message_storage=MagicMock())
    for module in (agents_router, agent_auth_svc):
        monkeypatch.setattr(module, "state", fake_state)
    return TestClient(app)


def _register(client: TestClient, agent_id: str, **overrides):
    body = {
        "agent_id": agent_id,
        "agent_type": "worker",
        "capabilities": [],
        "services": [],
        "endpoints": {},
        "metadata": {},
    }
    body.update(overrides)
    return client.post("/v1/agents/register", json=body)


def test_nonce_echoes_island_id(client) -> None:
    resp = client.get("/v1/agents/nonce?agent_id=a1")
    assert resp.status_code == 200
    assert resp.json()["island_id"] == ISLAND


def test_registration_without_island_falls_back_to_default(client, registry) -> None:
    resp = _register(client, "a-fallback")
    assert resp.status_code == 200, resp.text
    assert registry.agents["a-fallback"].island_id == ISLAND


def test_explicit_island_wins_over_default(client, registry) -> None:
    resp = _register(client, "a-explicit", island_id="isle-elsewhere")
    assert resp.status_code == 200, resp.text
    assert registry.agents["a-explicit"].island_id == "isle-elsewhere"


def test_empty_default_stays_empty(client, registry, monkeypatch) -> None:
    monkeypatch.setattr(agent_config.settings, "default_island_id", "")
    resp = _register(client, "a-nodefault")
    assert resp.status_code == 200, resp.text
    assert registry.agents["a-nodefault"].island_id == ""
