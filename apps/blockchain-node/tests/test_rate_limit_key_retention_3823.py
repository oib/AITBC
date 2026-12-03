"""#3823 (MEM-RPC-RATELIMIT-KEYS-1): the RPC rate-limit middleware must not
retain one key per client IP forever.

The middleware kept ``self._requests: dict[ip, list[float]]`` and trimmed the
timestamps inside each list on every request — but never deleted the per-IP
key itself. Internet scan traffic is mostly one-shot connections from
distinct source IPs, so the dict grew monotonically at ~150-250 B/IP for the
life of the process. The shared ``aitbc.security.RateLimiter`` already solves
exactly this (amortised ``_sweep_stale_keys`` + the ``_MAX_TRACKED_KEYS``
cap); these tests pin that the middleware's key table is swept and capped,
plus the unchanged behavior contract (N per window, 429 + Retry-After,
``rpc_rate_limited_total`` metric).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

import aitbc.security.rate_limiter as shared_rate_limiter
from aitbc_chain.app import RateLimitMiddleware
from aitbc_chain.metrics import metrics_registry


async def _ok_app(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def _scope(ip: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": "/rpc/blocks",
        "query_string": b"",
        "headers": [],
        "client": (ip, 4321),
    }


def _request(middleware: RateLimitMiddleware, ip: str) -> tuple[int, dict[str, str]]:
    """Drive the middleware directly as ASGI and capture the response."""

    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    asyncio.run(middleware(_scope(ip), receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
    return start["status"], headers


def _tracked_keys(middleware: RateLimitMiddleware) -> set[str]:
    return set(middleware._limiter._requests)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Controllable wall clock shared by the middleware and the limiter."""

    state = {"now": 1_700_000_000.0}
    monkeypatch.setattr(time, "time", lambda: state["now"])
    return state


class TestKeyRetention:
    def test_one_shot_scanner_keys_are_swept_after_window(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=5, window_seconds=60)
        for i in range(50):
            status, _ = _request(mw, f"10.9.8.{i}")
            assert status == 200
        assert len(_tracked_keys(mw)) == 50

        # Two windows later the scan IPs are stale; the next request (from
        # anyone) runs the amortised sweep and the table must shrink to just
        # the live key — before the fix every key stayed forever.
        clock["now"] += 120.0
        status, _ = _request(mw, "192.0.2.200")
        assert status == 200
        assert _tracked_keys(mw) == {"192.0.2.200"}

    def test_key_table_is_capped(self, monkeypatch: pytest.MonkeyPatch, clock: Any) -> None:
        monkeypatch.setattr(shared_rate_limiter, "_MAX_TRACKED_KEYS", 10)
        mw = RateLimitMiddleware(_ok_app, max_requests=100, window_seconds=60)
        # Distinct keys inside one window: no sweep can free them, only the
        # cap eviction bounds the table.
        for i in range(40):
            clock["now"] += 0.001  # keep timestamps distinct within the window
            status, _ = _request(mw, f"10.1.{i // 256}.{i % 256}")
            assert status == 200
            assert len(_tracked_keys(mw)) <= 10


class TestBehaviorContract:
    def test_allows_up_to_max_requests_then_429(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=3, window_seconds=60)
        for _ in range(3):
            status, _ = _request(mw, "10.0.0.1")
            assert status == 200
        status, headers = _request(mw, "10.0.0.1")
        assert status == 429
        assert headers["retry-after"] == "60"

    def test_429_increments_rpc_rate_limited_total(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=1, window_seconds=60)
        before = metrics_registry._counters.get("rpc_rate_limited_total", 0.0)
        _request(mw, "10.0.0.2")
        status, _ = _request(mw, "10.0.0.2")
        assert status == 429
        assert metrics_registry._counters.get("rpc_rate_limited_total") == before + 1

    def test_sliding_window_recovers(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=1, window_seconds=60)
        assert _request(mw, "10.0.0.3")[0] == 200
        assert _request(mw, "10.0.0.3")[0] == 429
        clock["now"] += 61.0
        assert _request(mw, "10.0.0.3")[0] == 200

    def test_distinct_ips_have_independent_buckets(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=1, window_seconds=60)
        assert _request(mw, "10.0.0.4")[0] == 200
        assert _request(mw, "10.0.0.4")[0] == 429
        assert _request(mw, "10.0.0.5")[0] == 200

    def test_non_http_scopes_pass_through(self, clock: Any) -> None:
        mw = RateLimitMiddleware(_ok_app, max_requests=1, window_seconds=60)

        async def run() -> None:
            scope = {"type": "websocket", "client": ("10.0.0.6", 1)}

            async def receive() -> dict[str, Any]:
                return {"type": "websocket.connect"}

            async def send(message: dict[str, Any]) -> None:
                pass

            await mw(scope, receive, send)

        asyncio.run(run())  # must not raise or count against any bucket
        assert "10.0.0.6" not in _tracked_keys(mw)
