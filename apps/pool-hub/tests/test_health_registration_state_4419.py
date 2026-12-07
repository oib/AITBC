"""#4419 pins — /health surfaces first-time miner registration state.

Before the fix, a pool-hub with POOLHUB_MINER_REGISTRATION_KEY unset
answered first-time POST /v1/miners/register with 503 while /health
reported a plain ok — a node that cannot admit new miners (or a miner
failing over to hub1) looked perfectly healthy. The health payload now
carries ``miner_registration``: ``configured`` (key-gated) or
``unconfigured`` (first registration 503s). The key value itself is a
shared secret and must never appear in the response.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from poolhub.app import deps
from poolhub.app.routers import health as health_router
from poolhub.settings import settings

_REG_KEY = "s3cret-registration-key-4419"


class _FakeSession:
    async def execute(self, *a, **k):
        return None


class _FakeRedis:
    async def ping(self):
        return True


class _FakeMinerRepo:
    def __init__(self, session, redis):
        pass

    async def list_active_miners(self):
        return []


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from poolhub.app.main import app

    app.dependency_overrides[deps.db_session_dep] = lambda: _FakeSession()
    app.dependency_overrides[deps.redis_dep] = lambda: _FakeRedis()
    monkeypatch.setattr(health_router, "MinerRepository", _FakeMinerRepo)
    # #3898: the miners_online TTL cache is module state — each test must
    # start cold or a warm entry masks the injected state.
    health_router._miners_online_cache = None
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        health_router._miners_online_cache = None
        app.dependency_overrides.clear()


def test_health_reports_unconfigured_without_registration_key(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "miner_registration_key", "")

    body = client.get("/health").json()

    assert body["miner_registration"] == "unconfigured"
    assert body["status"] == "ok"


def test_health_reports_configured_with_registration_key(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "miner_registration_key", _REG_KEY)

    body = client.get("/health").json()

    assert body["miner_registration"] == "configured"
    assert _REG_KEY not in str(body)


def test_health_reports_state_on_v1_health_too(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "miner_registration_key", "")

    body = client.get("/v1/health").json()

    assert body["miner_registration"] == "unconfigured"


def test_env_example_documents_registration_key() -> None:
    example = Path(health_router.__file__).resolve().parents[4] / "poolhub.env.example"
    text = example.read_text()
    assert "POOLHUB_MINER_REGISTRATION_KEY" in text
