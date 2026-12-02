"""
Cache layer for HTTP client responses
"""

import hashlib
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from ..aitbc_logging import get_logger
from .json_types import JSONResponse


class CacheLayer:
    """HTTP response caching layer"""

    # Hard cap on resident entries. Expired entries are otherwise only dropped
    # when their own key is read again or cleanup_expired() runs — and nothing
    # in production calls cleanup_expired() (#3845). A cache-enabled client
    # hitting many distinct URLs would grow the dict without bound.
    DEFAULT_MAX_SIZE = 1024

    def __init__(self, enable: bool = False, ttl: int = 300, enable_logging: bool = False, max_size: int | None = None):
        """
        Initialize cache layer.

        Args:
            enable: Enable caching
            ttl: Cache time-to-live in seconds
            enable_logging: Enable logging of cache operations
            max_size: Maximum resident entries; oldest entries are evicted
                first once the cap is reached (expired entries are swept
                first). ``None`` uses DEFAULT_MAX_SIZE.
        """
        self.enable = enable
        self.ttl = ttl
        self.enable_logging = enable_logging
        self.max_size = self.DEFAULT_MAX_SIZE if max_size is None else max_size
        self.cache: dict[str, tuple[JSONResponse, datetime]] = {}
        self._lock = Lock()
        self.logger = get_logger(__name__)

    def get_cache_key(self, url: str, params: dict[str, Any] | None = None) -> str:
        """Generate cache key from URL and params."""
        if params:
            param_str = str(sorted(params.items()))
            return f"{url}:{hashlib.sha256(param_str.encode()).hexdigest()}"
        return url

    def get(self, cache_key: str) -> JSONResponse | None:
        """Get cached response if available and not expired."""
        if not self.enable:
            return None
        with self._lock:
            if cache_key in self.cache:
                data, timestamp = self.cache[cache_key]
                if (datetime.now(UTC) - timestamp).total_seconds() < self.ttl:
                    if self.enable_logging:
                        self.logger.info("Cache hit for %s", cache_key)
                    return data
                else:
                    del self.cache[cache_key]
                    if self.enable_logging:
                        self.logger.info("Cache expired for %s", cache_key)
            return None

    def set(self, cache_key: str, data: JSONResponse) -> None:
        """Cache response data."""
        if self.enable:
            with self._lock:
                if len(self.cache) >= self.max_size:
                    self._evict_for_insert()
                self.cache[cache_key] = (data, datetime.now(UTC))
                if self.enable_logging:
                    self.logger.info("Cached response for %s", cache_key)

    def _evict_for_insert(self) -> None:
        """Make room for one more entry: drop expired keys, then the oldest.

        Caller must hold ``self._lock``. Timestamps are stored aware
        (datetime.now(UTC)); the subtraction is safe (#1575).
        """
        now = datetime.now(UTC)
        expired = [key for key, (_, timestamp) in self.cache.items() if (now - timestamp).total_seconds() >= self.ttl]
        for key in expired:
            del self.cache[key]
        while self.cache and len(self.cache) >= self.max_size:
            oldest_key = min(self.cache, key=lambda k: self.cache[k][1])
            del self.cache[oldest_key]

    def invalidate(self, cache_key: str) -> bool:
        """Invalidate a specific cache entry."""
        with self._lock:
            if cache_key in self.cache:
                del self.cache[cache_key]
                if self.enable_logging:
                    self.logger.info("Cache invalidated for %s", cache_key)
                return True
            return False

    def clear(self) -> int:
        """Clear all cache entries."""
        with self._lock:
            count = len(self.cache)
            self.cache.clear()
            if self.enable_logging:
                self.logger.info("Cache cleared (%s entries)", count)
            return count

    def cleanup_expired(self) -> int:
        """Remove expired cache entries."""
        with self._lock:
            # Timestamps are stored aware (datetime.now(UTC) above); a naive
            # now would raise TypeError on the subtraction (#1575).
            now = datetime.now(UTC)
            expired_keys = [key for key, (_, timestamp) in self.cache.items() if (now - timestamp).total_seconds() >= self.ttl]
            for key in expired_keys:
                del self.cache[key]
            if self.enable_logging and expired_keys:
                self.logger.info("Cleaned up %s expired cache entries", len(expired_keys))
            return len(expired_keys)

    def get_state(self) -> dict[str, Any]:
        """Get current cache state."""
        with self._lock:
            return {
                "enable": self.enable,
                "ttl": self.ttl,
                "cache_size": len(self.cache),
                "cache_keys": list(self.cache.keys()),
            }
