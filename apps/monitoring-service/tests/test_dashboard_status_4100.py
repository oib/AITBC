"""#4100: the dashboard probe table must be role-aware.

The old table hard-coded five localhost services — ``ai`` (8005) runs
nowhere and 12 of the 16 SERVICE_PORTS.md services were missing — so
``overall_status`` was permanently ``unhealthy`` on a healthy node and
``degraded`` was unreachable. The table now covers the documented
services, each mapped to its systemd unit(s); services whose units are
absent report ``absent`` (not probed, not counted), a slow 2xx reports
``degraded``, and the overall verdict ignores absent rows.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import monitoring_service.main as mon  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeClient:
    status_code = 200
    calls: list[str] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url: str):
        type(self).calls.append(url)
        return _FakeResponse(self.status_code, {"ok": True})


def _install_client(monkeypatch, status_code: int = 200):
    _FakeClient.calls = []
    _FakeClient.status_code = status_code

    class C(_FakeClient):
        pass

    monkeypatch.setattr(mon.httpx, "AsyncClient", C)
    return C


# --- probe table ---------------------------------------------------------


def test_services_table_covers_documented_set():
    expected = {
        "api-gateway",
        "rpc",
        "coordinator-api",
        "explorer",
        "event-bridge",
        "gpu",
        "market",
        "trading",
        "governance",
        "exchange",
        "agent-coordinator",
        "wallet",
        "whisper",
        "edge",
        "pool-hub",
        "ffmpeg",
        "ai",
    }
    assert set(mon.SERVICES) == expected
    ports = [info["port"] for info in mon.SERVICES.values()]
    assert len(ports) == len(set(ports))
    for info in mon.SERVICES.values():
        assert info["units"], info["name"]
        assert info["url"].endswith(f":{info['port']}"), info["name"]


# --- installed/absent ----------------------------------------------------


def test_service_installed_states(monkeypatch):
    states = {"a.service": "loaded", "b.service": "not-found"}
    monkeypatch.setattr(mon, "_unit_load_state", lambda unit: states.get(unit))
    assert mon._service_installed({"units": ("a.service",)}) is True
    assert mon._service_installed({"units": ("b.service",)}) is False
    # island variant: either unit being loaded counts as installed
    assert mon._service_installed({"units": ("b.service", "a.service")}) is True
    # systemctl unusable → fail open and probe anyway
    monkeypatch.setattr(mon, "_unit_load_state", lambda unit: None)
    assert mon._service_installed({"units": ("b.service",)}) is True
    assert mon._service_installed({}) is True


def test_collect_marks_absent_without_probing(monkeypatch):
    client = _install_client(monkeypatch)
    installed = {sid: sid != "gpu" for sid in mon.SERVICES}
    monkeypatch.setattr(mon, "_installed_services", lambda: installed)

    health = asyncio.run(mon.collect_all_health_data())

    assert health["gpu"]["status"] == "absent"
    assert all("localhost:8101" not in url for url in client.calls)
    assert len(client.calls) == len(mon.SERVICES) - 1
    assert health["market"]["status"] == "healthy"


# --- degraded / status mapping -------------------------------------------


def test_slow_healthy_response_is_degraded(monkeypatch):
    _install_client(monkeypatch)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    times = iter(
        [t0, t0 + timedelta(milliseconds=mon.SLOW_RESPONSE_MS + 1), t0 + timedelta(milliseconds=mon.SLOW_RESPONSE_MS + 1)]
    )

    class _DT:
        @classmethod
        def now(cls, tz=None):
            return next(times)

    monkeypatch.setattr(mon, "datetime", _DT)
    info = mon.SERVICES["market"]
    result = asyncio.run(mon.check_service_health("market", info))
    assert result["status"] == "degraded"
    assert result["response_time_ms"] > mon.SLOW_RESPONSE_MS


def test_fast_healthy_response_stays_healthy(monkeypatch):
    _install_client(monkeypatch)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    times = iter([t0, t0 + timedelta(milliseconds=5), t0 + timedelta(milliseconds=5)])

    class _DT:
        @classmethod
        def now(cls, tz=None):
            return next(times)

    monkeypatch.setattr(mon, "datetime", _DT)
    result = asyncio.run(mon.check_service_health("market", mon.SERVICES["market"]))
    assert result["status"] == "healthy"


def test_non_2xx_is_unhealthy_not_degraded(monkeypatch):
    _install_client(monkeypatch, status_code=503)
    result = asyncio.run(mon.check_service_health("market", mon.SERVICES["market"]))
    assert result["status"] == "unhealthy"


def test_overall_metrics_ignores_absent():
    health_data = {
        "a": {"status": "healthy"},
        "b": {"status": "absent"},
        "c": {"status": "absent"},
        "d": {"status": "degraded"},
    }
    metrics = mon.calculate_overall_metrics(health_data)
    assert metrics["overall_status"] == "degraded"
    assert metrics["status_counts"]["absent"] == 2
    # percentage is over probed services only: 1 healthy / 2 probed
    assert metrics["health_percentage"] == 50.0


def test_overall_metrics_all_absent_is_unknown():
    metrics = mon.calculate_overall_metrics({"a": {"status": "absent"}})
    assert metrics["overall_status"] == "unknown"
    assert metrics["health_percentage"] == 0


def test_overall_metrics_unhealthy_still_wins():
    health_data = {"a": {"status": "healthy"}, "b": {"status": "unhealthy"}, "c": {"status": "absent"}}
    assert mon.calculate_overall_metrics(health_data)["overall_status"] == "unhealthy"
