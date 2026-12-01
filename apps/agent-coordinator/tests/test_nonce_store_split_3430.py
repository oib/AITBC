"""#3430 pins: nonce store Redis/memory split must not strand or replay.

Three defects pinned here:

* ``_consume`` with a healthy Redis never checked ``_memory`` — a nonce
  issued during a Redis blip became unconsumable the moment Redis
  recovered (spurious 403s on logins/registrations).
* ``_dedup`` had the same split in the dangerous direction — a marker
  written during a blip was invisible once Redis was healthy, so a
  replayed (agent, nonce) pair passed a second time.
* ``_memory`` was never purged — an outage slowly filled it — and the
  Redis < 6.2 consume fallback was a non-atomic get-then-delete.

Fixes pinned: consume falls back to memory on a Redis miss, dedup checks
memory first, the memory map sweeps expired entries on a time check and is
hard-capped, and old-Redis consume goes through an atomic Lua GET+DEL.
"""

from __future__ import annotations

import time

import pytest

from agent_app.services import nonce_store
from agent_app.services.nonce_store import NonceStore


class FakeAsyncRedis:
    """Async redis stand-in with GETDEL (>= 6.2)."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def getdel(self, key):
        return self.data.pop(key, None)


class OldRedis(FakeAsyncRedis):
    """Redis < 6.2: no GETDEL attribute, but EVAL exists — consume must stay atomic."""

    getdel = None  # type: ignore[assignment]

    async def eval(self, script, numkeys, *keys):
        assert "GET" in script and "DEL" in script
        return self.data.pop(keys[0], None)


@pytest.fixture
def store() -> NonceStore:
    return NonceStore()


class TestConsumeMemoryFallback:
    async def test_blip_issued_nonce_consumable_after_recovery(self, monkeypatch, store):
        # Issue while Redis is down -> lands in _memory.
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: None)
        nonce = await store.issue_registration_nonce("agent-1")

        # Redis recovers: consume must find the memory-resident nonce.
        redis = FakeAsyncRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        assert await store.consume_registration_nonce("agent-1", nonce) is True
        # One-time: second consume fails everywhere.
        assert await store.consume_registration_nonce("agent-1", nonce) is False

    async def test_redis_miss_still_checks_memory(self, monkeypatch, store):
        redis = FakeAsyncRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        store._memory_set("agentnonce:reg:a:n1", "n1", 300)
        assert await store.consume_registration_nonce("a", "n1") is True

    async def test_redis_hit_does_not_need_memory(self, monkeypatch, store):
        redis = FakeAsyncRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        nonce = await store.issue_registration_nonce("agent-2")
        assert "agentnonce:reg:agent-2:" + nonce in redis.data
        assert store._memory == {}
        assert await store.consume_registration_nonce("agent-2", nonce) is True


class TestDedupMemoryCheck:
    async def test_blip_marker_blocks_replay_after_recovery(self, monkeypatch, store):
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: None)
        assert await store.check_request_nonce("agent-1", "n1", 300) is True

        redis = FakeAsyncRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        # Same (agent, nonce) must still be refused — the memory marker
        # counts even though Redis has no record of it.
        assert await store.check_request_nonce("agent-1", "n1", 300) is False
        # A different nonce is unaffected.
        assert await store.check_request_nonce("agent-1", "n2", 300) is True

    async def test_redis_marker_still_blocks(self, monkeypatch, store):
        redis = FakeAsyncRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        assert await store.check_request_nonce("a", "n1", 60) is True
        assert await store.check_request_nonce("a", "n1", 60) is False


class TestOldRedisAtomicConsume:
    async def test_eval_getdel_consumes_once(self, monkeypatch, store):
        redis = OldRedis()
        monkeypatch.setattr(nonce_store, "_shared_redis", lambda: redis)
        nonce = await store.issue_registration_nonce("agent-3")
        assert await store.consume_registration_nonce("agent-3", nonce) is True
        assert await store.consume_registration_nonce("agent-3", nonce) is False


class TestMemorySweep:
    def test_expired_entries_swept_on_write(self, monkeypatch, store):
        monkeypatch.setattr(nonce_store, "MEMORY_NONCE_SWEEP_INTERVAL_SECONDS", 0.0)
        store._memory["dead"] = ("v", time.time() - 1)
        store._memory["live"] = ("v", time.time() + 300)
        store._memory_set("new", "v", 300)
        assert "dead" not in store._memory
        assert "live" in store._memory
        assert "new" in store._memory

    def test_hard_cap_evicts_soonest_expiry(self, monkeypatch, store):
        monkeypatch.setattr(nonce_store, "MEMORY_NONCE_MAX_ENTRIES", 3)
        monkeypatch.setattr(nonce_store, "MEMORY_NONCE_SWEEP_INTERVAL_SECONDS", 0.0)
        now = time.time()
        store._memory.update(
            {
                "oldest": ("v", now + 10),
                "mid": ("v", now + 100),
                "newest": ("v", now + 200),
                "extra1": ("v", now + 300),
                "extra2": ("v", now + 400),
            }
        )
        store._memory_set("trigger", "v", 300)
        # Sweep runs before the insert, so the map tops out at cap+1.
        assert len(store._memory) == 4
        assert "oldest" not in store._memory
        assert "mid" not in store._memory
        assert "extra2" in store._memory
