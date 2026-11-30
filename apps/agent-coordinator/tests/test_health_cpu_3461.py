"""#3461: health handlers must not wait in the shared threadpool for a CPU sample."""

from __future__ import annotations

import inspect
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import Request  # noqa: E402

from agent_app.routers import alerts, monitoring  # noqa: E402


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


HANDLERS = [
    (
        inspect.unwrap(monitoring.get_health_metrics),
        lambda response: response["health"]["cpu"]["percentage"],
    ),
    (
        inspect.unwrap(alerts.get_system_health),
        lambda response: response["system"]["cpu_usage"],
    ),
]


@pytest.mark.parametrize(("handler", "cpu_from_response"), HANDLERS)
def test_health_cpu_sample_is_nonblocking(monkeypatch, handler, cpu_from_response):
    monkeypatch.setattr(monitoring, "authorize_any_principal", lambda *args: None)
    monkeypatch.setattr(alerts, "principal_has_permission", lambda *args: True)
    monkeypatch.setattr(
        monitoring.performance_monitor,
        "get_performance_summary",
        lambda: {"uptime_seconds": 42},
    )
    monkeypatch.setattr(monitoring.performance_monitor, "update_system_metrics", lambda *args: None)
    monkeypatch.setattr(alerts.alert_manager, "get_active_alerts", lambda: [])
    monkeypatch.setattr(alerts.alert_manager.sla_monitor, "get_all_sla_status", lambda: {})

    import psutil

    intervals = []

    def fake_cpu_percent(*, interval):
        intervals.append(interval)
        return 12.5

    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=100, available=60, used=40, percent=40),
    )
    monkeypatch.setattr(psutil, "cpu_count", lambda: 4)
    monkeypatch.setattr(psutil, "cpu_percent", fake_cpu_percent)

    response = handler(_request(), {})

    assert intervals == [None]
    assert cpu_from_response(response) == 12.5
