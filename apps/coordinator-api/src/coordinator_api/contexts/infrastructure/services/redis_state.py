"""
Redis-backed state manager for mock router state.

Provides persistent, shared state for:
- Training jobs (Redis hash + sorted set for ordering)
- Agent agents and messages (Redis hash + streams)
- Swarm configurations (Redis hash)

 Falls back to in-memory dict when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from redis.exceptions import RedisError

from aitbc.aitbc_logging import get_logger

from coordinator_api.config import settings

logger = get_logger(__name__)

# Expected failure surface for the Redis-backed state helpers:
# filesystem/JSON, data-shape, runtime, redis client errors and the lazy
# ``import redis.asyncio`` in _init. BaseExceptions still propagate.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    RedisError,
)


class RedisStateManager:
    """Manages router state with Redis backing and in-memory fallback."""

    _instance: RedisStateManager | None = None

    def __init__(self) -> None:
        self._redis: Any = None
        self._memory: dict[str, Any] = {}
        # ``_memory`` must keep its established value shapes (hash buckets,
        # bare docs, counters, lists): tests and operators inspect it, and the
        # fallback is a drop-in for the Redis API. TTL metadata therefore lives
        # beside it, keyed by the same in-memory key. Presence in this map also
        # marks the entry as a per-key doc/cache value eligible for cap
        # eviction; hash buckets, counters, and lists are never cap victims.
        self._memory_expiry: dict[str, float | None] = {}
        self._last_memory_sweep = 0.0
        self._memory_sweep_interval_seconds = 60.0
        self._memory_max_keys = 10_000
        self._memory_list_max_length = 1_000
        self._memory_expired_keys = 0
        self._memory_evicted_keys = 0
        self._initialized = False
        self._cache_prefix = "aitbc:coordinator:cache"
        self._loop: asyncio.AbstractEventLoop | None = None

    def _drop_memory_key(self, key: str) -> None:
        """Drop a fallback value and any TTL/cap tracking metadata."""
        self._memory.pop(key, None)
        self._memory_expiry.pop(key, None)

    def _expire_memory_key_if_due(self, key: str, now: float | None = None) -> bool:
        """Lazily expire one fallback key, returning True when it was due."""
        expires_at = self._memory_expiry.get(key)
        if expires_at is None:
            return False
        if now is None:
            now = time.monotonic()
        if expires_at > now:
            return False
        self._drop_memory_key(key)
        self._memory_expired_keys += 1
        return True

    def _sweep_expired_memory(self, *, force: bool = False) -> None:
        """Amortized expiry sweep for fallback keys nobody touches again.

        Lazy expiry bounds correctness at the read path but cannot reclaim a key
        that is never read. Scanning only the small TTL-metadata map at most once
        per interval keeps the sweep O(number of TTL-tracked keys) without adding
        a background task whose lifetime would have to be managed by callers.
        """
        now = time.monotonic()
        if not force and now - self._last_memory_sweep < self._memory_sweep_interval_seconds:
            return
        self._last_memory_sweep = now
        expired = [key for key, expires_at in self._memory_expiry.items() if expires_at is not None and expires_at <= now]
        for key in expired:
            self._drop_memory_key(key)
        self._memory_expired_keys += len(expired)

    def _track_memory_key(self, key: str, ttl: int | None) -> None:
        """Record fallback expiry metadata for a per-key document/cache value."""
        expires_at = time.monotonic() + ttl if ttl is not None else None
        # Rewriting a key makes it the newest cap victim candidate. Plain dicts
        # are insertion-ordered but have no move_to_end(), so reinsert.
        self._memory_expiry.pop(key, None)
        self._memory_expiry[key] = expires_at
        self._sweep_expired_memory()
        self._enforce_memory_key_cap()

    def _enforce_memory_key_cap(self) -> None:
        """Bound fallback key count by evicting cache/doc entries oldest-first.

        Disposable cache entries are preferred over documents. Structural hash
        buckets, counters, and bounded lists are never evicted here because they
        represent non-TTL state whose fallback semantics predate this safety
        bound; if only those remain, the map may legitimately stay above the
        cap and the sizes are visible through ``memory_fallback_stats()``.
        """
        cache_prefix = f"{self._cache_prefix}:"
        while len(self._memory) > self._memory_max_keys:
            victim = next(
                (key for key in self._memory_expiry if key in self._memory and key.startswith(cache_prefix)),
                None,
            )
            if victim is None:
                victim = next((key for key in self._memory_expiry if key in self._memory), None)
            if victim is None:
                break
            self._drop_memory_key(victim)
            self._memory_evicted_keys += 1

    def memory_fallback_stats(self) -> dict[str, int]:
        """Small observability hook for the process-local fallback footprint."""
        now = time.monotonic()
        return {
            "keys": len(self._memory),
            "ttl_tracked_keys": len(self._memory_expiry),
            "expired_pending_keys": sum(
                1 for expires_at in self._memory_expiry.values() if expires_at is not None and expires_at <= now
            ),
            "list_items": sum(len(value) for value in self._memory.values() if isinstance(value, list)),
            "expired_keys": self._memory_expired_keys,
            "evicted_keys": self._memory_evicted_keys,
        }

    def _is_stale_loop(self) -> bool:
        """Check if the Redis client is bound to a closed/different event loop."""
        if self._redis is None or self._loop is None:
            return False
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            return True
        return current_loop is not self._loop

    async def _reconnect(self) -> None:
        """Close stale Redis client and re-initialize on the current event loop."""
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except _OPS_ERRORS:
                logger.debug("Redis aclose during reconnect failed", exc_info=True)
            self._redis = None
        self._initialized = False
        await self._init()

    async def _invalidate_cache(self, namespace: str) -> None:
        """Invalidate cached entries for a namespace on state mutation."""
        cache_pattern = f"{self._cache_prefix}:{namespace}:*"
        if self._redis:
            try:
                cursor = 0
                while True:
                    cursor, keys = await self._redis.scan(cursor, match=cache_pattern, count=100)
                    if keys:
                        await self._redis.delete(*keys)
                    if cursor == 0:
                        break
            except _OPS_ERRORS:
                logger.debug("Cache invalidation scan failed for %s", namespace, exc_info=True)
        else:
            keys_to_remove = [k for k in self._memory if k.startswith(f"{self._cache_prefix}:{namespace}:")]
            for k in keys_to_remove:
                self._drop_memory_key(k)

    @classmethod
    async def get_instance(cls) -> RedisStateManager:
        """Get or create the singleton instance (async-safe).

        Detects stale event loop bindings from hot-reload and reconnects.
        """
        if cls._instance is None:
            cls._instance = cls()
            await cls._instance._init()
        elif cls._instance._is_stale_loop():
            await cls._instance._reconnect()
        return cls._instance

    @classmethod
    def get_instance_sync(cls) -> RedisStateManager:
        """Get or create the singleton instance (sync, for module-level use)."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def _init(self) -> None:
        """Initialize Redis connection if enabled."""
        if self._initialized:
            return

        if settings.redis.enabled:
            try:
                import redis.asyncio as aioredis

                self._redis = await aioredis.from_url(
                    settings.redis.url,
                    max_connections=settings.redis.max_connections,
                    socket_timeout=settings.redis.socket_timeout,
                    socket_connect_timeout=settings.redis.socket_connect_timeout,
                    retry_on_timeout=settings.redis.retry_on_timeout,
                    health_check_interval=settings.redis.health_check_interval,
                    decode_responses=True,
                )
                await self._redis.ping()
                self._loop = asyncio.get_running_loop()
            except _OPS_ERRORS:
                logger.debug("Redis init failed; falling back to in-memory state", exc_info=True)
                self._redis = None
                self._loop = None

        self._initialized = True

    def _key(self, namespace: str, key: str) -> str:
        """Build a Redis key with namespace prefix."""
        return f"aitbc:coordinator:{namespace}:{key}"

    def _ns_key(self, namespace: str) -> str:
        """Build a Redis key for a namespace hash."""
        return f"aitbc:coordinator:{namespace}"

    def _cache_key(self, namespace: str, key: str) -> str:
        """Build a Redis key for a cached value under the cache prefix."""
        return f"{self._cache_prefix}:{namespace}:{key}"

    # ------------------------------------------------------------------
    # Hash operations (for training jobs, swarm configs, agents)
    # ------------------------------------------------------------------

    async def hset(self, namespace: str, key: str, value: dict[str, Any]) -> None:
        """Set a hash field and invalidate related cache."""
        if self._redis:
            await self._redis.hset(self._ns_key(namespace), key, json.dumps(value))
        else:
            if namespace not in self._memory:
                self._memory[namespace] = {}
            self._memory[namespace][key] = value
            self._sweep_expired_memory()
        await self._invalidate_cache(namespace)

    async def hget(self, namespace: str, key: str) -> dict[str, Any] | None:
        """Get a hash field."""
        if self._redis:
            raw: str | None = await self._redis.hget(self._ns_key(namespace), key)
            return json.loads(raw) if raw else None
        else:
            return self._memory.get(namespace, {}).get(key)  # type: ignore[no-any-return]

    async def hgetall(self, namespace: str) -> dict[str, dict[str, Any]]:
        """Get all hash fields."""
        if self._redis:
            raw: dict[str, str] = await self._redis.hgetall(self._ns_key(namespace))
            return {k: json.loads(v) for k, v in raw.items()}
        else:
            return self._memory.get(namespace, {}).copy()  # type: ignore[no-any-return]

    async def hdel(self, namespace: str, key: str) -> None:
        """Delete a hash field and invalidate related cache."""
        if self._redis:
            await self._redis.hdel(self._ns_key(namespace), key)
        else:
            if namespace in self._memory:
                self._memory[namespace].pop(key, None)
        await self._invalidate_cache(namespace)

    # ------------------------------------------------------------------
    # Per-key JSON documents with optional TTL (#1533)
    #
    # Hash fields cannot carry individual TTLs, so records that must expire
    # (e.g. exchange payments) are stored one key per document under
    # ``aitbc:coordinator:{namespace}:{key}`` instead of fields of the
    # ``aitbc:coordinator:{namespace}`` hash. ``docs()`` enumerates them via
    # SCAN in bounded batches — never KEYS/HGETALL.
    # ------------------------------------------------------------------

    async def set_doc(self, namespace: str, key: str, value: dict[str, Any], ttl: int | None = None) -> None:
        """Store a JSON document under a per-key string, optionally with TTL."""
        if self._redis:
            rkey = self._key(namespace, key)
            payload = json.dumps(value)
            if ttl is not None:
                await self._redis.set(rkey, payload, ex=ttl)
            else:
                await self._redis.set(rkey, payload)
        else:
            mem_key = f"{namespace}:{key}"
            self._memory[mem_key] = value
            self._track_memory_key(mem_key, ttl)
        await self._invalidate_cache(namespace)

    async def get_doc(self, namespace: str, key: str) -> dict[str, Any] | None:
        """Get a per-key JSON document."""
        if self._redis:
            raw = await self._redis.get(self._key(namespace, key))
            return json.loads(raw) if raw else None
        mem_key = f"{namespace}:{key}"
        self._expire_memory_key_if_due(mem_key)
        doc = self._memory.get(mem_key)
        return doc if isinstance(doc, dict) else None

    async def delete_doc(self, namespace: str, key: str) -> None:
        """Delete a per-key JSON document."""
        if self._redis:
            await self._redis.delete(self._key(namespace, key))
        else:
            self._drop_memory_key(f"{namespace}:{key}")
        await self._invalidate_cache(namespace)

    async def docs(self, namespace: str) -> dict[str, dict[str, Any]]:
        """Enumerate all documents in a namespace, keyed by doc key.

        SCAN-based with count=100 batches so a large namespace cannot stall
        Redis the way KEYS/HGETALL-of-everything would (#1533). Total work is
        bounded by the per-document TTLs callers set.
        """
        if self._redis:
            prefix = f"aitbc:coordinator:{namespace}:"
            out: dict[str, dict[str, Any]] = {}
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor, match=f"{prefix}*", count=100)
                for k in keys:
                    raw = await self._redis.get(k)
                    if raw is None:
                        continue
                    doc_key = k[len(prefix) :] if isinstance(k, str) else k.decode()[len(prefix) :]
                    out[doc_key] = json.loads(raw)
                if cursor == 0:
                    break
            return out
        self._sweep_expired_memory(force=True)
        mem_prefix = f"{namespace}:"
        return {k[len(mem_prefix) :]: v for k, v in self._memory.items() if k.startswith(mem_prefix) and isinstance(v, dict)}

    # ------------------------------------------------------------------
    # Counter operations (for job/message counters)
    # ------------------------------------------------------------------

    async def incr(self, namespace: str, key: str = "counter") -> int:
        """Increment a counter."""
        if self._redis:
            result: int = await self._redis.incr(self._key(namespace, key))
            return result
        else:
            mem_key = f"{namespace}:{key}"
            current = self._memory.get(mem_key, 0)
            current += 1
            self._memory[mem_key] = current
            self._sweep_expired_memory()
            return int(current)

    # ------------------------------------------------------------------
    # List operations (for message queues)
    # ------------------------------------------------------------------

    async def lpush(self, namespace: str, key: str, value: dict[str, Any]) -> None:
        """Push to a list and invalidate related cache."""
        if self._redis:
            await self._redis.lpush(self._key(namespace, key), json.dumps(value))
        else:
            mem_key = f"{namespace}:{key}"
            if mem_key not in self._memory:
                self._memory[mem_key] = []
            items = self._memory[mem_key]
            # list.insert
            items.insert(0, value)  # ratchet: unawaited-async
            # No in-tree coordinator consumer reads these legacy fallback
            # message lists today; retain the newest-first tail rather than
            # letting a disabled-Redis process accumulate entries forever.
            del items[max(0, self._memory_list_max_length) :]
            self._sweep_expired_memory()
        await self._invalidate_cache(namespace)

    async def lrange(self, namespace: str, key: str, start: int = 0, end: int = -1) -> list[dict[str, Any]]:
        """Get a range from a list."""
        if self._redis:
            raw: list[str] = await self._redis.lrange(self._key(namespace, key), start, end)
            return [json.loads(v) for v in raw]
        else:
            mem_key = f"{namespace}:{key}"
            items: list[dict[str, Any]] = self._memory.get(mem_key, [])
            return items[start:end] if end != -1 else items[start:]

    # ------------------------------------------------------------------
    # Cache operations with TTL
    # ------------------------------------------------------------------

    async def cache_set(self, namespace: str, key: str, value: Any, ttl: int = 300) -> None:
        """Set a cached value with TTL."""
        if self._redis:
            await self._redis.setex(self._cache_key(namespace, key), ttl, json.dumps(value))
        else:
            mem_key = self._cache_key(namespace, key)
            self._memory[mem_key] = value
            self._track_memory_key(mem_key, ttl)

    async def cache_get(self, namespace: str, key: str) -> Any | None:
        """Get a cached value."""
        if self._redis:
            raw = await self._redis.get(self._cache_key(namespace, key))
            return json.loads(raw) if raw else None
        else:
            mem_key = self._cache_key(namespace, key)
            self._expire_memory_key_if_due(mem_key)
            return self._memory.get(mem_key)

    async def cache_delete(self, namespace: str, key: str) -> None:
        """Delete a cached value."""
        if self._redis:
            await self._redis.delete(self._cache_key(namespace, key))
        else:
            self._drop_memory_key(self._cache_key(namespace, key))

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def clear_namespace(self, namespace: str) -> None:
        """Clear all keys in a namespace."""
        if self._redis:
            pattern = f"aitbc:coordinator:{namespace}*"
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor, match=pattern, count=100)
                if keys:
                    await self._redis.delete(*keys)
                if cursor == 0:
                    break
        else:
            keys_to_remove = [k for k in self._memory if k.startswith(f"{namespace}:") or k == namespace]
            for k in keys_to_remove:
                self._drop_memory_key(k)


# Convenience: module-level getter for sync access (returns uninitialized manager)
# Callers should await manager._init() before use, or use get_instance().
state_manager = RedisStateManager.get_instance_sync()
