"""#3127 HUB2-HEALTH-2: /health/live and /health/ready on agent-coordinator.

A single ``/health`` cannot distinguish "process dead" from "dependency
down" — orchestrators would restart-loop a service that is merely waiting
on Redis. The split: ``/health/live`` answers 200 whenever the process
runs (no probes), ``/health/ready`` answers 503 when the registry Redis
(which carries every agent-registry write) does not ping, and ``/health``
keeps reporting overall status. All three stay anonymous and expose
operational state only.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app import state
from agent_app.routers import health as health_router


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(health_router.router)
    return TestClient(app)


class _FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.pings = 0

    async def ping(self):
        self.pings += 1
        if self.fail:
            raise RuntimeError("redis down")
        return True


class _FakeRegistry:
    def __init__(self, redis) -> None:
        self.redis_client = redis


def _with_registry(monkeypatch: pytest.MonkeyPatch, redis) -> None:
    monkeypatch.setattr(state, "agent_registry", _FakeRegistry(redis))


def test_live_is_200_without_any_dependency(client: TestClient) -> None:
    body = client.get("/health/live").json()
    assert body["status"] == "alive"
    assert body["service"] == "agent-coordinator"
    # operational state only — no version/memory/disk/host detail
    assert "details" not in body
    assert "version" not in body


def test_live_stays_200_when_redis_is_down(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis(fail=True)
    _with_registry(monkeypatch, redis)
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["status"] == "alive"
    assert redis.pings == 0  # liveness must not probe dependencies


def test_ready_is_200_when_redis_answers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    _with_registry(monkeypatch, redis)
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"
    assert redis.pings == 1


def test_ready_is_503_when_redis_fails(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis(fail=True)
    _with_registry(monkeypatch, redis)
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "not ready"


def test_ready_without_registry_client_is_200(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apps built without the lifespan (tests) have no client — probe skips."""
    monkeypatch.setattr(state, "agent_registry", None)
    resp = client.get("/health/ready")
    assert resp.status_code == 200


def test_overall_health_still_reports_dependency_state(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The three signals stay distinct: /health goes unhealthy on the same
    Redis failure that makes /health/ready 503, while /health/live stays up."""
    redis = _FakeRedis(fail=True)
    _with_registry(monkeypatch, redis)
    assert client.get("/health/ready").status_code == 503
    assert client.get("/health/live").status_code == 200
    overall = client.get("/health")
    assert overall.status_code == 503
    assert overall.json()["status"] == "unhealthy"


def test_head_probes_registered(client: TestClient) -> None:
    for path in ("/health/live", "/health/ready"):
        assert client.head(path).status_code == 200
