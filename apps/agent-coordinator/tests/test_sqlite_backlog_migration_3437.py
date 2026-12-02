"""#3437 pins: SQLite-fallback rows migrate back into Redis on recovery.

Messages stored in the SQLite fallback during a Redis outage became
invisible to /inbox and /history once Redis was back — list reads consult
SQLite only on a Redis exception and nothing migrated fallback rows, so a
task message sent during a blip was silently lost to the executor.

Now ``_maybe_migrate_sqlite_backlog`` drains the fallback table into the
Redis indexes on the store path and on list reads (COUNT-gated, 60 s
throttle while Redis flaps, Redis wins on id conflict, junk/stub rows
deleted not migrated), and a failed Redis store rolls back its partial
write instead of leaving a half-written record.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from agent_app.storage.message_storage import MessageStorage


class FakeRedis:
    """Minimal async Redis: hashes, strings, zsets. No ``keys``."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.ttls: dict[str, int] = {}
        self.fail_zadd_keys: set[str] = set()

    async def hset(self, key, mapping=None, *args, **kwargs):
        h = self.hashes.setdefault(key, {})
        if isinstance(mapping, str):
            args = (mapping,) + args
            mapping = None
        if mapping:
            h.update({str(k): str(v) for k, v in mapping.items()})
        for i in range(0, len(args) - 1, 2):
            h[str(args[i])] = str(args[i + 1])
        for k, v in kwargs.items():
            h[k] = str(v)

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def zadd(self, key, mapping):
        if key in self.fail_zadd_keys:
            raise ConnectionError(f"injected zadd failure on {key}")
        z = self.zsets.setdefault(key, {})
        for member, score in mapping.items():
            z[str(member)] = float(score)

    async def zrem(self, key, *members):
        z = self.zsets.get(key)
        if z:
            for m in members:
                z.pop(str(m), None)

    async def zremrangebyrank(self, key, start, stop):
        z = self.zsets.get(key)
        if not z:
            return 0
        ordered = sorted(z.items(), key=lambda kv: kv[1])
        n = len(ordered)
        lo = max(start + n, 0) if start < 0 else min(start, n)
        hi = min(stop + n, n - 1) if stop < 0 else min(stop, n - 1)
        removed = ordered[lo : hi + 1] if hi >= lo else []
        for member, _ in removed:
            z.pop(member, None)
        return len(removed)

    async def zremrangebyscore(self, key, min_score, max_score):
        z = self.zsets.get(key)
        if not z:
            return 0
        lo = float("-inf") if min_score == "-inf" else float(min_score)
        hi = float("inf") if max_score in ("+inf", "inf") else float(max_score)
        removed = [m for m, s in z.items() if lo <= s <= hi]
        for m in removed:
            z.pop(m, None)
        return len(removed)

    async def zrevrange(self, key, start, end):
        z = self.zsets.get(key, {})
        ordered = sorted(z.items(), key=lambda kv: kv[1], reverse=True)
        n = len(ordered)
        lo = max(start + n, 0) if start < 0 else min(start, n)
        hi = min(end + n, n - 1) if end < 0 else min(end, n - 1)
        return [m for m, _ in ordered[lo : hi + 1]] if hi >= lo else []

    async def zcard(self, key):
        return len(self.zsets.get(key, {}))

    async def zscore(self, key, member):
        z = self.zsets.get(key, {})
        return z.get(str(member))

    async def type(self, key):
        if key in self.zsets:
            return "zset"
        if key in self.hashes:
            return "hash"
        if key in self.strings:
            return "string"
        return "none"

    async def get(self, key):
        return self.strings.get(key)

    async def set(self, key, value, ex=None, **kwargs):
        self.strings[key] = value if isinstance(value, str) else str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def exists(self, key):
        return int(key in self.hashes or key in self.strings or key in self.zsets)

    async def delete(self, key):
        removed = 0
        for store in (self.hashes, self.strings, self.zsets):
            if key in store:
                del store[key]
                removed += 1
        return removed

    async def expire(self, key, seconds):
        self.ttls[key] = int(seconds)
        return True

    async def smembers(self, key):
        return set()

    async def aclose(self):
        return None


@pytest.fixture
def dual_storage(tmp_path):
    """MessageStorage with real SQLite; Redis attached per-test."""
    storage = MessageStorage(redis_url="redis://localhost:1", database_url=f"sqlite:///{tmp_path}/messages.db")
    asyncio.run(storage.start())  # redis connect fails → None; sqlite initialised
    yield storage
    asyncio.run(storage.stop())


def _msg(mid: str, receiver: str = "exec-1", minutes_ago: float = 0.0, status: str = "pending") -> dict:
    ts = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return {
        "message_id": mid,
        "sender": "provider-1",
        "recipient": receiver,
        "receiver_id": receiver,
        "content": "x",
        "timestamp": ts,
        "status": status,
    }


async def _sqlite_count(storage: MessageStorage) -> int:
    cursor = await storage.sqlite_conn.execute("SELECT COUNT(*) FROM messages")
    row = await cursor.fetchone()
    return row[0]


def test_outage_rows_migrate_on_recovery_read(dual_storage):
    s = dual_storage
    # Redis down → both stores land in SQLite.
    assert asyncio.run(s.store_message("m-1", _msg("m-1", minutes_ago=5.0))) is True
    assert asyncio.run(s.store_message("m-2", _msg("m-2", minutes_ago=1.0))) is True
    assert asyncio.run(_sqlite_count(s)) == 2

    # Redis recovers.
    s.redis = FakeRedis()  # type: ignore[assignment]
    msgs = asyncio.run(s.get_messages_by_receiver("exec-1", limit=10))
    assert {m["message_id"] for m in msgs} == {"m-1", "m-2"}
    # Backlog drained; flag settled.
    assert asyncio.run(_sqlite_count(s)) == 0
    assert s._sqlite_backlog is False
    # Rows are now in the receiver index.
    assert set(s.redis.zsets["messages:receiver:exec-1"]) == {"m-1", "m-2"}
    # And in the unread index (both still pending).
    assert set(s.redis.zsets["messages:unread:exec-1"]) == {"m-1", "m-2"}


def test_migration_triggered_by_store_path(dual_storage):
    s = dual_storage
    asyncio.run(s.store_message("m-1", _msg("m-1")))  # sqlite (redis None)
    s.redis = FakeRedis()  # type: ignore[assignment]
    # A new store on healthy Redis also drains the backlog.
    assert asyncio.run(s.store_message("m-new", _msg("m-new"))) is True
    assert asyncio.run(_sqlite_count(s)) == 0
    assert "m-1" in s.redis.zsets["messages:receiver:exec-1"]


def test_redis_wins_on_id_conflict(dual_storage):
    s = dual_storage
    asyncio.run(s.store_message("dup-1", _msg("dup-1", minutes_ago=10.0)))
    s.redis = FakeRedis()  # type: ignore[assignment]
    # Same id re-stored after recovery with different content.
    newer = _msg("dup-1", minutes_ago=0.0)
    newer["content"] = "newer-version"
    assert asyncio.run(s.store_message("dup-1", newer)) is True
    # Now force a backlog row for the same id to exist in sqlite (simulating
    # an outage write that raced the recovery write).
    cursor = s.sqlite_conn
    asyncio.run(
        cursor.execute(
            "INSERT OR REPLACE INTO messages (message_id, data, sender, receiver, timestamp, status) VALUES (?,?,?,?,?,?)",
            # #3832: timestamp must be inside MESSAGE_TTL_SECONDS — the
            # backlog scan no longer hydrates expired rows (they are the
            # purge's job), so epoch-0 would leave this row behind.
            ("dup-1", json.dumps(_msg("dup-1", minutes_ago=30.0)), "provider-1", "exec-1", time.time(), "pending"),
        )
    )
    asyncio.run(cursor.commit())
    s._sqlite_backlog = True  # pretend the flag was set

    msgs = asyncio.run(s.get_messages_by_receiver("exec-1", limit=10))
    dup = [m for m in msgs if m["message_id"] == "dup-1"]
    assert len(dup) == 1
    assert dup[0]["content"] == "newer-version"  # redis version survived
    assert asyncio.run(_sqlite_count(s)) == 0


def test_stub_and_junk_rows_deleted_not_migrated(dual_storage):
    s = dual_storage
    # Party-less stub (pre-#3438 shape) + unparseable row.
    asyncio.run(
        s.sqlite_conn.execute(
            "INSERT INTO messages (message_id, data, status) VALUES (?, ?, ?)",
            ("stub-1", json.dumps({"status": "delivered"}), "delivered"),
        )
    )
    asyncio.run(s.sqlite_conn.execute("INSERT INTO messages (message_id, data) VALUES ('junk-1', 'not-json')"))
    asyncio.run(s.sqlite_conn.commit())
    s._sqlite_backlog = True
    s.redis = FakeRedis()  # type: ignore[assignment]

    asyncio.run(s.get_all_messages(limit=10))
    assert asyncio.run(_sqlite_count(s)) == 0
    assert "message:stub-1" not in s.redis.hashes
    assert "message:junk-1" not in s.redis.hashes


def test_failed_redis_store_rolls_back_partial_write(dual_storage):
    """A store that dies mid-write must not leave hash/index debris."""
    s = dual_storage
    r = FakeRedis()
    # Fail the global timestamp zadd — the last index write — so the hash,
    # sender and receiver index entries are already in place.
    r.fail_zadd_keys.add("messages:timestamp")
    s.redis = r  # type: ignore[assignment]

    # store_message falls back to sqlite on redis failure — that's fine; the
    # pin is that no half-written redis record survives.
    assert asyncio.run(s.store_message("m-1", _msg("m-1"))) is True
    assert "message:m-1" not in r.hashes
    assert "m-1" not in r.zsets.get("messages:receiver:exec-1", {})
    assert "m-1" not in r.zsets.get("messages:sender:provider-1", {})
    assert "m-1" not in r.zsets.get("messages:timestamp", {})
