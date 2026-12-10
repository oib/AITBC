"""#3854 (MEM-AUTHMEM-RATELIMIT-1): the in-memory rate-limit fallback must not
retain one dict key per distinct user_id/API key forever.

``aitbc.auth.middleware.RateLimiter.memory_requests`` is
``dict[str, deque[float]]`` keyed by ``user_id``. ``_is_allowed_memory``
purged expired timestamps inside each deque but never deleted the dict key
or empty deques — so once the memory path engaged (only when
``redis_client is None``, i.e. during a Redis outage) every distinct
user_id / API key pinned a permanent entry for the life of the process.

The shared ``aitbc.security.RateLimiter`` already solves this with an
amortised stale-key sweep plus a ``_MAX_TRACKED_KEYS`` cap that evicts the
stalest entry; these tests pin the same semantics here: the dict stays
bounded, eviction is stalest-first (an evicted key is reset, never refused),
and the allow/deny contract is unchanged.
"""

from __future__ import annotations

import time
from collections import deque

import pytest

import aitbc.auth.middleware as auth_middleware
from aitbc.auth.middleware import RateLimiter


def _memory_limiter(monkeypatch: pytest.MonkeyPatch, cap: int = 100) -> RateLimiter:
    """A RateLimiter with Redis disabled and a small tracked-key cap."""
    monkeypatch.setattr(auth_middleware, "_MAX_TRACKED_KEYS", cap)
    limiter = RateLimiter(redis_url="redis://127.0.0.1:1/0")
    limiter._redis_connect_attempted = True
    limiter.redis_client = None  # force the memory path regardless of env
    return limiter


async def test_memory_requests_bounded_under_many_distinct_users(monkeypatch: pytest.MonkeyPatch) -> None:
    cap = 100
    limiter = _memory_limiter(monkeypatch, cap)

    for i in range(cap * 5):
        result = await limiter.is_allowed(f"user-{i}", "default")
        assert result["allowed"] is True

    assert len(limiter.memory_requests) <= cap


async def test_evicted_key_is_reset_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    cap = 10
    limiter = _memory_limiter(monkeypatch, cap)

    for i in range(cap):
        await limiter.is_allowed(f"user-{i}", "default")

    # user-0 was the stalest; its slot is recycled for user-10.
    await limiter.is_allowed("user-new", "default")
    assert len(limiter.memory_requests) <= cap
    assert "user-0" not in limiter.memory_requests
    assert "user-new" in limiter.memory_requests

    # The evicted user simply gets a fresh window — still allowed.
    again = await limiter.is_allowed("user-0", "default")
    assert again["allowed"] is True


async def test_rate_limit_contract_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = _memory_limiter(monkeypatch, 1000)

    # default role: 100 requests / 3600s window
    for _ in range(100):
        assert (await limiter.is_allowed("busy-user", "default"))["allowed"] is True
    denied = await limiter.is_allowed("busy-user", "default")
    assert denied["allowed"] is False
    assert denied["remaining"] == 0
    assert denied["reset_time"] > time.time()

    # A different user is unaffected.
    assert (await limiter.is_allowed("other-user", "default"))["allowed"] is True


async def test_stale_and_empty_keys_are_swept(monkeypatch: pytest.MonkeyPatch) -> None:
    cap = 1000
    limiter = _memory_limiter(monkeypatch, cap)
    now = time.time()

    # Seed stale keys directly: one fully expired, one empty, one fresh.
    limiter.memory_requests["stale"] = deque([now - 7200.0])
    limiter.memory_requests["empty"] = deque()
    limiter.memory_requests["fresh"] = deque([now - 10.0])
    limiter._memory_last_sweep = 0.0  # force the sweep branch on next call

    await limiter.is_allowed("newcomer", "default")

    assert "stale" not in limiter.memory_requests
    assert "empty" not in limiter.memory_requests
    assert "fresh" in limiter.memory_requests
