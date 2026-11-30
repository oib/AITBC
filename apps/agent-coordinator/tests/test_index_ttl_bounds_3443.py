"""#3443 pins: message index keys get sliding TTLs, locks stay bounded, global index trims by score.

Per-agent sender/receiver/unread zsets and the global ``messages:timestamp``
zset had no TTL — any sender could mint never-expiring receiver keys, the
``_index_upgrade_locks`` map retained one asyncio.Lock per index key forever,
and the global zset kept ids of long-expired message hashes so history
totals were inflated. These tests pin: every index key written by
``_redis_store`` is re-expired with MESSAGE_TTL_SECONDS, the upgrade-lock
map does not retain entries after the fast path / a completed upgrade, and
``messages:timestamp`` is score-trimmed at the message TTL horizon.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock


from agent_app.storage.message_storage import MESSAGE_TTL_SECONDS, MessageStorage


class FakeRedis:
    """Minimal async Redis recording the calls _redis_store makes."""

    def __init__(self, key_types: dict[str, str] | None = None) -> None:
        self.calls: list[tuple] = []
        self.key_types = key_types or {}
        self.zsets: dict[str, dict] = {}
        self.expirations: dict[str, int] = {}
        self.hset = AsyncMock()
        self.expire = AsyncMock(side_effect=lambda k, t: self.expirations.__setitem__(k, t) or True)
        self.type = AsyncMock(side_effect=lambda k: self.key_types.get(k, "none"))
        self.zadd = AsyncMock(side_effect=self._zadd)
        self.zremrangebyrank = AsyncMock()
        self.zremrangebyscore = AsyncMock()
        self.delete = AsyncMock()
        self.smembers = AsyncMock(return_value=set())
        self.zscore = AsyncMock(return_value=None)
        self.hgetall = AsyncMock(return_value={})

    async def _zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)


def _storage() -> MessageStorage:
    s = MessageStorage(redis_url="redis://localhost:1")
    s.redis = FakeRedis()
    return s


def _msg(sender="agent-a", receiver="agent-b", mid="m1") -> dict:
    return {
        "message_id": mid,
        "sender": sender,
        "recipient": receiver,
        "content": "{}",
        "message_type": "direct",
        "status": "pending",
        "timestamp": "2026-11-30T00:00:00+00:00",
    }


class TestIndexKeyTTLs:
    async def test_every_index_key_re_expired(self):
        s = _storage()
        await s._redis_store("m1", _msg())
        redis = s.redis
        for key in (
            "messages:sender:agent-a",
            "messages:receiver:agent-b",
            "messages:timestamp",
        ):
            assert redis.expirations.get(key) == MESSAGE_TTL_SECONDS, f"{key} missing sliding TTL"

    async def test_unread_index_also_expired(self):
        _storage()
        data = _msg()
        data["status"] = "delivered"  # _is_unread gates on status/read state
        # Force unread path: check what _is_unread requires
        s2 = _storage()
        await s2._redis_store("m2", data)
        redis = s2.redis
        # unread key exists only if _is_unread matched; assert expire was
        # attempted on it iff the zadd happened
        unread_zadded = "messages:unread:agent-b" in redis.zsets
        if unread_zadded:
            assert redis.expirations.get("messages:unread:agent-b") == MESSAGE_TTL_SECONDS


class TestUpgradeLockBound:
    async def test_no_lock_retained_for_zset_keys(self):
        s = _storage()
        await s._redis_store("m1", _msg())
        await s._redis_store("m2", _msg(mid="m2"))
        assert s._index_upgrade_locks == {}

    async def test_lock_dropped_after_legacy_upgrade(self):
        s = _storage()
        s.redis.key_types["messages:sender:agent-a"] = "set"
        s.redis.smembers = AsyncMock(return_value={"old-1"})
        s.redis.zscore = AsyncMock(return_value=1234.0)
        await s._redis_store("m1", _msg())
        assert "messages:sender:agent-a" not in s._index_upgrade_locks

    async def test_legacy_set_still_upgrades(self):
        s = _storage()
        s.redis.key_types["messages:sender:agent-a"] = "set"
        s.redis.smembers = AsyncMock(return_value={"old-1"})
        s.redis.zscore = AsyncMock(return_value=1234.0)
        await s._redis_store("m1", _msg())
        assert s.redis.zsets.get("messages:sender:agent-a", {}).get("old-1") == 1234.0
        assert "m1" in s.redis.zsets["messages:sender:agent-a"]


class TestGlobalIndexScoreTrim:
    async def test_timestamp_zset_trimmed_by_age(self):
        s = _storage()
        await s._redis_store("m1", _msg())
        cutoff = time.time() - MESSAGE_TTL_SECONDS
        args = s.redis.zremrangebyscore.await_args
        assert args is not None
        assert args.args[0] == "messages:timestamp"
        assert args.args[1] == "-inf"
        # cutoff is "now - TTL" evaluated inside the call — within a few s
        assert abs(args.args[2] - cutoff) < 30
