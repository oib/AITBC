"""AUDIT-MO-METRICS-BLOCKS-EVENT-LOOP-1 (#4102).

``/dashboard/metrics`` used to call ``psutil.cpu_percent(interval=1)`` inline in
the async handler — a synchronous multi-second sleep on the event loop. Every
request froze ``/health`` (polled by the CLI and the health gates) for the
duration, and concurrent requests stacked the stall. The collection now runs
via ``asyncio.to_thread``; this pins that ``/health`` keeps answering while a
metrics request is in flight.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import httpx  # noqa: E402
import psutil  # noqa: E402

import monitoring_service.main as mon  # noqa: E402


async def test_health_answers_while_metrics_request_is_in_flight(monkeypatch) -> None:
    # Stretch the blocking call well past the health bound so a regression to
    # an on-loop sleep cannot hide inside timing noise.
    real_cpu_percent = psutil.cpu_percent

    def _slow_cpu_percent(*args, **kwargs):
        time.sleep(2.0)
        return real_cpu_percent(*args, **kwargs)

    monkeypatch.setattr(psutil, "cpu_percent", _slow_cpu_percent)

    transport = httpx.ASGITransport(app=mon.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        start = time.monotonic()
        metrics_task = asyncio.create_task(client.get("/dashboard/metrics"))
        health_task = asyncio.create_task(client.get("/health"))

        # On the unfixed code the metrics handler blocks the loop for ~3 s, so
        # this await cannot complete until it unblocks — the elapsed time
        # below captures the stall. With the fix the collection runs in a
        # thread and /health answers in milliseconds.
        health = await health_task
        elapsed = time.monotonic() - start
        metrics = await metrics_task

    assert health.status_code == 200
    assert elapsed < 1.0, f"/health took {elapsed:.2f}s while /dashboard/metrics was in flight"
    assert metrics.status_code == 200
    assert "system" in metrics.json()
