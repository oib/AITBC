"""
Message storage layer for persisting agent communication messages.

Primary backend is Redis.  When Redis is unavailable, the layer falls back to
a local SQLite database so messages are still durably stored on the
 coordinator node.
"""

import asyncio
import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote

from redis.exceptions import RedisError

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)

# Expected failure surface for the best-effort storage fallbacks below:
# filesystem/OS errors, JSON and timestamp decode (ValueError/TypeError/
# KeyError/AttributeError), lazy backend imports, sqlite driver errors
# (aiosqlite raises sqlite3.Error subclasses), and redis driver errors.
# Genuine BaseExceptions (incl. asyncio.CancelledError) still propagate
# (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ImportError,
    RuntimeError,
    sqlite3.Error,
    RedisError,
)

# Redis retention bounds (#1529): every key this module writes either carries
# a TTL or is rank-trimmed, so a busy coordinator cannot grow the keyspace
# without limit. Message records and their per-agent index entries share one
# TTL; subscriptions and peer connections get longer windows because they
# are re-written on (re)connect/subscribe, which slides the expiry forward.
MESSAGE_TTL_SECONDS = 7 * 24 * 60 * 60
SUBSCRIPTION_TTL_SECONDS = 30 * 24 * 60 * 60
PEER_TTL_SECONDS = 24 * 60 * 60


def _subscription_key(agent_id: str, topic: str) -> str:
    """Unambiguous Redis key for one (agent, topic) subscription hash (#3449).

    The raw ``subscription:{agent_id}:{topic}`` form collides whenever the
    pair boundary is ambiguous — agent ``victim`` on topic ``t1:t2`` and
    agent ``victim:t1`` on topic ``t2`` produce the same key, so one agent
    could overwrite or delete the other's subscription. Percent-encoding
    both parts makes the encoding injective: ``:`` becomes ``%3A`` and ``%``
    becomes ``%25``, so no two distinct pairs share a key.
    """
    return f"subscription:{quote(agent_id, safe='')}:{quote(topic, safe='')}"


# Per-agent index sets become zsets scored by message timestamp so reads can
# paginate with ZREVRANGE instead of SMEMBERS + fetch-all (#1529). The rank
# trim keeps only the newest entries per agent.
MAX_INDEXED_MESSAGES_PER_AGENT = 1_000
# Global timestamp zset bound — keeps the newest entries only.
MAX_TIMESTAMP_INDEX_ENTRIES = 100_000


class StorageUnavailableError(RuntimeError):
    """The subscription backend (Redis) is absent or unreachable.

    Raised instead of returning ``[]``/``False`` so callers can answer 503
    rather than reporting an empty result for a failed backend (#3451).
    """


class MessageStorage:
    """Redis-based message storage with a SQLite fallback."""

    def __init__(self, redis_url: str, database_url: str | None = None) -> None:
        """Initialize message storage with Redis and optional SQLite fallback."""
        import redis.asyncio as redis

        self.redis_url = redis_url
        self.redis: redis.Redis | None = None
        self.database_url = database_url
        self.sqlite_conn: Any | None = None
        self.sqlite_db_path: str | None = None
        # Per-index locks serializing the one-time SET→zset upgrade so two
        # coroutines can't interleave DELETE/ZADD and drop a concurrent
        # store's member (#2466).
        self._index_upgrade_locks: dict[str, asyncio.Lock] = {}
        # #3437: SQLite-fallback backlog tracking. ``None``/``True`` means a
        # COUNT check (or migration attempt) is due; ``False`` means the
        # fallback table holds no live (in-TTL) rows — expired rows left for
        # the purge do not re-arm the scan (#3832). ``_sqlite_migrate_after``
        # throttles retries while Redis is still flapping.
        self._sqlite_backlog: bool | None = None
        self._sqlite_migrate_after = 0.0

        if database_url and database_url.startswith("sqlite:///"):
            self.sqlite_db_path = database_url[len("sqlite:///") :]

    async def start(self) -> None:
        """Connect to Redis and prepare the SQLite fallback."""
        import redis.asyncio as redis

        try:
            self.redis = await redis.from_url(self.redis_url, decode_responses=True)
            logger.info("Message storage connected to Redis")
        except _OPS_ERRORS as e:
            logger.error("Could not connect to Redis: %s", e)
            self.redis = None

        if self.sqlite_db_path:
            try:
                import aiosqlite

                db_dir = os.path.dirname(self.sqlite_db_path) or "."
                os.makedirs(db_dir, exist_ok=True)
                self.sqlite_conn = await aiosqlite.connect(self.sqlite_db_path)
                # MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): WAL + busy_timeout
                # parity with the #3869 recipe — aiosqlite defaults leave the
                # rollback journal and ~5s busy wait in place.
                await self.sqlite_conn.execute("PRAGMA journal_mode=WAL")
                await self.sqlite_conn.execute("PRAGMA synchronous=NORMAL")
                await self.sqlite_conn.execute("PRAGMA busy_timeout=30000")
                await self.sqlite_conn.execute(
                    "CREATE TABLE IF NOT EXISTS messages ("
                    "message_id TEXT PRIMARY KEY, "
                    "data TEXT NOT NULL, "
                    "sender TEXT, "
                    "receiver TEXT, "
                    "timestamp REAL, "
                    "status TEXT DEFAULT 'pending')"
                )
                await self.sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender)")
                await self.sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_receiver ON messages(receiver)")
                await self.sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp)")
                await self.sqlite_conn.commit()
                logger.info("SQLite fallback initialised at %s", self.sqlite_db_path)
            except _OPS_ERRORS as e:
                logger.error("Could not initialise SQLite fallback: %s", e)
                self.sqlite_conn = None

    async def stop(self) -> None:
        """Close Redis and SQLite connections."""
        if self.redis:
            await self.redis.aclose()
            logger.info("Message storage disconnected from Redis")
        if self.sqlite_conn:
            try:
                await self.sqlite_conn.close()
                logger.info("Message storage SQLite connection closed")
            except _OPS_ERRORS as e:
                logger.error("Error closing SQLite fallback: %s", e)

    def _extract_sender(self, message_data: dict[str, Any]) -> str | None:
        return message_data.get("sender") or message_data.get("sender_id")

    def _extract_receiver(self, message_data: dict[str, Any]) -> str | None:
        return message_data.get("recipient") or message_data.get("receiver_id")

    def _timestamp_to_float(self, message_data: dict[str, Any]) -> float:
        timestamp_str = message_data.get("timestamp", datetime.now(UTC).isoformat())
        try:
            dt = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
            return dt.timestamp()
        except (TypeError, ValueError, AttributeError):
            try:
                return float(timestamp_str)
            except (TypeError, ValueError):
                return datetime.now(UTC).timestamp()

    # ------------------------------------------------------------------
    # SQLite fallback helpers
    # ------------------------------------------------------------------

    async def purge_expired_messages(self) -> int:
        """#3832: public retention purge for the lifespan sweeper.

        Same DELETE the store path runs, callable on a timer so an idle
        fallback (Redis down, no new sends) cannot keep expired rows
        forever. Returns the number of rows deleted.
        """
        return await self._sqlite_purge_expired()

    async def _sqlite_purge_expired(self) -> int:
        """Delete fallback rows past ``MESSAGE_TTL_SECONDS`` (#1554).

        The Redis path expires message hashes after 7 days; the SQLite
        fallback had no equivalent, so rows accumulated forever whenever
        Redis was unavailable. Runs on the store path — one indexed DELETE
        per write keeps the table bounded without a separate sweeper — and
        hourly from the lifespan task (#3832).
        """
        if not self.sqlite_conn:
            return 0
        try:
            cursor = await self.sqlite_conn.execute(
                # #3438: also purge party-less stub rows — status updates used
                # to INSERT (message_id, {"status": ...}) rows with NULL
                # timestamp that this purge never matched, growing forever.
                "DELETE FROM messages WHERE timestamp IS NULL OR timestamp < ?",
                (time.time() - MESSAGE_TTL_SECONDS,),
            )
            await self.sqlite_conn.commit()
            return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0
        except _OPS_ERRORS as e:
            logger.error("SQLite expiry purge failed: %s", e)
            return 0

    async def _sqlite_store(self, message_id: str, message_data: dict[str, Any]) -> bool:
        if not self.sqlite_conn:
            return False
        await self._sqlite_purge_expired()
        try:
            data = json.dumps(message_data)
            sender = self._extract_sender(message_data)
            receiver = self._extract_receiver(message_data)
            ts = self._timestamp_to_float(message_data)
            status = message_data.get("status", "pending")
            await self.sqlite_conn.execute(
                "INSERT OR REPLACE INTO messages (message_id, data, sender, receiver, timestamp, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, data, sender, receiver, ts, status),
            )
            await self.sqlite_conn.commit()
            logger.debug("Stored message %s in SQLite", message_id)
            # #3437: flag the backlog so the next healthy Redis store or list
            # read migrates this row back into the indexes.
            self._sqlite_backlog = True
            return True
        except _OPS_ERRORS as e:
            logger.error("SQLite store failed for %s: %s", message_id, e)
            return False

    async def _sqlite_get(self, message_id: str) -> dict[str, Any] | None:
        if not self.sqlite_conn:
            return None
        try:
            cursor = await self.sqlite_conn.execute("SELECT data FROM messages WHERE message_id = ?", (message_id,))
            row = await cursor.fetchone()
            if row:
                data: dict[str, Any] = json.loads(row[0])
                if "payload" in data:
                    data["payload"] = json.loads(data["payload"])
                # #3438: party-less stub rows (status-only, no sender or
                # receiver) are not messages — never surface them.
                if self._extract_sender(data) is None and self._extract_receiver(data) is None:
                    return None
                return data
            return None
        except _OPS_ERRORS as e:
            logger.error("SQLite get failed for %s: %s", message_id, e)
            return None

    async def _sqlite_update_status(self, message_id: str, status: str) -> bool:
        if not self.sqlite_conn:
            return False
        try:
            cursor = await self.sqlite_conn.execute("SELECT data FROM messages WHERE message_id = ?", (message_id,))
            row = await cursor.fetchone()
            if row:
                data = json.loads(row[0])
                data["status"] = status
                await self.sqlite_conn.execute(
                    "UPDATE messages SET data = ?, status = ? WHERE message_id = ?",
                    (json.dumps(data), status, message_id),
                )
            else:
                # #3438: UPDATE-only — never INSERT a party-less stub row for
                # a message SQLite never stored. Stubs had NULL timestamp
                # (invisible to the TTL purge) and resurfaced as content-less
                # records that made idempotent /send retries report success
                # without storing anything.
                return False
            await self.sqlite_conn.commit()
            return True
        except _OPS_ERRORS as e:
            logger.error("SQLite update status failed for %s: %s", message_id, e)
            return False

    async def _sqlite_get_by_field(self, field: str, value: str, limit: int, offset: int) -> list[dict[str, Any]]:
        if not self.sqlite_conn:
            return []
        if field not in {"sender", "receiver"}:
            raise ValueError(f"invalid message query field: {field}")
        try:
            cursor = await self.sqlite_conn.execute(
                f"SELECT data FROM messages WHERE {field} = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",  # nosec
                (value, limit, offset),
            )
            rows = await cursor.fetchall()
            messages = []
            for row in rows:
                data = json.loads(row[0])
                if "payload" in data:
                    data["payload"] = json.loads(data["payload"])
                messages.append(data)
            return messages
        except _OPS_ERRORS as e:
            logger.error("SQLite query failed for %s=%s: %s", field, value, e)
            return []

    async def _sqlite_get_by_pair(self, sender_id: str, receiver_id: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """#3444: SQLite fallback for ``get_messages_by_pair``."""
        if not self.sqlite_conn:
            return []
        try:
            cursor = await self.sqlite_conn.execute(
                "SELECT data FROM messages WHERE sender = ? AND receiver = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (sender_id, receiver_id, limit, offset),
            )
            rows = await cursor.fetchall()
            messages = []
            for row in rows:
                data = json.loads(row[0])
                if "payload" in data:
                    data["payload"] = json.loads(data["payload"])
                messages.append(data)
            return messages
        except _OPS_ERRORS as e:
            logger.error("SQLite pair query failed for %s->%s: %s", sender_id, receiver_id, e)
            return []

    async def _sqlite_count_by_field(self, field: str, value: str) -> int:
        """#3444: SQLite fallback for the per-agent filtered totals."""
        if not self.sqlite_conn:
            return 0
        if field not in {"sender", "receiver"}:
            raise ValueError(f"invalid message query field: {field}")
        try:
            cursor = await self.sqlite_conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE {field} = ?",  # nosec
                (value,),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0
        except _OPS_ERRORS as e:
            logger.error("SQLite count failed for %s=%s: %s", field, value, e)
            return 0

    async def _sqlite_count_by_pair(self, sender_id: str, receiver_id: str) -> int:
        """#3444: SQLite fallback for the pair-filtered total."""
        if not self.sqlite_conn:
            return 0
        try:
            cursor = await self.sqlite_conn.execute(
                "SELECT COUNT(*) FROM messages WHERE sender = ? AND receiver = ?",
                (sender_id, receiver_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0
        except _OPS_ERRORS as e:
            logger.error("SQLite pair count failed for %s->%s: %s", sender_id, receiver_id, e)
            return 0

    async def _sqlite_get_unread_by_field(self, receiver_id: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """SQLite fallback for ``get_unread_messages_by_receiver`` (#3436)."""
        if not self.sqlite_conn:
            return []
        try:
            cursor = await self.sqlite_conn.execute(
                "SELECT data FROM messages WHERE receiver = ? AND status != 'read' ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (receiver_id, limit, offset),
            )
            rows = await cursor.fetchall()
            messages = []
            for row in rows:
                data = json.loads(row[0])
                if "payload" in data:
                    data["payload"] = json.loads(data["payload"])
                if self._is_unread(data):
                    messages.append(data)
            return messages
        except _OPS_ERRORS as e:
            logger.error("SQLite unread query failed for receiver=%s: %s", receiver_id, e)
            return []

    async def _sqlite_get_all(self, limit: int, offset: int) -> list[dict[str, Any]]:
        if not self.sqlite_conn:
            return []
        try:
            cursor = await self.sqlite_conn.execute(
                "SELECT data FROM messages ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
            rows = await cursor.fetchall()
            messages = []
            for row in rows:
                data = json.loads(row[0])
                if "payload" in data:
                    data["payload"] = json.loads(data["payload"])
                # #3438: skip party-less stub rows in unfiltered history too.
                if self._extract_sender(data) is None and self._extract_receiver(data) is None:
                    continue
                messages.append(data)
            return messages
        except _OPS_ERRORS as e:
            logger.error("SQLite get_all failed: %s", e)
            return []

    async def _sqlite_count(self) -> int:
        if not self.sqlite_conn:
            return 0
        try:
            cursor = await self.sqlite_conn.execute("SELECT COUNT(*) FROM messages")
            row = await cursor.fetchone()
            return row[0] if row else 0
        except _OPS_ERRORS as e:
            logger.error("SQLite count failed: %s", e)
            return 0

    async def _sqlite_delete(self, message_id: str) -> bool:
        if not self.sqlite_conn:
            return False
        try:
            await self.sqlite_conn.execute("DELETE FROM messages WHERE message_id = ?", (message_id,))
            await self.sqlite_conn.commit()
            return True
        except _OPS_ERRORS as e:
            logger.error("SQLite delete failed for %s: %s", message_id, e)
            return False

    async def _trim_index(self, key: str, keep: int = MAX_INDEXED_MESSAGES_PER_AGENT) -> None:
        """Keep only the newest ``keep`` members of a message index zset.

        Indexes are scored by message timestamp (epoch), so the oldest
        entries sit at the lowest ranks; ``zremrangebyrank`` drops them.
        """
        await self.redis.zremrangebyrank(key, 0, -keep - 1)  # type: ignore[union-attr]

    async def _upgrade_legacy_message_index(self, index_key: str) -> None:
        """Convert pre-#1529 SET indexes to scored zsets, serialized per key.

        Older coordinator builds indexed per-agent inboxes with ``SADD``;
        #1529 moved them to ``ZADD`` + ``ZREVRANGE``. Leftover SET keys make
        reads and writes fail with WRONGTYPE while message hashes still exist.

        The conversion itself (TYPE → SMEMBERS → DELETE → ZADD) is not
        atomic, so callers serialize on a per-key lock and the type check
        inside re-observes the post-upgrade zset — without it, a second
        upgrader's ``DELETE`` could land after a concurrent ``store_message``
        ``ZADD`` and silently drop that message from the index (#2466).
        """
        if self.redis is None:
            return
        # #3443: fast path before touching the lock map — once a key is a
        # zset (or absent) no upgrade can ever be needed again, so don't
        # retain a lock entry for it. The map now only holds keys caught
        # mid-upgrade instead of growing one asyncio.Lock per agent forever.
        key_type = await self.redis.type(index_key)
        if key_type in {"zset", "none"}:
            return
        if key_type != "set":
            logger.warning("Unexpected Redis type %s for message index %s", key_type, index_key)
            return
        lock = self._index_upgrade_locks.setdefault(index_key, asyncio.Lock())
        async with lock:
            await self._upgrade_legacy_message_index_locked(index_key)
        # The key is a zset now — later callers take the fast path above and
        # never reach setdefault. Callers already holding this lock object
        # still serialize on it; dropping the dict entry cannot split the
        # critical section because the upgrade itself already completed.
        self._index_upgrade_locks.pop(index_key, None)

    async def _upgrade_legacy_message_index_locked(self, index_key: str) -> None:
        """Body of the SET→zset upgrade; caller must hold the per-key lock."""
        if self.redis is None:
            return
        key_type = await self.redis.type(index_key)
        if key_type in {"zset", "none"}:
            return
        if key_type != "set":
            logger.warning("Unexpected Redis type %s for message index %s", key_type, index_key)
            return
        members = await self.redis.smembers(index_key)
        scores: dict[str, float] = {}
        for mid in members:
            message_id = str(mid)
            score = await self.redis.zscore("messages:timestamp", message_id)
            if score is not None:
                scores[message_id] = float(score)
                continue
            data: dict[str, Any] = await self.redis.hgetall(f"message:{message_id}")  # type: ignore[assignment]
            if data:
                scores[message_id] = self._timestamp_to_float(data)
        await self.redis.delete(index_key)
        if scores:
            await self.redis.zadd(index_key, scores)
            await self._trim_index(index_key)
        logger.info("Upgraded legacy SET message index %s to zset (%d members)", index_key, len(scores))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def store_message(self, message_id: str, message_data: dict[str, Any]) -> bool:
        """Store a message, preferring Redis and falling back to SQLite."""
        if self.redis:
            if await self._redis_store(message_id, message_data):
                # #3437: Redis is back — drain rows the SQLite fallback
                # collected during the outage so they rejoin the indexes.
                await self._maybe_migrate_sqlite_backlog()
                return True
        return await self._sqlite_store(message_id, message_data)

    async def _redis_store(self, message_id: str, message_data: dict[str, Any]) -> bool:
        """Redis half of ``store_message``; False on failure.

        A failed write is rolled back best-effort — a half-written store
        (hash without index entries, or index entries without the hash)
        would be invisible to list reads (#3437).
        """
        redis = self.redis
        if redis is None:
            return False
        try:
            message_key = f"message:{message_id}"
            await redis.hset(message_key, mapping=message_data)  # type: ignore[arg-type]
            await redis.expire(message_key, MESSAGE_TTL_SECONDS)
            ts = self._timestamp_to_float(message_data)
            sender_id = self._extract_sender(message_data)
            if sender_id:
                sender_key = f"messages:sender:{sender_id}"
                await self._upgrade_legacy_message_index(sender_key)
                await redis.zadd(sender_key, {message_id: ts})
                await self._trim_index(sender_key)
                # #3443: sliding TTL — an index for an agent that never
                # sends again must not live forever; each store re-arms it.
                await redis.expire(sender_key, MESSAGE_TTL_SECONDS)
            receiver_id = self._extract_receiver(message_data)
            if receiver_id:
                receiver_key = f"messages:receiver:{receiver_id}"
                await self._upgrade_legacy_message_index(receiver_key)
                await redis.zadd(receiver_key, {message_id: ts})
                await self._trim_index(receiver_key)
                await redis.expire(receiver_key, MESSAGE_TTL_SECONDS)
                # #3436: unread membership lives in its own index so the
                # receiver-index rank trim (and read-junk flooding
                # /inbox?unread_only's post-limit filter) can never hide
                # an unread task_request/task_attest.
                if self._is_unread(message_data):
                    unread_key = f"messages:unread:{receiver_id}"
                    await redis.zadd(unread_key, {message_id: ts})
                    await self._trim_index(unread_key)
                    await redis.expire(unread_key, MESSAGE_TTL_SECONDS)
            await redis.zadd("messages:timestamp", {message_id: ts})
            await self._trim_index("messages:timestamp", MAX_TIMESTAMP_INDEX_ENTRIES)
            await redis.expire("messages:timestamp", MESSAGE_TTL_SECONDS)
            # #3443: the global index is score-trimmed by age too — rank
            # trimming alone kept ids of long-expired message hashes, so
            # history totals counted records Redis no longer holds.
            await redis.zremrangebyscore("messages:timestamp", "-inf", time.time() - MESSAGE_TTL_SECONDS)
            logger.debug("Stored message %s in Redis", message_id)
            return True
        except _OPS_ERRORS as e:
            logger.error("Redis store failed for %s: %s", message_id, e)
            await self._redis_cleanup_partial(message_id, message_data)
            return False

    async def _redis_cleanup_partial(self, message_id: str, message_data: dict[str, Any]) -> None:
        """Best-effort rollback of a half-written Redis store (#3437)."""
        redis = self.redis
        if redis is None:
            return
        try:
            sender_id = self._extract_sender(message_data)
            receiver_id = self._extract_receiver(message_data)
            if sender_id:
                await redis.zrem(f"messages:sender:{sender_id}", message_id)
            if receiver_id:
                await redis.zrem(f"messages:receiver:{receiver_id}", message_id)
                await redis.zrem(f"messages:unread:{receiver_id}", message_id)
            await redis.zrem("messages:timestamp", message_id)
        except _OPS_ERRORS:
            pass
        try:
            await redis.delete(f"message:{message_id}")
        except _OPS_ERRORS:
            pass

    async def _maybe_migrate_sqlite_backlog(self) -> None:
        """#3437: move SQLite-fallback rows into Redis once Redis is back.

        Rows written during a Redis outage lived only in SQLite; list reads
        consult SQLite solely on a Redis exception, so after recovery they
        were invisible to /inbox and /history — a task message sent during a
        blip was silently lost to the executor. Called on the store path and
        on list reads; a cheap COUNT gates the work and a 60 s throttle
        bounds retry cost while Redis is still flapping. Redis wins on id
        conflict — a row already re-stored after recovery is never
        overwritten. Junk rows (unparseable, or party-less stubs from the
        pre-#3438 bug) are deleted, not migrated.
        """
        redis = self.redis
        if redis is None or self.sqlite_conn is None:
            return
        if self._sqlite_backlog is False:
            return
        now = time.monotonic()
        if now < self._sqlite_migrate_after:
            return
        rows = await self._sqlite_backlog_rows()
        if rows is None:
            return
        await self._drain_sqlite_backlog(redis, rows)

    async def _sqlite_backlog_rows(self) -> list[tuple[Any, Any]] | None:
        """COUNT-gated scan of the fallback table; None when empty or error.

        #3832: the scan is TTL-bounded like the Redis indexes — rows past
        ``MESSAGE_TTL_SECONDS`` would already be expired there, so they are
        neither hydrated into memory nor migrated with a fresh TTL. They
        stay in the table for ``purge_expired_messages``/the store-path
        purge to delete. NULL-timestamp stub rows (#3438) are still scanned
        so the drain deletes them.
        """
        cutoff = time.time() - MESSAGE_TTL_SECONDS
        live = "timestamp IS NULL OR timestamp >= ?"
        try:
            cursor = await self.sqlite_conn.execute(  # type: ignore[union-attr]
                f"SELECT COUNT(*) FROM messages WHERE {live}",  # nosec
                (cutoff,),
            )
            row = await cursor.fetchone()
            if not row or row[0] == 0:
                self._sqlite_backlog = False
                return None
            cursor = await self.sqlite_conn.execute(  # type: ignore[union-attr]
                f"SELECT message_id, data FROM messages WHERE {live}",  # nosec
                (cutoff,),
            )
            rows: list[tuple[Any, Any]] = await cursor.fetchall()
            return rows
        except _OPS_ERRORS as e:
            logger.error("SQLite backlog scan failed: %s", e)
            return None

    async def _drain_sqlite_backlog(self, redis: Any, rows: list[tuple[Any, Any]]) -> None:
        """Migrate each fallback row into Redis; delete it from SQLite."""
        to_delete: list[str] = []
        incomplete = False
        for message_id, raw in rows:
            mid = str(message_id)
            outcome = await self._migrate_one_sqlite_row(redis, mid, raw)
            if outcome == "abort":
                incomplete = True
                break
            if outcome == "delete":
                to_delete.append(mid)
        if to_delete:
            try:
                await self.sqlite_conn.executemany("DELETE FROM messages WHERE message_id = ?", [(m,) for m in to_delete])  # type: ignore[union-attr]
                await self.sqlite_conn.commit()  # type: ignore[union-attr]
            except _OPS_ERRORS as e:
                logger.error("SQLite backlog delete failed: %s", e)
        if incomplete:
            # Redis still flapping — keep the backlog flagged and throttle
            # the next attempt to once a minute.
            self._sqlite_migrate_after = time.monotonic() + 60
        else:
            self._sqlite_backlog = False
            self._sqlite_migrate_after = 0.0
            logger.info("Migrated %d SQLite fallback message(s) into Redis", len(to_delete))

    async def _migrate_one_sqlite_row(self, redis: Any, mid: str, raw: Any) -> str:
        """Migrate one fallback row. Returns ``delete`` | ``abort``."""
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = None
        if not isinstance(data, dict) or (self._extract_sender(data) is None and self._extract_receiver(data) is None):
            # Junk row (unparseable, or party-less stub) — drop it.
            return "delete"
        try:
            existing = await redis.hgetall(f"message:{mid}")
        except _OPS_ERRORS:
            return "abort"
        if existing:
            # Redis already holds this id (re-stored after recovery) — it wins.
            return "delete"
        redis_data = {k: str(v) if not isinstance(v, str) else v for k, v in data.items()}
        return "delete" if await self._redis_store(mid, redis_data) else "abort"

    async def get_message(self, message_id: str) -> dict[str, Any] | None:
        """Retrieve a specific message by ID from Redis or SQLite."""
        if self.redis:
            try:
                message_data: dict[str, Any] = await self.redis.hgetall(f"message:{message_id}")  # type: ignore[assignment]
                if message_data:
                    if "payload" in message_data:
                        message_data["payload"] = json.loads(message_data["payload"])
                    return message_data
            except _OPS_ERRORS as e:
                logger.error("Redis get failed for %s: %s", message_id, e)
        return await self._sqlite_get(message_id)

    @staticmethod
    def _is_unread(message_data: dict[str, Any]) -> bool:
        """Unread predicate shared by the index and the inbox filter (#3436)."""
        return not message_data.get("read") and message_data.get("status", "pending") != "read"

    async def update_message_status(self, message_id: str, status: str) -> bool:
        """Update the delivery status of a message."""
        redis_ok = False
        if self.redis:
            try:
                message_key = f"message:{message_id}"
                if status == "read":
                    # #3436: drop the message from the receiver's unread
                    # index — the read transition is what /inbox?unread_only
                    # pages on.
                    existing: dict[str, Any] = await self.redis.hgetall(message_key)  # type: ignore[assignment]
                    receiver_id = self._extract_receiver(existing) if existing else None
                else:
                    receiver_id = None
                await self.redis.hset(message_key, "status", status)
                # hset on an expired/missing key recreates the hash without a
                # TTL — re-apply it so status writes cannot leak keys (#1529).
                await self.redis.expire(message_key, MESSAGE_TTL_SECONDS)
                if receiver_id:
                    await self.redis.zrem(f"messages:unread:{receiver_id}", message_id)
                redis_ok = True
            except _OPS_ERRORS as e:
                logger.error("Redis update status failed for %s: %s", message_id, e)
        sqlite_ok = await self._sqlite_update_status(message_id, status)
        return redis_ok or sqlite_ok

    async def mark_message_delivered(self, message_id: str) -> bool:
        """#3445: flip a persisted record to ``delivered`` after the WebSocket
        push — sets ``status`` and ``ws_delivered`` together so the stored
        record matches what /send reported."""
        redis_ok = False
        if self.redis:
            try:
                message_key = f"message:{message_id}"
                await self.redis.hset(message_key, mapping={"status": "delivered", "ws_delivered": "True"})
                await self.redis.expire(message_key, MESSAGE_TTL_SECONDS)
                redis_ok = True
            except _OPS_ERRORS as e:
                logger.error("Redis mark delivered failed for %s: %s", message_id, e)
        sqlite_ok = await self._sqlite_mark_delivered(message_id)
        return redis_ok or sqlite_ok

    async def _sqlite_mark_delivered(self, message_id: str) -> bool:
        if not self.sqlite_conn:
            return False
        try:
            cursor = await self.sqlite_conn.execute("SELECT data FROM messages WHERE message_id = ?", (message_id,))
            row = await cursor.fetchone()
            if not row:
                return False
            data = json.loads(row[0])
            data["status"] = "delivered"
            data["ws_delivered"] = True
            await self.sqlite_conn.execute(
                "UPDATE messages SET data = ?, status = ? WHERE message_id = ?",
                (json.dumps(data), "delivered", message_id),
            )
            await self.sqlite_conn.commit()
            return True
        except _OPS_ERRORS as e:
            logger.error("SQLite mark delivered failed for %s: %s", message_id, e)
            return False

    async def get_message_count(self) -> int:
        """Get total count of messages."""
        if self.redis:
            try:
                return await self.redis.zcard("messages:timestamp")
            except _OPS_ERRORS as e:
                logger.error("Redis count failed: %s", e)
        return await self._sqlite_count()

    async def get_message_count_by_sender(self, sender_id: str) -> int:
        """#3444: filtered total for ``/history?sender_id=`` — the sender
        index zcard, not the system-wide message count."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                key = f"messages:sender:{sender_id}"
                await self._upgrade_legacy_message_index(key)
                return int(await self.redis.zcard(key))
            except _OPS_ERRORS as e:
                logger.error("Redis sender count failed for %s: %s", sender_id, e)
        return await self._sqlite_count_by_field("sender", sender_id)

    async def get_message_count_by_receiver(self, receiver_id: str) -> int:
        """#3444: filtered total for ``/history?receiver_id=``."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                key = f"messages:receiver:{receiver_id}"
                await self._upgrade_legacy_message_index(key)
                return int(await self.redis.zcard(key))
            except _OPS_ERRORS as e:
                logger.error("Redis receiver count failed for %s: %s", receiver_id, e)
        return await self._sqlite_count_by_field("receiver", receiver_id)

    async def get_message_count_by_pair(self, sender_id: str, receiver_id: str) -> int:
        """#3444: filtered total for ``/history?sender_id=&receiver_id=`` —
        the intersection of the two per-agent indexes."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                sender_key = f"messages:sender:{sender_id}"
                receiver_key = f"messages:receiver:{receiver_id}"
                await self._upgrade_legacy_message_index(sender_key)
                await self._upgrade_legacy_message_index(receiver_key)
                # execute_command: the typed zintercard stub returns
                # ``int | Awaitable[int]`` even on the async client, which
                # mypy cannot await.
                return int(await self.redis.execute_command("ZINTERCARD", 2, sender_key, receiver_key))
            except _OPS_ERRORS as e:
                logger.error("Redis pair count failed for %s->%s: %s", sender_id, receiver_id, e)
        return await self._sqlite_count_by_pair(sender_id, receiver_id)

    async def get_own_message_count(self, agent_id: str) -> int:
        """#3444: true total for the enforce-mode own-history view —
        sent + received minus self-addressed duplicates."""
        sent = await self.get_message_count_by_sender(agent_id)
        received = await self.get_message_count_by_receiver(agent_id)
        self_count = await self.get_message_count_by_pair(agent_id, agent_id)
        return sent + received - self_count

    async def get_messages_by_pair(
        self, sender_id: str, receiver_id: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """#3444: messages where BOTH sender and receiver match — the
        ``/history?sender_id=&receiver_id=`` page. The intersection is
        materialized in a temp zset (ZINTERSTORE works on legacy indexes
        after upgrade and needs no write-path pair index)."""
        await self._maybe_migrate_sqlite_backlog()
        redis = self.redis
        if redis is not None:
            tmp_key = f"messages:pairq:{time.time_ns()}"
            try:
                sender_key = f"messages:sender:{sender_id}"
                receiver_key = f"messages:receiver:{receiver_id}"
                await self._upgrade_legacy_message_index(sender_key)
                await self._upgrade_legacy_message_index(receiver_key)
                # execute_command for the same ``int | Awaitable[int]``
                # stub reason as ZINTERCARD above.
                await redis.execute_command("ZINTERSTORE", tmp_key, 2, sender_key, receiver_key)
                message_ids_raw = await redis.zrevrange(tmp_key, offset, offset + limit - 1)
                messages = []
                for mid in message_ids_raw:
                    data = await self.get_message(str(mid))
                    if data:
                        messages.append(data)
                return messages
            except _OPS_ERRORS as e:
                logger.error("Redis pair query failed for %s->%s: %s", sender_id, receiver_id, e)
            finally:
                try:
                    await redis.delete(tmp_key)
                except _OPS_ERRORS:
                    pass
        return await self._sqlite_get_by_pair(sender_id, receiver_id, limit, offset)

    async def _messages_for_index(self, index_key: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """Paginate a per-agent message index zset (newest first).

        Replaces the old SMEMBERS + fetch-all + Python-sort path: the zset
        score is the message timestamp, so ZREVRANGE gives the same ordering
        with true limit/offset pagination (#1529). Index entries whose
        message hash already expired are pruned lazily.
        """
        if self.redis is None:
            return []
        await self._upgrade_legacy_message_index(index_key)
        message_ids_raw = await self.redis.zrevrange(index_key, offset, offset + limit - 1)
        messages = []
        for mid in message_ids_raw:
            message_id = str(mid)
            data = await self.get_message(message_id)
            if data:
                messages.append(data)
            else:
                await self.redis.zrem(index_key, message_id)
        return messages

    async def get_messages_by_sender(self, sender_id: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Get messages sent by a specific agent."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                return await self._messages_for_index(f"messages:sender:{sender_id}", limit, offset)
            except _OPS_ERRORS as e:
                logger.error("Redis get by sender failed for %s: %s", sender_id, e)
        return await self._sqlite_get_by_field("sender", sender_id, limit, offset)

    async def get_messages_by_receiver(self, receiver_id: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Get messages received by a specific agent."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                return await self._messages_for_index(f"messages:receiver:{receiver_id}", limit, offset)
            except _OPS_ERRORS as e:
                logger.error("Redis get by receiver failed for %s: %s", receiver_id, e)
        return await self._sqlite_get_by_field("receiver", receiver_id, limit, offset)

    async def _ensure_unread_index(self, receiver_id: str) -> None:
        """One-time backfill of the unread index from the receiver index (#3436).

        Messages stored before the unread index existed would otherwise be
        invisible to ``/inbox?unread_only``. The receiver index only retains
        the newest ``MAX_INDEXED_MESSAGES_PER_AGENT`` members, so the backfill
        covers exactly the window the old endpoint could see. A flag key makes
        it once-per-agent; a rebuild is idempotent (``ZADD`` same score).
        """
        flag_key = f"messages:unread:{receiver_id}:built"
        if await self.redis.exists(flag_key):  # type: ignore[union-attr]
            return
        receiver_key = f"messages:receiver:{receiver_id}"
        await self._upgrade_legacy_message_index(receiver_key)
        unread_key = f"messages:unread:{receiver_id}"
        for mid in await self.redis.zrevrange(receiver_key, 0, -1):  # type: ignore[union-attr]
            message_id = str(mid)
            data = await self.get_message(message_id)
            if data and self._is_unread(data):
                await self.redis.zadd(unread_key, {message_id: self._timestamp_to_float(data)})  # type: ignore[union-attr]
        await self.redis.set(flag_key, "1")  # type: ignore[union-attr]
        await self.redis.expire(flag_key, MESSAGE_TTL_SECONDS)  # type: ignore[union-attr]

    async def get_unread_messages_by_receiver(
        self, receiver_id: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Get a receiver's unread messages, newest first, with pagination.

        #3436: pages the dedicated ``messages:unread:{receiver}`` zset —
        # filtering happens in the index, not after ``limit`` newest rows,
        and the index is independent of the receiver-index rank trim so an
        unread entry can never be trimmed out from under the reader. Stale
        members (hash expired, or status flipped to read by a path that
        bypassed ``update_message_status``) are pruned lazily on read.
        """
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                await self._ensure_unread_index(receiver_id)
                unread_key = f"messages:unread:{receiver_id}"
                message_ids_raw = await self.redis.zrevrange(unread_key, offset, offset + limit - 1)
                messages = []
                for mid in message_ids_raw:
                    message_id = str(mid)
                    data = await self.get_message(message_id)
                    if data is None or not self._is_unread(data):
                        await self.redis.zrem(unread_key, message_id)
                        continue
                    messages.append(data)
                return messages
            except _OPS_ERRORS as e:
                logger.error("Redis get unread by receiver failed for %s: %s", receiver_id, e)
        return await self._sqlite_get_unread_by_field(receiver_id, limit, offset)

    async def get_all_messages(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Get all messages with pagination."""
        await self._maybe_migrate_sqlite_backlog()
        if self.redis:
            try:
                message_ids_raw = await self.redis.zrevrange("messages:timestamp", offset, offset + limit - 1)
                message_ids: list[str] = [str(m) for m in message_ids_raw]
                messages = []
                for message_id in message_ids:
                    message_data = await self.get_message(message_id)
                    if message_data:
                        messages.append(message_data)
                return messages
            except _OPS_ERRORS as e:
                logger.error("Redis get all failed: %s", e)
        return await self._sqlite_get_all(limit, offset)

    async def delete_message(self, message_id: str) -> bool:
        """Delete a specific message."""
        message_data = await self.get_message(message_id)
        if not message_data:
            return False
        sender_id = self._extract_sender(message_data)
        receiver_id = self._extract_receiver(message_data)

        if self.redis:
            try:
                if sender_id:
                    sender_key = f"messages:sender:{sender_id}"
                    await self._upgrade_legacy_message_index(sender_key)
                    await self.redis.zrem(sender_key, message_id)
                if receiver_id:
                    receiver_key = f"messages:receiver:{receiver_id}"
                    await self._upgrade_legacy_message_index(receiver_key)
                    await self.redis.zrem(receiver_key, message_id)
                    await self.redis.zrem(f"messages:unread:{receiver_id}", message_id)
                await self.redis.zrem("messages:timestamp", message_id)
                await self.redis.delete(f"message:{message_id}")
                logger.debug("Deleted message %s from Redis", message_id)
            except _OPS_ERRORS as e:
                logger.error("Redis delete failed for %s: %s", message_id, e)

        return await self._sqlite_delete(message_id)

    # ------------------------------------------------------------------
    # Topic subscriptions (Redis only for now)
    # ------------------------------------------------------------------

    async def add_subscription(self, agent_id: str, topic: str, filter: dict[str, Any] | None = None) -> bool:
        """Persist a topic subscription for an agent."""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            key = _subscription_key(agent_id, topic)
            await self.redis.hset(
                key,
                mapping={
                    "agent_id": agent_id,
                    "topic": topic,
                    "filter": json.dumps(filter or {}),
                    "subscribed_at": datetime.now(UTC).isoformat(),
                },
            )
            await self.redis.expire(key, SUBSCRIPTION_TTL_SECONDS)
            await self.redis.sadd(f"subscriptions:agent:{agent_id}", topic)
            await self.redis.expire(f"subscriptions:agent:{agent_id}", SUBSCRIPTION_TTL_SECONDS)
            await self.redis.sadd(f"subscriptions:topic:{topic}", agent_id)
            await self.redis.expire(f"subscriptions:topic:{topic}", SUBSCRIPTION_TTL_SECONDS)
            logger.debug("Stored subscription %s:%s", agent_id, topic)
            return True
        except RedisError as e:
            logger.error("Error storing subscription %s:%s: %s", agent_id, topic, e)
            raise StorageUnavailableError("subscription backend unavailable") from e
        except _OPS_ERRORS as e:
            logger.error("Error storing subscription %s:%s: %s", agent_id, topic, e)
            return False

    async def remove_subscription(self, agent_id: str, topic: str) -> bool:
        """Remove a topic subscription for an agent."""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            await self.redis.srem(f"subscriptions:agent:{agent_id}", topic)
            await self.redis.srem(f"subscriptions:topic:{topic}", agent_id)
            await self.redis.delete(_subscription_key(agent_id, topic))
            logger.debug("Removed subscription %s:%s", agent_id, topic)
            return True
        except RedisError as e:
            logger.error("Error removing subscription %s:%s: %s", agent_id, topic, e)
            raise StorageUnavailableError("subscription backend unavailable") from e
        except _OPS_ERRORS as e:
            logger.error("Error removing subscription %s:%s: %s", agent_id, topic, e)
            return False

    async def get_subscriptions(self, agent_id: str) -> list[dict[str, Any]]:
        """Get all persisted topic subscriptions for an agent."""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            # This client connects with decode_responses=True (see connect()), so
            # redis-py returns str; its stubs describe the undecoded bytes shape.
            topics = cast("set[str]", await self.redis.smembers(f"subscriptions:agent:{agent_id}"))
            # Slide the TTL forward on read so live subscriptions outlive the
            # retention window while abandoned ones expire (#1529).
            await self.redis.expire(f"subscriptions:agent:{agent_id}", SUBSCRIPTION_TTL_SECONDS)
            subscriptions = []
            for topic in topics:
                sub = cast("dict[str, Any]", await self.redis.hgetall(_subscription_key(agent_id, topic)))
                if sub:
                    if "filter" in sub:
                        sub["filter"] = json.loads(sub["filter"])
                    subscriptions.append(sub)
            return subscriptions
        except RedisError as e:
            logger.error("Error retrieving subscriptions for %s: %s", agent_id, e)
            raise StorageUnavailableError("subscription backend unavailable") from e
        except _OPS_ERRORS as e:
            logger.error("Error retrieving subscriptions for %s: %s", agent_id, e)
            raise

    async def get_topic_subscribers(self, topic: str) -> list[str]:
        """Get all agents subscribed to a topic."""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            raw = await self.redis.smembers(f"subscriptions:topic:{topic}")
            await self.redis.expire(f"subscriptions:topic:{topic}", SUBSCRIPTION_TTL_SECONDS)
            return [str(m) for m in raw]
        except RedisError as e:
            logger.error("Error retrieving subscribers for topic %s: %s", topic, e)
            raise StorageUnavailableError("subscription backend unavailable") from e
        except _OPS_ERRORS as e:
            logger.error("Error retrieving subscribers for topic %s: %s", topic, e)
            raise


class PeerStorage:
    """Redis-based peer storage for persisting peer connections across restarts"""

    def __init__(self, redis_url: str) -> None:
        """Initialize peer storage with Redis connection"""
        import redis.asyncio as redis

        self.redis_url = redis_url
        self.redis: redis.Redis | None = None

    async def start(self) -> None:
        """Connect to Redis"""
        import redis.asyncio as redis

        self.redis = await redis.from_url(self.redis_url, decode_responses=True)
        logger.info("Peer storage connected to Redis")

    async def stop(self) -> None:
        """Close Redis connection"""
        if self.redis:
            await self.redis.aclose()
            logger.info("Peer storage disconnected from Redis")

    async def add_peer(self, agent_id: str, peer_id: str, metadata: dict[str, Any] | None = None) -> bool:
        """Add a peer connection for an agent"""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            await self.redis.sadd(f"peers:{agent_id}", peer_id)
            await self.redis.expire(f"peers:{agent_id}", PEER_TTL_SECONDS)
            if metadata:
                peer_key = f"peer_connection:{agent_id}:{peer_id}"
                await self.redis.hset(peer_key, mapping=metadata)  # type: ignore[arg-type]
                await self.redis.expire(peer_key, PEER_TTL_SECONDS)
            logger.debug("Added peer %s for agent %s", peer_id, agent_id)
            return True
        except _OPS_ERRORS as e:
            logger.error("Error adding peer %s for agent %s: %s", peer_id, agent_id, e)
            return False

    async def remove_peer(self, agent_id: str, peer_id: str) -> bool:
        """Remove a peer connection for an agent"""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            await self.redis.srem(f"peers:{agent_id}", peer_id)
            await self.redis.delete(f"peer_connection:{agent_id}:{peer_id}")
            logger.debug("Removed peer %s for agent %s", peer_id, agent_id)
            return True
        except _OPS_ERRORS as e:
            logger.error("Error removing peer %s for agent %s: %s", peer_id, agent_id, e)
            return False

    async def get_agent_peers(self, agent_id: str) -> list[str]:
        """Get all peers for a specific agent"""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            peers_key = f"peers:{agent_id}"
            peer_ids_raw = await self.redis.smembers(peers_key)
            await self.redis.expire(peers_key, PEER_TTL_SECONDS)
            return [str(m) for m in peer_ids_raw]
        except _OPS_ERRORS as e:
            logger.error("Error retrieving peers for agent %s: %s", agent_id, e)
            return []

    async def get_peer_metadata(self, agent_id: str, peer_id: str) -> dict[str, Any] | None:
        """Get metadata for a specific peer connection"""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            peer_key = f"peer_connection:{agent_id}:{peer_id}"
            metadata_raw: dict[str, Any] = await self.redis.hgetall(peer_key)  # type: ignore[assignment]
            if metadata_raw:
                await self.redis.expire(peer_key, PEER_TTL_SECONDS)
            return metadata_raw if metadata_raw else None
        except _OPS_ERRORS as e:
            logger.error("Error retrieving peer metadata for %s:%s: %s", agent_id, peer_id, e)
            return None

    async def get_all_peer_connections(self) -> dict[str, list[str]]:
        """Get all peer connections in the system"""
        if self.redis is None:
            raise StorageUnavailableError("Redis not connected")
        try:
            # scan_iter keeps this off the O(keyspace) KEYS path (#1530);
            # batches are bounded by the SCAN COUNT hint.
            peer_keys = [key async for key in self.redis.scan_iter("peers:*")]
            connections = {}
            for key in peer_keys:
                key_str = key.decode("utf-8") if isinstance(key, bytes) else key
                agent_id = key_str.replace("peers:", "")
                peer_ids = await self.redis.smembers(key)
                peer_list: list[str] = [pid.decode("utf-8") if isinstance(pid, bytes) else str(pid) for pid in peer_ids]
                connections[agent_id] = peer_list
            return connections
        except _OPS_ERRORS as e:
            logger.error("Error retrieving all peer connections: %s", e)
            return {}
