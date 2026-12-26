"""
Redis cache wrapper for distributed caching
"""

import os
import time
from collections import OrderedDict
from typing import Any

import dataclasses
import enum
import json

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


def _json_default(o: Any) -> Any:
    """orjson-parity fallback for non-natively-serializable values (#5325).

    orjson serialized datetime/date through its native RFC3339 path and
    everything exotic through ``default=str``. The isoformat branch reproduces
    the native shape byte-for-byte; dataclasses map field-wise exactly as
    orjson's native dataclass support did; the str fallback covers the rest
    (Decimal, UUID, ...) with the same output orjson produced.
    """
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, enum.Enum):
        # orjson serializes enum members by value natively; only plain
        # (non-int/str-mixin) enums reach this fallback at all.
        return o.value
    return str(o)


def _refuse_non_str_keys(value: Any) -> None:
    """Raise TypeError for non-str dict keys anywhere in the payload — orjson
    refused them and the excision must keep refusing (#5325): stdlib json
    would silently stringify int keys, so a cached mapping would read back
    different from what was written — corruption a cache must not hide."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"dict keys must be str, got {type(key).__name__}")
            _refuse_non_str_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_non_str_keys(item)


def _strict_dumps(value: Any) -> bytes:
    """orjson-byte-compatible strict serialization (#5325).

    Parity contract, measured against orjson 3.11.9 goldens:
    compact separators, raw-unicode utf-8 output, isoformat datetime shape,
    dataclass field mapping, non-str keys refused. One deliberate upgrade:
    nan/inf are REFUSED (``allow_nan=False``) where orjson silently wrote
    null — caching nan and reading back null is corruption, not a feature.
    """
    _refuse_non_str_keys(value)
    return json.dumps(value, default=_json_default, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# Hosts that cannot reach the configured Redis only need to hear about it
# once — callers that re-instantiate the cache on a timer would otherwise
# spam the journal every tick.
_warned_urls: set[str] = set()

# #1755: bound on the in-memory fallback so a dead Redis cannot grow it
# without limit. 10k entries is far above any legitimate working set here
# (offer sync metadata, account balance/details keys).
_DEFAULT_FALLBACK_MAX_ENTRIES = 10_000


class RedisCache:
    """Minimal Redis cache wrapper for backward compatibility.

    When Redis is unreachable the cache degrades to a bounded in-process
    fallback. The fallback honors the same TTL semantics as the Redis path
    (``ttl or default_ttl`` seconds) and evicts least-recently-used entries
    past ``fallback_max_entries``. ``is_available()`` still reports only
    Redis reachability — callers that gate *invalidation deletes* on it are
    therefore Redis-only by design; in fallback mode staleness is instead
    bounded by the entry TTL.
    """

    def __init__(
        self,
        redis_url: str | None = None,
        max_connections: int = 10,
        timeout: int = 5,
        default_ttl: int = 3600,
        fallback_max_entries: int = _DEFAULT_FALLBACK_MAX_ENTRIES,
    ) -> None:
        # Callers that pass nothing still reach the fleet-configured Redis:
        # service env files carry a credentialed REDIS_URL.
        url = redis_url or os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
        self._url = url
        self._default_ttl = default_ttl
        self._fallback_max_entries = max(1, int(fallback_max_entries))
        self._client: Any = None
        # Exception types the Redis client can raise; RedisError is added
        # below once the optional ``redis`` package imports. get/set/delete
        # only touch ``self._client`` when it is set, so this tuple always
        # covers the failures those paths can hit.
        self._client_errors: tuple[type[BaseException], ...] = (
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        )
        # key -> (value, expires_at) where expires_at is a time.monotonic()
        # deadline or None for no expiry. OrderedDict gives LRU eviction.
        self._data: OrderedDict[str, tuple[Any, float | None]] = OrderedDict()
        try:
            import redis
            from redis.exceptions import RedisError

            self._client_errors += (RedisError,)
            self._client = redis.from_url(
                url,
                max_connections=max_connections,
                socket_timeout=timeout,
                socket_connect_timeout=timeout,
            )
            self._client.ping()
        except ImportError as e:
            if url not in _warned_urls:
                _warned_urls.add(url)
                logger.warning("Redis connection failed, falling back to in-memory cache: %s", e)
            self._client = None
        except self._client_errors as e:
            if url not in _warned_urls:
                _warned_urls.add(url)
                logger.warning("Redis connection failed, falling back to in-memory cache: %s", e)
            self._client = None

    def get(self, key: str) -> Any | None:
        if self._client:
            try:
                raw = self._client.get(key)
            except self._client_errors as e:
                logger.warning("Redis GET failed for key %s: %s", key, e)
                return None
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except (TypeError, ValueError) as e:
                logger.warning("Redis GET decode failed for key %s: %s", key, e)
                return None
        entry = self._data.get(key)
        if entry is None:
            return None
        # LRU touch: a hit makes this the most-recently-used entry.
        self._data.move_to_end(key)
        value, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return None
        return value

    def _fallback_expiry(self, ttl: int | None) -> float | None:
        """Monotonic deadline for a fallback entry, mirroring setex semantics."""
        effective_ttl = ttl or self._default_ttl
        if not effective_ttl or effective_ttl <= 0:
            return None
        return time.monotonic() + effective_ttl

    def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        if self._client:
            try:
                serialized = _strict_dumps(value)
            except (TypeError, ValueError) as e:
                logger.warning("Redis cache value for key %s is not JSON serializable: %s", key, e)
                return False
            try:
                self._client.setex(key, ttl or self._default_ttl, serialized)
                return True
            except self._client_errors as e:
                logger.warning("Redis SET failed for key %s, falling back to in-memory: %s", key, e)
        if key not in self._data and len(self._data) >= self._fallback_max_entries:
            # Evict the least-recently-used entry to keep the fallback bounded.
            self._data.popitem(last=False)
        self._data[key] = (value, self._fallback_expiry(ttl))
        self._data.move_to_end(key)
        return True

    def delete(self, key: str) -> bool:
        if self._client:
            try:
                return bool(self._client.delete(key))
            except self._client_errors as e:
                logger.warning("Redis DELETE failed for key %s: %s", key, e)
        existed = key in self._data
        self._data.pop(key, None)
        return existed

    def delete_matching(self, pattern: str, batch_size: int = 100) -> int:
        """Delete all keys matching ``pattern`` using SCAN (never KEYS)."""
        if not self._client:
            return 0
        deleted = 0
        batch: list[Any] = []
        try:
            for key in self._client.scan_iter(match=pattern, count=batch_size):
                batch.append(key)
                if len(batch) >= batch_size:
                    deleted += int(self._client.delete(*batch))
                    batch.clear()
            if batch:
                deleted += int(self._client.delete(*batch))
        except self._client_errors as e:
            logger.error("Redis pattern delete failed for %s: %s", pattern, e)
        return deleted

    def is_available(self) -> bool:
        """True only when the Redis backend is reachable.

        In fallback mode get/set/delete still work against the bounded
        in-memory map, but callers that gate invalidation deletes on this
        (e.g. account-cache invalidation in blockchain-node) deliberately
        stay Redis-only; fallback staleness is bounded by entry TTL (#1755).
        """
        return self._client is not None


_global_redis_cache: RedisCache | None = None


def get_cache(
    redis_url: str | None = None,
    max_connections: int = 10,
    timeout: int = 5,
    default_ttl: int = 3600,
    fallback_max_entries: int = _DEFAULT_FALLBACK_MAX_ENTRIES,
) -> RedisCache:
    """Get or create a Redis cache instance."""
    global _global_redis_cache
    if _global_redis_cache is None:
        _global_redis_cache = RedisCache(
            redis_url=redis_url,
            max_connections=max_connections,
            timeout=timeout,
            default_ttl=default_ttl,
            fallback_max_entries=fallback_max_entries,
        )
    return _global_redis_cache
