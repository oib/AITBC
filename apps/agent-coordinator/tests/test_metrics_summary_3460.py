"""#3460 pins: /v1/metrics/summary, /v1/system/status reported wrong numbers.

* ``total_tasks`` read ``task_distributor.task_queue`` — a dead
  ``asyncio.Queue`` nothing writes — instead of the live priority queues.
* ``active_agents`` used ``getattr(a, "is_active", True)``; ``AgentInfo``
  has no ``is_active``, so every registered agent counted as active.
* ``error_rate`` divided lifetime ``error_counts`` by the last-1000-request
  window, climbing past 1.0.
* ``/system/status`` required authentication but no permission.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import HTTPException, Request  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.monitoring.prometheus_metrics import MetricsRegistry, PerformanceMonitor  # noqa: E402
from agent_app.routing.agent_discovery import AgentStatus  # noqa: E402
from agent_app.routers import monitoring  # noqa: E402


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


def _fake_state(monkeypatch) -> None:
    monkeypatch.setattr(monitoring, "authorize_any_principal", lambda *args: None)
    monkeypatch.setattr(
        state,
        "agent_registry",
        SimpleNamespace(
            agents={
                "a1": SimpleNamespace(status=AgentStatus.ACTIVE),
                "a2": SimpleNamespace(status=AgentStatus.INACTIVE),
                "a3": SimpleNamespace(status=AgentStatus.ACTIVE),
            }
        ),
    )
    monkeypatch.setattr(
        state,
        "task_distributor",
        SimpleNamespace(get_queue_sizes=lambda: {"high": 2, "normal": 1, "low": 0}),
    )
    monkeypatch.setattr(
        state,
        "load_balancer",
        SimpleNamespace(strategy=SimpleNamespace(value="round_robin")),
    )


def test_summary_total_tasks_counts_priority_queues(monkeypatch) -> None:
    """Unfixed reads the dead task_queue (always 0); fixed sums the queues."""
    _fake_state(monkeypatch)
    resp = monitoring.get_metrics_summary(_request(), None)
    assert resp["system"]["total_tasks"] == 3


def test_summary_active_agents_counts_active_status_only(monkeypatch) -> None:
    """Unfixed getattr(is_active, True) counts all 3; fixed counts 2 ACTIVE."""
    _fake_state(monkeypatch)
    resp = monitoring.get_metrics_summary(_request(), None)
    assert resp["system"]["total_agents"] == 3
    assert resp["system"]["active_agents"] == 2


def test_summary_counts_come_from_one_registry_snapshot(monkeypatch) -> None:
    """total_agents must be len(snapshot), not a separate len(agents) read —
    unfixed took len(dict) and iterated .values() as two independent reads
    that a concurrent heartbeat could make disagree."""
    from collections.abc import MutableMapping

    class _InconsistentMap(MutableMapping):
        """len() reports 5 but values() yields 3 — the two reads unfixed
        code performed could never agree."""

        def __init__(self) -> None:
            self._items = {
                "a1": SimpleNamespace(status=AgentStatus.ACTIVE),
                "a2": SimpleNamespace(status=AgentStatus.INACTIVE),
                "a3": SimpleNamespace(status=AgentStatus.ACTIVE),
            }

        def __len__(self) -> int:
            return 5

        def __iter__(self):
            return iter(self._items)

        def __getitem__(self, key):
            return self._items[key]

        def __setitem__(self, key, value) -> None:
            self._items[key] = value

        def __delitem__(self, key) -> None:
            del self._items[key]

    _fake_state(monkeypatch)
    monkeypatch.setattr(
        state,
        "agent_registry",
        SimpleNamespace(agents=_InconsistentMap()),
    )
    resp = monitoring.get_metrics_summary(_request(), None)
    # Fixed derives both numbers from the same snapshot of values().
    assert resp["system"]["total_agents"] == 3
    assert resp["system"]["active_agents"] == 2


def test_error_rate_is_bounded_by_request_window() -> None:
    """1500 consecutive errors: unfixed rate = 1500/1000 = 1.5 (>1.0)."""
    pm = PerformanceMonitor(MetricsRegistry())
    for _ in range(1500):
        pm.record_request("GET", "/x", 500, 0.01)
    summary = pm.get_performance_summary()
    assert summary["error_rate"] <= 1.0
    assert summary["error_rate"] == 1.0


def test_error_rate_recovers_within_window() -> None:
    """Old errors age out of the 1000-request window instead of accumulating."""
    pm = PerformanceMonitor(MetricsRegistry())
    for _ in range(600):
        pm.record_request("GET", "/x", 500, 0.01)
    for _ in range(1400):
        pm.record_request("GET", "/x", 200, 0.01)
    summary = pm.get_performance_summary()
    # Last 1000 requests are all 200s -> windowed rate 0. Unfixed: 600/1000.
    assert summary["error_rate"] == 0.0


def test_system_status_rejects_principal_without_stats_permission() -> None:
    """Unfixed returns the payload for any authenticated user."""
    with pytest.raises(HTTPException) as ei:
        monitoring.get_system_status(_request(), {"user_id": "unregistered-user-3460"})
    assert ei.value.status_code == 403
