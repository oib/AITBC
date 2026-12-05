"""#4107: /dashboard/summary must surface the probe's ``last_check`` and the
dashboard handlers must answer non-2xx when data collection fails.

The probe stores ``last_check``; the summary read ``health["timestamp"]``
so every row reported ``last_check: null``. And all three dashboard
handlers returned the error payload with HTTP 200, so scrapers saw a
healthy endpoint reporting ``overall_status=error``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import monitoring_service.main as mon  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(mon.app)


def _health_rows() -> dict[str, Any]:
    return {service_id: {"status": "healthy", "last_check": "2026-01-02T03:04:05+00:00"} for service_id in mon.SERVICES}


def test_summary_reports_probe_last_check(monkeypatch):
    monkeypatch.setattr(mon, "collect_all_health_data", _async_return(_health_rows()))
    resp = client.get("/dashboard/summary")
    assert resp.status_code == 200
    for service_id, row in resp.json()["services"].items():
        assert row["last_check"] == "2026-01-02T03:04:05+00:00", service_id


def test_dashboard_error_path_answers_503(monkeypatch):
    monkeypatch.setattr(mon, "collect_all_health_data", _async_raise(ValueError("boom")))
    resp = client.get("/dashboard")
    assert resp.status_code == 503
    assert resp.json()["overall_status"] == "error"


def test_summary_error_path_answers_503(monkeypatch):
    monkeypatch.setattr(mon, "collect_all_health_data", _async_raise(ValueError("boom")))
    resp = client.get("/dashboard/summary")
    assert resp.status_code == 503
    assert "error" in resp.json()


def test_metrics_error_path_answers_503(monkeypatch):
    monkeypatch.setattr(mon, "_collect_system_metrics", _raise(ValueError("boom")))
    resp = client.get("/dashboard/metrics")
    assert resp.status_code == 503
    assert "error" in resp.json()


def _async_return(value):
    async def _fn(*a, **kw):
        return value

    return _fn


def _async_raise(exc):
    async def _fn(*a, **kw):
        raise exc

    return _fn


def _raise(exc):
    def _fn(*a, **kw):
        raise exc

    return _fn
