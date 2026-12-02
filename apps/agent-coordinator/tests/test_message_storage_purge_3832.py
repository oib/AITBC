"""#3832 pins — SQLite message fallback retention parity with Redis.

The Redis path expires every message hash after ``MESSAGE_TTL_SECONDS`` and
bounds its indexes; the SQLite fallback only purged on the store path, so an
idle fallback (Redis down, no new sends) kept expired rows forever and the
backlog hydration scan materialized them — including migrating long-dead
rows into Redis with a fresh TTL on recovery.

Now ``MessageStorage.purge_expired_messages`` is the public purge the
lifespan ``purge_expired_fallback_messages`` loop runs hourly, and the
backlog scan only hydrates rows inside the TTL window.
"""

from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")
pytest.importorskip("aiosqlite", reason="aiosqlite not installed")

from agent_app import lifespan, state  # noqa: E402
from agent_app.storage.message_storage import MESSAGE_TTL_SECONDS, MessageStorage  # noqa: E402


@pytest.fixture
async def sqlite_storage(tmp_path):
    storage = MessageStorage(redis_url="redis://localhost:6379/0", database_url=f"sqlite:///{tmp_path}/messages.db")
    storage.redis = None
    await storage.start()
    assert storage.sqlite_conn is not None
    yield storage
    await storage.stop()


async def _insert(storage: MessageStorage, message_id: str, timestamp: float | None) -> None:
    await storage.sqlite_conn.execute(  # type: ignore[union-attr]
        "INSERT INTO messages (message_id, data, sender, receiver, timestamp, status) VALUES (?, ?, ?, ?, ?, ?)",
        (message_id, "{}", "a", "b", timestamp, "pending"),
    )
    await storage.sqlite_conn.commit()  # type: ignore[union-attr]


async def _ids(storage: MessageStorage) -> set[str]:
    cursor = await storage.sqlite_conn.execute("SELECT message_id FROM messages")  # type: ignore[union-attr]
    return {row[0] for row in await cursor.fetchall()}


@pytest.mark.asyncio
async def test_purge_expired_messages_deletes_stale_rows_without_a_store(sqlite_storage):
    """The periodic purge must work with zero writes — the store-path purge
    never ran while Redis was down and traffic was idle."""
    await _insert(sqlite_storage, "stale-1", time.time() - MESSAGE_TTL_SECONDS - 60)
    await _insert(sqlite_storage, "fresh-1", time.time())

    await sqlite_storage.purge_expired_messages()

    assert await _ids(sqlite_storage) == {"fresh-1"}


@pytest.mark.asyncio
async def test_backlog_scan_skips_expired_rows(sqlite_storage):
    """Hydration must not materialize (or migrate) rows past the TTL — the
    Redis path would already have expired them."""
    await _insert(sqlite_storage, "stale-1", time.time() - MESSAGE_TTL_SECONDS - 60)
    await _insert(sqlite_storage, "fresh-1", time.time())
    # Party-less stub rows carry NULL timestamp and must still be scanned so
    # the drain deletes them (#3438 shape).
    await sqlite_storage.sqlite_conn.execute(  # type: ignore[union-attr]
        "INSERT INTO messages (message_id, data, status) VALUES ('stub-1', '{}', 'delivered')"
    )
    await sqlite_storage.sqlite_conn.commit()  # type: ignore[union-attr]

    sqlite_storage._sqlite_backlog = True
    rows = await sqlite_storage._sqlite_backlog_rows()

    assert rows is not None
    assert {str(mid) for mid, _raw in rows} == {"fresh-1", "stub-1"}


@pytest.mark.asyncio
async def test_lifespan_purge_loop_invokes_storage_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hourly lifespan task must call the storage purge each pass."""
    storage = AsyncMock()
    monkeypatch.setattr(state, "message_storage", storage)

    class _Done(Exception):
        pass

    real_sleep = __import__("asyncio").sleep

    async def break_after_first(seconds: float) -> None:
        if seconds > 100:
            raise _Done
        await real_sleep(0)

    monkeypatch.setattr("asyncio.sleep", break_after_first)
    with pytest.raises(_Done):
        await lifespan.purge_expired_fallback_messages()
    storage.purge_expired_messages.assert_awaited_once_with()
