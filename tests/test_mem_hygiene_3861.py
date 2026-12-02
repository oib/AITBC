"""Pin tests for MEM-HYGIENE-DEPS-1 (#3861).

Covers the two ``aitbc/`` library bounds added by the issue:

- ``TTLCache`` gained a ``maxsize`` bound (default 10_000) with LRU eviction —
  the cache is exported via ``get_global_ttl_cache()`` and ``@cached`` and was
  previously an unbounded dict.
- ``PerformanceProfiler`` now retains only the last ``max_samples`` timings
  per function instead of an unbounded per-call list.
"""

from __future__ import annotations

import pytest

from aitbc.caching.ttl_cache import DEFAULT_MAXSIZE, TTLCache
from aitbc.profiling import DEFAULT_MAX_SAMPLES, PerformanceProfiler


class TestTTLCacheMaxsize:
    """TTLCache LRU bound (#3861 item 2)."""

    def test_default_maxsize_is_bounded(self):
        cache = TTLCache()
        assert cache.maxsize == DEFAULT_MAXSIZE == 10_000

    def test_maxsize_none_is_unbounded(self):
        cache = TTLCache(maxsize=None)
        for i in range(50):
            cache.set(f"k{i}", i)
        assert len(cache.cache) == 50

    def test_evicts_least_recently_used(self):
        cache = TTLCache(default_ttl=60, maxsize=3)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)
        # Refresh "a" so "b" becomes the LRU entry.
        assert cache.get("a") == 1
        cache.set("d", 4)
        assert cache.get("b") is None
        assert cache.get("a") == 1
        assert cache.get("c") == 3
        assert cache.get("d") == 4
        assert len(cache.cache) == 3

    def test_overwrite_does_not_evict(self):
        cache = TTLCache(default_ttl=60, maxsize=2)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("a", 10)  # overwrite — must not evict "b"
        assert cache.get("a") == 10
        assert cache.get("b") == 2
        assert len(cache.cache) == 2

    def test_eviction_counted_in_stats(self):
        cache = TTLCache(default_ttl=60, maxsize=2)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)
        stats = cache.get_stats()
        assert stats["evictions"] == 1
        assert stats["maxsize"] == 2
        assert stats["size"] == 2

    def test_invalid_maxsize_rejected(self):
        with pytest.raises(ValueError):
            TTLCache(maxsize=0)


class TestProfilerSampleCap:
    """PerformanceProfiler per-key sample cap (#3861 item 3)."""

    def test_samples_capped_but_call_count_is_true_total(self):
        profiler = PerformanceProfiler(max_samples=5)
        for i in range(10):
            profiler.record("hot", float(i))

        assert len(profiler._stats["hot"]) == 5
        stats = profiler.get_stats("hot")
        # Last 5 samples retained: 5.0 .. 9.0
        assert stats.call_count == 10
        assert stats.total_time == pytest.approx(35.0)
        assert stats.min_time == 5.0
        assert stats.max_time == 9.0

    def test_default_cap_is_bounded(self):
        profiler = PerformanceProfiler()
        assert profiler._max_samples == DEFAULT_MAX_SAMPLES == 1_000

    def test_clear_stats_resets_call_counts(self):
        profiler = PerformanceProfiler(max_samples=2)
        profiler.record("f", 0.1)
        profiler.record("f", 0.2)
        profiler.clear_stats()
        assert profiler.get_stats("f").call_count == 0
        assert "f" not in profiler._stats

    def test_invalid_max_samples_rejected(self):
        with pytest.raises(ValueError):
            PerformanceProfiler(max_samples=0)
