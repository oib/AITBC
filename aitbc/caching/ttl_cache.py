"""
TTL (Time-To-Live) cache implementation
"""

from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

from aitbc.aitbc_logging import get_logger

from .cache_entry import CacheEntry

logger = get_logger(__name__)

# Default bound on live entries. The cache is exported via
# ``aitbc.caching.get_global_ttl_cache`` and the ``@cached`` decorator, so an
# unbounded dict is a footgun: keys are caller-controlled strings and expired
# entries are only dropped lazily. 10k entries is far above any legitimate
# working set while keeping worst-case memory finite (MEM-HYGIENE-DEPS-1).
DEFAULT_MAXSIZE = 10_000


class TTLCache:
    """
    Time-To-Live (TTL) cache implementation.
    Items expire after a specified time regardless of usage.

    Bounded by ``maxsize`` with LRU eviction: setting a new key past the
    limit evicts the least-recently-used entry. Reads and writes refresh an
    entry's recency. Pass ``maxsize=None`` for an unbounded cache.
    """

    def __init__(self, default_ttl: int = 300, maxsize: int | None = DEFAULT_MAXSIZE):
        """
        Initialize TTL cache

        Args:
            default_ttl: Default time to live in seconds
            maxsize: Maximum number of live entries before LRU eviction
                (default 10_000; None disables the bound)
        """
        if maxsize is not None and maxsize < 1:
            raise ValueError("maxsize must be >= 1 or None")
        self.default_ttl = default_ttl
        self.maxsize = maxsize
        self.cache: OrderedDict[str, CacheEntry] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    def get(self, key: str) -> Any | None:
        """
        Get value from cache

        Args:
            key: Cache key

        Returns:
            Cached value or None if not found/expired
        """
        if key not in self.cache:
            self._misses += 1
            return None
        entry = self.cache[key]
        if entry.is_expired():
            self._misses += 1
            del self.cache[key]
            return None
        entry.hit_count += 1
        self._hits += 1
        # Refresh recency for LRU eviction.
        self.cache.move_to_end(key)
        return entry.value

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        """
        Set value in cache

        Args:
            key: Cache key
            value: Value to cache
            ttl: Time to live in seconds (uses default if None)
        """
        if ttl is None:
            ttl = self.default_ttl
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
        if key not in self.cache and self.maxsize is not None:
            # Evict least-recently-used entries until the new key fits.
            while len(self.cache) >= self.maxsize:
                evicted_key, _ = self.cache.popitem(last=False)
                self._evictions += 1
                logger.debug("TTL cache evicted LRU key %s (maxsize=%s)", evicted_key, self.maxsize)
        self.cache[key] = CacheEntry(value=value, expires_at=expires_at)
        self.cache.move_to_end(key)

    def clear(self) -> None:
        """Clear all cache entries"""
        self.cache.clear()
        logger.info("TTL cache cleared")

    def cleanup_expired(self) -> int:
        """
        Remove expired entries from cache

        Returns:
            Number of entries removed
        """
        expired_keys = [key for key, entry in self.cache.items() if entry.is_expired()]
        for key in expired_keys:
            del self.cache[key]
        if expired_keys:
            logger.info("Removed %s expired cache entries", len(expired_keys))
        return len(expired_keys)

    def get_stats(self) -> dict[str, Any]:
        """
        Get cache statistics

        Returns:
            Dictionary with cache statistics
        """
        total_requests = self._hits + self._misses
        hit_rate = self._hits / total_requests if total_requests > 0 else 0
        return {
            "size": len(self.cache),
            "default_ttl": self.default_ttl,
            "maxsize": self.maxsize,
            "hits": self._hits,
            "misses": self._misses,
            "evictions": self._evictions,
            "hit_rate": hit_rate,
            "total_requests": total_requests,
        }
