"""#3212 (AUDIT-HEALTH-LEAK-1): coordinator-api probe split + public-surface leaks.

``/health/live``, ``/health/ready`` and ``/health`` must return distinct,
correct signals, and every probe body is unauthenticated — so it may carry
operational state only. ``settings.environment`` (internal config) and the
interpreter version (diagnostics) were removed from the probe bodies; a
readiness failure must never echo the exception text, which can carry the
database DSN — host, port, credentials.
"""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import MagicMock

from sqlalchemy.exc import OperationalError

# Operational-state keys allowed on the public probe surface. Anything else
# — env, python_version, exception text, DSN fragments — is a leak.
_ALLOWED_KEYS = {"status", "service", "database", "failed", "error"}


def _assert_operational_only(body: dict) -> None:
    assert set(body) <= _ALLOWED_KEYS, f"probe body carries non-operational fields: {set(body) - _ALLOWED_KEYS}"
    text = str(body).lower()
    for leak in ("python_version", "sqlite:///", "postgres", "password", "secret", "dsn"):
        assert leak not in text, f"probe body leaks {leak!r}: {body}"


class TestProbeSplit:
    def test_health_overall(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        _assert_operational_only(body)

    def test_live_is_alive_and_minimal(self, client):
        resp = client.get("/health/live")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "alive"
        _assert_operational_only(body)

    def test_ready_200_when_database_answers(self, client):
        resp = client.get("/health/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        _assert_operational_only(body)

    def test_live_stays_200_when_readiness_fails(self, client, monkeypatch):
        """Fault injection: DB down -> /health/ready 503, /health/live still 200."""
        import coordinator_api.storage as storage

        def _broken() -> Generator:
            raise OperationalError("SELECT 1", {}, Exception("dsn postgres://user:pw@db.internal:5432/aitbc refused"))
            yield  # pragma: no cover - makes this a generator function

        monkeypatch.setattr(storage, "get_session", _broken)
        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["status"] == "not_ready"
        live = client.get("/health/live")
        assert live.status_code == 200
        assert live.json()["status"] == "alive"

    def test_ready_failure_leaks_no_dsn(self, client, monkeypatch):
        import coordinator_api.storage as storage

        def _broken() -> Generator:
            session = MagicMock()
            session.execute.side_effect = OperationalError(
                "SELECT 1", {}, Exception("could not connect to postgres://admin:s3cret@192.0.2.39:5432/aitbc")
            )
            yield session

        monkeypatch.setattr(storage, "get_session", _broken)
        resp = client.get("/health/ready")
        assert resp.status_code == 503
        body = resp.json()
        _assert_operational_only(body)
        for leak in ("postgres", "s3cret", "192.0.2.39", "5432", "dsn", "SELECT 1"):
            assert leak not in resp.text
