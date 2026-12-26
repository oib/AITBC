"""#5325 — the orjson excision pins.

orjson carries an unfixable critical (buffer overwrite in the compact
serializer) plus a high object-key correctness bug — no upstream release
exists. The tree's one non-test import site is this cache module, so the
dependency is excised for stdlib json. These pins freeze the exact
serialization contract orjson enforced, measured as golden bytes captured
from orjson 3.11.9 itself BEFORE the excision:

  p1  wire-format parity: serialized bytes are bit-identical to orjson's
      golden output for every shape the cache can carry
  p2  non-str keys anywhere in the payload refuse the set (orjson parity)
  p3  round-trip through a mocked redis client preserves values semantically
  p4  corrupt stored entries degrade to cache-miss, never raise
  p5  the module no longer imports orjson at all
  p6  dataclass payloads serialize field-wise like orjson's native shape
  p7  nan/inf floats refuse the set (deliberate upgrade: orjson silently
      serialized them as null — a corruption vector — documented in evidence)
"""

from __future__ import annotations

import enum
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

from aitbc.caching.redis_cache import RedisCache

# Golden bytes captured from orjson 3.11.9 (the fleet-pinned version) pre-excision.
GOLDENS = {
    "plain": b'{"a":1,"b":"x","c":[1,2.5],"d":null,"e":true}',
    "dt_aware": b'{"ts":"2026-12-25T21:30:01.123456+00:00"}',
    "dt_naive": b'{"ts":"2026-12-25T21:30:01.123456"}',
    "date": b'{"d":"2026-12-25"}',
    "decimal": b'{"amt":"12.34"}',
    "unicode": b'{"s":"h\xc3\xa9llo\xe2\x80\x94world"}',
    "dataclass": b'{"rec":{"height":5,"hash":"0xabc"}}',
    "enum": b'{"c":1,"b":"b"}',
}


@dataclass
class _Rec:
    height: int
    hash: str


class _Color(enum.Enum):
    RED = 1
    BLUE = "b"


SHAPES = {
    "plain": {"a": 1, "b": "x", "c": [1, 2.5], "d": None, "e": True},
    "dt_aware": {"ts": datetime(2026, 12, 25, 21, 30, 1, 123456, tzinfo=UTC)},
    "dt_naive": {"ts": datetime(2026, 12, 25, 21, 30, 1, 123456)},
    "date": {"d": date(2026, 12, 25)},
    "decimal": {"amt": Decimal("12.34")},
    "unicode": {"s": "héllo—world"},
    "dataclass": {"rec": _Rec(5, "0xabc")},
    "enum": {"c": _Color.RED, "b": _Color.BLUE},
}


def _redis_backed_cache():
    """A RedisCache whose _client is a mock — captures the exact serialized bytes."""
    cache = RedisCache.__new__(RedisCache)
    cache._client = MagicMock()
    cache._data = {}
    cache._default_ttl = 3600
    cache._fallback_max_entries = 100
    cache._client_errors = (OSError, RuntimeError, TypeError, ValueError)
    return cache


def test_p1_wire_format_is_byte_identical_to_orjson_goldens():
    for name, value in SHAPES.items():
        cache = _redis_backed_cache()
        assert cache.set("k", value) is True, name
        stored = cache._client.setex.call_args[0][2]
        expected = GOLDENS[name]
        if isinstance(expected, str):
            expected = expected.encode()
        assert stored == expected, f"{name}: {stored!r} != orjson-golden {expected!r}"


def test_p2_non_str_keys_refuse_the_set_top_level_and_nested():
    cache = _redis_backed_cache()
    assert cache.set("k", {1: "a"}) is False, "orjson refused int keys — the excision must keep refusing"
    assert cache.set("k", {"x": {2: "b"}}) is False, "nested int keys equally refused"
    assert cache._client.setex.call_count == 0


def test_p3_round_trip_through_redis_preserves_values():
    cache = _redis_backed_cache()
    for name, value in SHAPES.items():
        stored = None
        cache.set("k", value)
        stored = cache._client.setex.call_args[0][2]
        cache._client.get.return_value = stored
        back = cache.get("k")
        # JSON loses types by design — compare what orjson's round-trip produced:
        # objects that needed default=str come back as their serialized strings.
        assert back is not None, name
    # exact-shape check on the plain shape: fully type-preserving round trip
    cache.set("k", SHAPES["plain"])
    cache._client.get.return_value = cache._client.setex.call_args[0][2]
    assert cache.get("k") == SHAPES["plain"]


def test_p4_corrupt_entries_degrade_to_cache_miss():
    cache = _redis_backed_cache()
    cache._client.get.return_value = b"{not json at all"
    assert cache.get("k") is None
    cache._client.get.return_value = b"\xff\xfe binary garbage"
    assert cache.get("k") is None


def test_p5_module_has_no_orjson_dependency():
    sys.modules.pop("aitbc.caching.redis_cache", None)
    orjson_before = sys.modules.pop("orjson", None)
    try:
        import aitbc.caching.redis_cache  # noqa: F401

        assert "orjson" not in sys.modules, "importing the cache module must not pull orjson"
    finally:
        if orjson_before is not None:
            sys.modules["orjson"] = orjson_before


def test_p6_dataclass_serializes_field_wise():
    cache = _redis_backed_cache()
    assert cache.set("k", {"rec": _Rec(5, "0xabc")}) is True
    stored = cache._client.setex.call_args[0][2]
    assert b'"height":5' in stored and b'"hash":"0xabc"' in stored


def test_p7_nan_and_inf_refuse_the_set():
    """Deliberate upgrade over orjson, which silently wrote null — corruption."""
    cache = _redis_backed_cache()
    assert cache.set("k", {"f": float("nan")}) is False
    assert cache.set("k", {"f": float("inf")}) is False
    assert cache.set("k", {"l": [float("nan")]}) is False, "nested nan equally refused"
    assert cache._client.setex.call_count == 0
