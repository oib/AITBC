"""#3226 AUDIT-POOLHUB-HEALTH-ENDPOINT-RETURNS-RAW-EXCEPTION-STRINGS-PUBLICLY-1.

``/health`` is unauthenticated and proxied publicly by hub nginx, so probe
bodies may carry booleans and short codes only — driver exceptions embed
host/port/database/role names and must go to the log, never the response.
"""

from __future__ import annotations

import pytest
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError

from poolhub.app import deps
from poolhub.app.routers import health as health_router

DSN_LEAKS = ("postgres", "redis://", "10.0.0", "5432", "6379", "password", "s3cret")


class _FakeSession:
    def __init__(self, exc: Exception | None = None):
        self._exc = exc

    async def execute(self, *a, **k):
        if self._exc:
            raise self._exc
        return None


class _FakeRedis:
    def __init__(self, exc: Exception | None = None):
        self._exc = exc

    async def ping(self):
        if self._exc:
            raise self._exc
        return True


class _FakeMinerRepo:
    def __init__(self, session, redis, exc: Exception | None = None):
        self._exc = exc

    async def list_active_miners(self):
        if self._exc:
            raise self._exc
        return []


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from poolhub.app.main import app

    state = {"session_exc": None, "redis_exc": None, "miners_exc": None}

    def _session_dep():
        return _FakeSession(state["session_exc"])

    def _redis_dep():
        return _FakeRedis(state["redis_exc"])

    def _repo_factory(session, redis):
        return _FakeMinerRepo(session, redis, state["miners_exc"])

    app.dependency_overrides[deps.db_session_dep] = _session_dep
    app.dependency_overrides[deps.redis_dep] = _redis_dep
    monkeypatch.setattr(health_router, "MinerRepository", _repo_factory)
    # #3898: the miners_online TTL cache is module state — each test must
    # start cold or a warm entry masks the injected failure.
    health_router._miners_online_cache = None
    try:
        yield TestClient(app, raise_server_exceptions=False), state
    finally:
        health_router._miners_online_cache = None
        app.dependency_overrides.clear()


def _assert_no_leak(resp) -> None:
    body = resp.text.lower()
    for leak in DSN_LEAKS:
        assert leak not in body, f"health body leaks {leak!r}: {resp.text}"


class TestHealthProbeSanitization:
    def test_healthy_body_has_no_error_fields(self, client):
        c, _ = client
        resp = c.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["db"] is True and body["redis"] is True
        assert body["miners_online"] == 0
        assert body["db_error"] is None and body["redis_error"] is None and body["miners_error"] is None

    def test_db_failure_returns_code_not_exception(self, client):
        c, state = client
        state["session_exc"] = OperationalError(
            "SELECT 1", {}, Exception("could not connect to postgres://admin:s3cret@10.0.0.9:5432/poolhub")
        )
        resp = c.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["db"] is False
        assert body["db_error"] == "db_unreachable"
        _assert_no_leak(resp)

    def test_redis_failure_returns_code_not_exception(self, client):
        c, state = client
        state["redis_exc"] = RedisError("Error 111 connecting to redis://10.0.0.9:6379/0")
        resp = c.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["redis"] is False
        assert body["redis_error"] == "redis_unreachable"
        _assert_no_leak(resp)

    def test_miners_failure_returns_code_not_exception(self, client):
        c, state = client
        state["miners_exc"] = OSError("miner registry at 10.0.0.9:6379 refused")
        resp = c.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        # miners_online stays None — 0 would claim "no miners online"
        assert body["miners_online"] is None
        assert body["miners_error"] == "miners_query_failed"
        _assert_no_leak(resp)

    def test_legacy_v1_health_path_is_sanitized_too(self, client):
        c, state = client
        state["session_exc"] = OperationalError("SELECT 1", {}, Exception("postgres://u:p@10.0.0.9/db"))
        resp = c.get("/v1/health")
        assert resp.status_code == 503
        _assert_no_leak(resp)
