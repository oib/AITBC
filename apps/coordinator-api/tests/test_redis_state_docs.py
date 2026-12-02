"""#1533 pins: RedisStateManager per-key docs carry TTL and enumerate via SCAN.

Hash fields cannot expire individually, so exchange payments moved to
``set_doc``/``get_doc``/``docs`` — one Redis string key per payment with
``EX``, enumerated with ``SCAN`` batches (never KEYS/HGETALL).
"""

from __future__ import annotations

import time

import pytest

from coordinator_api.contexts.infrastructure.services.redis_state import RedisStateManager


class _FakeRedis:
    """String-key stand-in: set(ex=), get, scan, delete."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.scan_calls = 0

    async def set(self, key, value, ex=None):
        self.strings[key] = value
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def get(self, key):
        return self.strings.get(key)

    async def delete(self, *keys):
        n = 0
        for k in keys:
            n += int(self.strings.pop(k, None) is not None)
        return n

    async def scan(self, cursor, match=None, count=None):
        self.scan_calls += 1
        prefix = (match or "*").rstrip("*")
        return 0, [k for k in self.strings if k.startswith(prefix)]


def _manager_with_redis(r: _FakeRedis) -> RedisStateManager:
    m = RedisStateManager()
    m._redis = r
    m._initialized = True
    return m


@pytest.mark.asyncio
async def test_set_doc_stores_json_with_ttl():
    r = _FakeRedis()
    m = _manager_with_redis(r)
    await m.set_doc("exchange", "pay-1", {"payment_id": "pay-1", "status": "pending"}, ttl=3600)

    assert r.ttls["aitbc:coordinator:exchange:pay-1"] == 3600
    got = await m.get_doc("exchange", "pay-1")
    assert got == {"payment_id": "pay-1", "status": "pending"}


@pytest.mark.asyncio
async def test_docs_enumerates_via_scan_and_expires():
    r = _FakeRedis()
    m = _manager_with_redis(r)
    await m.set_doc("exchange", "p1", {"a": 1}, ttl=100)
    await m.set_doc("exchange", "p2", {"a": 2}, ttl=100)
    # A hash-namespace key and another namespace must not leak into docs().
    r.strings["aitbc:coordinator:exchange"] = "{}"  # the old hash key shape
    r.strings["aitbc:coordinator:other:x"] = "{}"

    docs = await m.docs("exchange")
    assert set(docs) == {"p1", "p2"}
    assert docs["p1"] == {"a": 1}
    assert r.scan_calls >= 1


@pytest.mark.asyncio
async def test_docs_memory_fallback():
    m = RedisStateManager()
    m._redis = None
    await m.set_doc("exchange", "p1", {"a": 1}, ttl=100)
    docs = await m.docs("exchange")
    assert docs == {"p1": {"a": 1}}
    await m.delete_doc("exchange", "p1")
    assert await m.docs("exchange") == {}


def _patched_clock(monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    return advance


@pytest.mark.asyncio
async def test_memory_doc_ttl_expires_lazily(monkeypatch):
    advance = _patched_clock(monkeypatch)
    m = RedisStateManager()
    m._redis = None

    await m.set_doc("exchange", "pay-ttl", {"status": "pending"}, ttl=5)
    assert await m.get_doc("exchange", "pay-ttl") == {"status": "pending"}

    advance(6)
    assert await m.get_doc("exchange", "pay-ttl") is None
    assert "exchange:pay-ttl" not in m._memory


@pytest.mark.asyncio
async def test_memory_docs_excludes_expired_documents(monkeypatch):
    advance = _patched_clock(monkeypatch)
    m = RedisStateManager()
    m._redis = None

    await m.set_doc("exchange", "expired", {"a": 1}, ttl=5)
    await m.set_doc("exchange", "retained", {"a": 2})

    advance(6)
    assert await m.docs("exchange") == {"retained": {"a": 2}}
    assert "exchange:expired" not in m._memory


@pytest.mark.asyncio
async def test_memory_cache_ttl_expires_lazily(monkeypatch):
    advance = _patched_clock(monkeypatch)
    m = RedisStateManager()
    m._redis = None

    await m.cache_set("exchange", "stats", {"volume": 1}, ttl=5)
    assert await m.cache_get("exchange", "stats") == {"volume": 1}

    advance(6)
    assert await m.cache_get("exchange", "stats") is None
    assert m._cache_key("exchange", "stats") not in m._memory


@pytest.mark.asyncio
async def test_memory_amortized_sweep_reclaims_unread_expired_docs(monkeypatch):
    advance = _patched_clock(monkeypatch)
    m = RedisStateManager()
    m._redis = None
    m._memory_sweep_interval_seconds = 1

    await m.set_doc("exchange", "expired-unread", {"a": 1}, ttl=5)
    advance(6)
    await m.set_doc("exchange", "later-write", {"a": 2})

    assert "exchange:expired-unread" not in m._memory
    assert m.memory_fallback_stats()["expired_keys"] == 1


@pytest.mark.asyncio
async def test_memory_lpush_is_bounded_and_keeps_newest_first():
    m = RedisStateManager()
    m._redis = None
    m._memory_list_max_length = 3

    for i in range(5):
        await m.lpush("agents", "messages", {"n": i})

    assert await m.lrange("agents", "messages") == [{"n": 4}, {"n": 3}, {"n": 2}]


@pytest.mark.asyncio
async def test_memory_key_cap_evicts_oldest_ttl_tracked_document():
    m = RedisStateManager()
    m._redis = None
    m._memory_max_keys = 3

    for key in ("p1", "p2", "p3"):
        await m.set_doc("exchange", key, {"key": key})
    await m.set_doc("exchange", "p4", {"key": "p4"})

    assert len(m._memory) <= 3
    assert await m.get_doc("exchange", "p1") is None
    assert await m.docs("exchange") == {"p2": {"key": "p2"}, "p3": {"key": "p3"}, "p4": {"key": "p4"}}
    assert m.memory_fallback_stats()["evicted_keys"] == 1
