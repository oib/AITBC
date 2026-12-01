"""#3436 pins: /inbox?unread_only must page unread from a dedicated index.

Before the fix, ``unread_only`` fetched the newest ``limit`` receiver-index
rows and filtered read ones *after* the limit — ~100 read junk messages
pushed an older unread ``task_request``/``task_attest`` out of view forever,
and the receiver-index rank trim (MAX_INDEXED_MESSAGES_PER_AGENT) could drop
unread entries outright. ``offset`` was accepted nowhere, so there was no way
to page deeper.

Now ``MessageStorage`` maintains ``messages:unread:{receiver}`` — populated
on store, drained on ``update_message_status(..., "read")`` and
``delete_message``, lazily backfilled once per agent from the receiver index
for pre-existing messages — and ``/inbox`` serves ``unread_only`` and
``offset`` from it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent_app.storage.message_storage import (
    MAX_INDEXED_MESSAGES_PER_AGENT,
    MessageStorage,
)


class FakeRedis:
    """Minimal async Redis: hashes, strings, zsets. No ``keys``."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.ttls: dict[str, int] = {}

    async def hset(self, key, mapping=None, *args, **kwargs):
        h = self.hashes.setdefault(key, {})
        # redis-py accepts hset(k, mapping={...}), hset(k, field, value),
        # and hset(k, field, value, field2, value2, ...).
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


def _storage(redis: FakeRedis) -> MessageStorage:
    s = MessageStorage(redis_url="redis://unused")
    s.redis = redis  # type: ignore[assignment]
    s.sqlite_conn = None
    return s


def _msg(mid: str, receiver: str = "exec-1", minutes_ago: float = 0.0, status: str = "pending") -> dict:
    ts = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return {
        "message_id": mid,
        "sender_id": "provider-1",
        "receiver_id": receiver,
        "content": "x",
        "timestamp": ts,
        "status": status,
    }


@pytest.mark.asyncio
async def test_unread_survives_read_junk_flood():
    """The audit repro: ~100 read junk messages must not hide an older unread."""
    r = FakeRedis()
    s = _storage(r)
    await s.store_message("unread-old", _msg("unread-old", minutes_ago=120.0))
    for i in range(150):
        await s.store_message(f"junk-{i}", _msg(f"junk-{i}", minutes_ago=119.0 - i, status="read"))

    unread = await s.get_unread_messages_by_receiver("exec-1", limit=100)
    assert [m["message_id"] for m in unread] == ["unread-old"]


@pytest.mark.asyncio
async def test_unread_index_paginates_with_offset():
    r = FakeRedis()
    s = _storage(r)
    for i in range(5):
        await s.store_message(f"u-{i}", _msg(f"u-{i}", minutes_ago=float(i)))

    page1 = await s.get_unread_messages_by_receiver("exec-1", limit=2, offset=0)
    page2 = await s.get_unread_messages_by_receiver("exec-1", limit=2, offset=2)
    page3 = await s.get_unread_messages_by_receiver("exec-1", limit=2, offset=4)
    assert [m["message_id"] for m in page1] == ["u-0", "u-1"]
    assert [m["message_id"] for m in page2] == ["u-2", "u-3"]
    assert [m["message_id"] for m in page3] == ["u-4"]


@pytest.mark.asyncio
async def test_mark_read_removes_from_unread_index():
    r = FakeRedis()
    s = _storage(r)
    await s.store_message("u-1", _msg("u-1"))
    await s.store_message("u-2", _msg("u-2", minutes_ago=1.0))

    assert await s.update_message_status("u-1", "read") is True
    unread = await s.get_unread_messages_by_receiver("exec-1", limit=10)
    assert [m["message_id"] for m in unread] == ["u-2"]
    assert "u-1" not in r.zsets.get("messages:unread:exec-1", {})


@pytest.mark.asyncio
async def test_unread_survives_receiver_index_trim():
    """Receiver-index rank trim must never evict unread entries (#3436)."""
    r = FakeRedis()
    s = _storage(r)
    # Oldest message is the only unread; 1000+ newer read messages push it
    # past the receiver-index trim window.
    await s.store_message("unread-ancient", _msg("unread-ancient", minutes_ago=5000.0))
    for i in range(MAX_INDEXED_MESSAGES_PER_AGENT + 5):
        await s.store_message(f"r-{i}", _msg(f"r-{i}", minutes_ago=4000.0 - i, status="read"))

    assert "unread-ancient" not in r.zsets.get("messages:receiver:exec-1", {})
    unread = await s.get_unread_messages_by_receiver("exec-1", limit=10)
    assert [m["message_id"] for m in unread] == ["unread-ancient"]


@pytest.mark.asyncio
async def test_backfill_covers_pre_index_unread():
    """Messages stored before the unread index existed are backfilled once."""
    r = FakeRedis()
    s = _storage(r)
    # Simulate pre-deploy state: hashes + receiver index only, no unread index.
    old = _msg("legacy-unread", minutes_ago=60.0)
    r.hashes["message:legacy-unread"] = {k: str(v) for k, v in old.items()}
    r.zsets.setdefault("messages:receiver:exec-1", {})["legacy-unread"] = 1.0
    r.hashes["message:legacy-read"] = {k: str(v) for k, v in _msg("legacy-read", minutes_ago=30.0, status="read").items()}
    r.zsets["messages:receiver:exec-1"]["legacy-read"] = 2.0

    unread = await s.get_unread_messages_by_receiver("exec-1", limit=10)
    assert [m["message_id"] for m in unread] == ["legacy-unread"]
    # Flag written → second call does not rebuild (idempotent anyway).
    assert "messages:unread:exec-1:built" in r.strings
    unread2 = await s.get_unread_messages_by_receiver("exec-1", limit=10)
    assert [m["message_id"] for m in unread2] == ["legacy-unread"]


@pytest.mark.asyncio
async def test_stale_unread_members_pruned_lazily():
    """A member whose hash expired or flipped read outside update_message_status
    is dropped from the index on read."""
    r = FakeRedis()
    s = _storage(r)
    await s.store_message("u-1", _msg("u-1"))
    # Simulate a status flip that bypassed update_message_status.
    r.hashes["message:u-1"]["status"] = "read"

    unread = await s.get_unread_messages_by_receiver("exec-1", limit=10)
    assert unread == []
    assert "u-1" not in r.zsets.get("messages:unread:exec-1", {})


@pytest.mark.asyncio
async def test_delete_message_drops_unread_membership():
    r = FakeRedis()
    s = _storage(r)
    await s.store_message("u-1", _msg("u-1"))
    await s.delete_message("u-1")
    assert await s.get_unread_messages_by_receiver("exec-1", limit=10) == []


@pytest.mark.asyncio
async def test_router_inbox_unread_uses_index_with_offset(monkeypatch):
    """/inbox?unread_only=true must call the unread-index query with offset."""
    from unittest.mock import AsyncMock, MagicMock

    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_app.config import settings
    from agent_app.routers import messages as messages_router

    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    storage = MagicMock()
    storage.get_unread_messages_by_receiver = AsyncMock(return_value=[])
    storage.get_messages_by_receiver = AsyncMock(return_value=[])
    fake_state = MagicMock(message_storage=storage)
    monkeypatch.setattr(messages_router, "state", fake_state)

    app = FastAPI()
    app.include_router(messages_router.router)
    client = TestClient(app)

    resp = client.get("/api/v1/agent/messages/inbox?agent_id=exec-1&unread_only=true&limit=25&offset=50")
    assert resp.status_code == 200
    assert resp.json()["offset"] == 50
    storage.get_unread_messages_by_receiver.assert_called_once_with("exec-1", 25, 50)
    storage.get_messages_by_receiver.assert_not_called()

    resp = client.get("/api/v1/agent/messages/inbox?agent_id=exec-1&limit=10&offset=30")
    assert resp.status_code == 200
    storage.get_messages_by_receiver.assert_called_with("exec-1", 10, 30)
