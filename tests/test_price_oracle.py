"""Tests for aitbc.oracles.price_oracle"""

import json
import os
from decimal import Decimal
from unittest.mock import patch

from aitbc.oracles.price_oracle import (
    AIT_REFERENCE_PRICE_EUR,
    ChainlinkOracle,
    CoinGeckoOracle,
    PriceOracle,
    PriceResult,
    get_price_oracle,
)


class TestPriceResult:
    def test_creation(self):
        pr = PriceResult(base="ETH", quote="USD", price=Decimal("3000"), source="test")
        assert pr.base == "ETH"
        assert pr.price == Decimal("3000")

    def test_age_seconds(self):
        pr = PriceResult(base="ETH", quote="USD", price=Decimal("3000"), source="test")
        assert pr.age_seconds() >= 0


class TestChainlinkOracle:
    def test_get_price_unknown_pair(self):
        oracle = ChainlinkOracle()
        result = oracle.get_price("UNKNOWN", "USD")
        assert result is None

    def test_get_price_no_client(self):
        oracle = ChainlinkOracle()
        with patch("aitbc.ethereum_rpc.get_ethereum_client", side_effect=Exception("no client")):
            result = oracle.get_price("ETH", "USD")
        assert result is None


class TestCoinGeckoOracle:
    def test_get_price_unknown_coin(self):
        oracle = CoinGeckoOracle()
        result = oracle.get_price("UNKNOWN", "USD")
        assert result is None

    def test_cache_hit(self):
        oracle = CoinGeckoOracle()
        pr = PriceResult(base="ETH", quote="USD", price=Decimal("3000"), source="test")
        oracle._cache["ETH/USD"] = pr
        result = oracle.get_price("ETH", "USD")
        assert result is pr


class TestPriceOracle:
    def test_get_price_fixed_ait(self):
        oracle = PriceOracle()
        with patch.dict(os.environ, {"AIT_USD_FIXED_PRICE": "1.5"}):
            result = oracle.get_price("AIT", "USD")
        assert result is not None
        assert result.price == Decimal("1.5")
        assert result.source == "fixed"

    def test_get_price_invalid_fixed_ait(self):
        oracle = PriceOracle()
        with patch.dict(os.environ, {"AIT_USD_FIXED_PRICE": "invalid"}):
            result = oracle.get_price("AIT", "USD")
        assert result is None

    def test_get_price_ait_reference_default_eur(self):
        oracle = PriceOracle()
        with patch.dict(os.environ) as env:
            env.pop("AIT_EUR_FIXED_PRICE", None)
            env.pop("AIT_USD_FIXED_PRICE", None)
            result = oracle.get_price("AIT", "EUR")
        assert result is not None
        assert result.price == AIT_REFERENCE_PRICE_EUR
        assert result.source == "reference"

    def test_get_price_ait_reference_derives_usd(self):
        oracle = PriceOracle()
        eth_usd = PriceResult(base="ETH", quote="USD", price=Decimal("2600"), source="test")
        eth_eur = PriceResult(base="ETH", quote="EUR", price=Decimal("2400"), source="test")
        with patch.dict(os.environ) as env:
            env.pop("AIT_EUR_FIXED_PRICE", None)
            env.pop("AIT_USD_FIXED_PRICE", None)
            with patch.object(oracle._coingecko, "get_price", side_effect=[eth_usd, eth_eur]):
                result = oracle.get_price("AIT", "USD")
        assert result is not None
        assert result.price == Decimal("0.25") * Decimal("2600") / Decimal("2400")
        assert result.source == "derived"

    def test_get_price_ait_reference_derives_eth(self):
        oracle = PriceOracle()
        eth_usd = PriceResult(base="ETH", quote="USD", price=Decimal("2600"), source="test")
        eth_eur = PriceResult(base="ETH", quote="EUR", price=Decimal("2400"), source="test")
        with patch.dict(os.environ) as env:
            env.pop("AIT_EUR_FIXED_PRICE", None)
            env.pop("AIT_USD_FIXED_PRICE", None)
            with patch.object(oracle._coingecko, "get_price", side_effect=[eth_usd, eth_eur]):
                result = oracle.get_price("AIT", "ETH")
        assert result is not None
        assert result.price == Decimal("0.25") / Decimal("2400")
        assert result.source == "derived"

    def test_get_price_ait_reference_eth_oracle_down(self):
        oracle = PriceOracle()
        with patch.dict(os.environ) as env:
            env.pop("AIT_EUR_FIXED_PRICE", None)
            env.pop("AIT_USD_FIXED_PRICE", None)
            with patch.object(oracle._coingecko, "get_price", return_value=None):
                with patch.object(oracle._chainlink, "get_price", return_value=None):
                    result = oracle.get_price("AIT", "USD")
        assert result is None

    def test_get_price_chainlink_fallback(self):
        oracle = PriceOracle()
        with patch.object(oracle._chainlink, "get_price", return_value=None):
            with patch.object(oracle._coingecko, "get_price", return_value=None):
                result = oracle.get_price("ETH", "USD")
        assert result is None

    def test_get_price_or_raise_success(self):
        oracle = PriceOracle()
        pr = PriceResult(base="ETH", quote="USD", price=Decimal("3000"), source="test")
        with patch.object(oracle, "get_price", return_value=pr):
            result = oracle.get_price_or_raise("ETH", "USD")
        assert result == pr

    def test_get_ait_price(self):
        oracle = PriceOracle()
        pr = PriceResult(base="AIT", quote="USD", price=Decimal("1"), source="test")
        with patch.object(oracle._coingecko, "get_price", return_value=pr):
            result = oracle.get_ait_price()
        assert result == Decimal("1")

    def test_get_ait_price_none(self):
        oracle = PriceOracle()
        with patch.object(oracle._coingecko, "get_price", return_value=None):
            result = oracle.get_ait_price()
        assert result is None

    def test_health_check(self):
        oracle = PriceOracle()
        with patch.object(oracle._coingecko, "get_price", return_value=None):
            with patch.object(oracle._chainlink, "get_price", return_value=None):
                result = oracle.health_check()
        assert result["coingecko"]["status"] == "unavailable"
        assert "unavailable" in result["chainlink"]["status"]


class TestSingleton:
    def test_get_price_oracle(self):
        o1 = get_price_oracle()
        o2 = get_price_oracle()
        assert o1 is o2


def test_disk_cache_tolerates_non_utf8_file(tmp_path, monkeypatch):
    """A corrupt (e.g. compressed/encrypted) cache file must not kill the price path."""
    from aitbc.oracles.price_oracle import CoinGeckoOracle

    cache_file = tmp_path / "price_cache.json"
    cache_file.write_bytes(b"\x28\xb5\x2f\xfd\x60\x40")  # zstd magic, not JSON

    oracle = CoinGeckoOracle()
    monkeypatch.setattr(CoinGeckoOracle, "_disk_cache_path", str(cache_file))
    assert oracle._read_disk_cache() == {}


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *a: object) -> None:
        return None


def _gecko(monkeypatch, tmp_path, updated_at, price=3000.0):
    import urllib.request

    entry = {"usd": price}
    if updated_at is not None:
        entry["last_updated_at"] = updated_at
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp({"ethereum": entry}))
    monkeypatch.setattr(CoinGeckoOracle, "_disk_cache_path", str(tmp_path / "price_cache.json"))
    monkeypatch.setattr(CoinGeckoOracle, "_cache", {})
    return CoinGeckoOracle()


def _age_disk_entry(cache_path, key, age_seconds):
    """Age a seeded disk entry past the #3943 reuse window so the test
    exercises the network path it means to pin (fresh entries are now
    served cross-process without a fetch)."""
    import json as _json
    import time as _time

    data = _json.loads(cache_path.read_text())
    data[key]["cached_at"] = _time.time() - age_seconds
    cache_path.write_text(_json.dumps(data))


def test_coingecko_rejects_stale_last_updated_at_1769(tmp_path, monkeypatch):
    """A SUCCESSFUL response with an old last_updated_at must not be served (#1769)."""
    import time

    oracle = _gecko(monkeypatch, tmp_path, time.time() - 6 * 3600)
    assert oracle.get_price("ETH", "USD") is None
    assert CoinGeckoOracle._cache == {}
    assert not (tmp_path / "price_cache.json").exists()  # stale answer never persisted


def test_coingecko_accepts_fresh_timestamp_1769(tmp_path, monkeypatch):
    import time

    fresh = _gecko(monkeypatch, tmp_path, time.time() - 30).get_price("ETH", "USD")
    assert fresh is not None and fresh.price == Decimal("3000.0")


def test_coingecko_missing_last_updated_at_unavailable_3099(tmp_path, monkeypatch):
    """#3099: a missing last_updated_at must NOT be stamped 'now' — the answer
    is unavailable, nothing is cached or persisted, and the #1769 bound holds."""
    oracle = _gecko(monkeypatch, tmp_path, None)
    assert oracle.get_price("ETH", "USD") is None
    assert CoinGeckoOracle._cache == {}
    assert not (tmp_path / "price_cache.json").exists()


def test_coingecko_nonpositive_price_unavailable_3099(tmp_path, monkeypatch):
    """#3099: zero/negative CoinGecko prices are refused like a failed fetch."""
    import time

    for bad in (0, -1, -0.5):
        CoinGeckoOracle._cache.clear()
        oracle = _gecko(monkeypatch, tmp_path, time.time() - 30, price=bad)
        assert oracle.get_price("ETH", "USD") is None, f"price={bad} must be refused"
    assert CoinGeckoOracle._cache == {}
    assert not (tmp_path / "price_cache.json").exists()


def test_coingecko_unparseable_or_nonnumeric_price_unavailable_3099(tmp_path, monkeypatch):
    """#3099: a price that cannot be parsed to a finite positive Decimal is refused."""
    import time

    for bad in ("not-a-number", float("nan"), float("inf"), True):
        CoinGeckoOracle._cache.clear()
        oracle = _gecko(monkeypatch, tmp_path, time.time() - 30, price=bad)
        assert oracle.get_price("ETH", "USD") is None, f"price={bad!r} must be refused"


def test_coingecko_timestamp_edge_cases_unavailable_3099(tmp_path, monkeypatch):
    """#3099: timestamp=0, unparseable, and far-future timestamps are not fresh."""
    import time

    for bad_ts in (0, -1, "garbage", None, time.time() + 3600, float("nan"), float("inf")):
        CoinGeckoOracle._cache.clear()
        oracle = _gecko(monkeypatch, tmp_path, bad_ts)
        assert oracle.get_price("ETH", "USD") is None, f"last_updated_at={bad_ts!r} must be refused"


def test_coingecko_missing_timestamp_falls_back_to_fresh_disk_cache_3099(tmp_path, monkeypatch):
    """Unavailable semantics: an unusable entry falls back to the bounded
    disk cache rather than hard-failing the source."""
    import time

    oracle = _gecko(monkeypatch, tmp_path, None)
    oracle._store_to_disk(
        "ETH/USD", PriceResult(base="ETH", quote="USD", price=Decimal("2900"), source="coingecko", timestamp=time.time() - 120)
    )
    _age_disk_entry(tmp_path / "price_cache.json", "ETH/USD", 300)
    served = oracle.get_price("ETH", "USD")
    assert served is not None and served.source == "cached" and served.price == Decimal("2900")


def test_coingecko_disk_cache_refuses_nonpositive_price_3099(tmp_path, monkeypatch):
    """#3099: the cached fallback applies the same positivity bound."""
    import time

    oracle = _gecko(monkeypatch, tmp_path, time.time() - 6 * 3600)
    oracle._store_to_disk(
        "ETH/USD", PriceResult(base="ETH", quote="USD", price=Decimal("0"), source="coingecko", timestamp=time.time() - 120)
    )
    assert oracle.get_price("ETH", "USD") is None


def test_coingecko_max_age_env_override_and_bad_value_1769(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("COINGECKO_MAX_AGE_SECONDS", "86400")
    assert _gecko(monkeypatch, tmp_path, time.time() - 6 * 3600).get_price("ETH", "USD") is not None
    CoinGeckoOracle._cache.clear()
    monkeypatch.setenv("COINGECKO_MAX_AGE_SECONDS", "garbage")
    assert CoinGeckoOracle._max_age_seconds() == 3600


def test_coingecko_stale_answer_falls_back_to_fresh_disk_cache_1769(tmp_path, monkeypatch):
    import time

    oracle = _gecko(monkeypatch, tmp_path, time.time() - 6 * 3600)
    oracle._store_to_disk(
        "ETH/USD", PriceResult(base="ETH", quote="USD", price=Decimal("2900"), source="coingecko", timestamp=time.time() - 120)
    )
    _age_disk_entry(tmp_path / "price_cache.json", "ETH/USD", 300)
    served = oracle.get_price("ETH", "USD")
    assert served is not None and served.source == "cached" and served.price == Decimal("2900")


class _FakeChainlinkClient:
    """Minimal stand-in for EthereumRPCClient.call_contract."""

    def __init__(self, answer, updated_at, decimals=8):
        self._answer = answer
        self._updated_at = updated_at
        self._decimals = decimals

    def call_contract(self, contract_address, abi, function_name, args=None, block_identifier=None):
        if function_name == "decimals":
            return self._decimals
        if function_name == "latestRoundData":
            return (1, self._answer, 0, self._updated_at, 1)
        raise AssertionError(f"unexpected contract call: {function_name}")


def _chainlink(monkeypatch, answer, updated_at):
    import time

    client = _FakeChainlinkClient(answer, int(updated_at if updated_at is not None else time.time()))
    monkeypatch.setattr("aitbc.ethereum_rpc.get_ethereum_client", lambda: client)
    return ChainlinkOracle()


def test_chainlink_rejects_zero_and_negative_answer_3099(monkeypatch):
    """#3099: a Chainlink answer <= 0 is never a valid price — the feed is
    unavailable and the composite oracle falls through to the next source."""
    import time

    now = time.time()
    for bad in (0, -1, -(10**18)):
        oracle = _chainlink(monkeypatch, bad, now)
        assert oracle.get_price("ETH", "USD") is None, f"answer={bad} must be refused"


def test_chainlink_accepts_positive_answer_3099(monkeypatch):
    """Valid Chainlink answers are unaffected."""
    import time

    now = int(time.time())
    oracle = _chainlink(monkeypatch, 3000 * 10**8, now)
    result = oracle.get_price("ETH", "USD")
    assert result is not None
    assert result.price == Decimal("3000")
    assert result.source == "chainlink"
    assert result.timestamp == now


def test_chainlink_timestamp_edge_cases_unavailable_3099(monkeypatch):
    """#3099: updatedAt=0 (never updated) and far-future timestamps are not fresh."""
    import time

    now = time.time()
    for bad_ts in (0, -1, now + 3600):
        oracle = _chainlink(monkeypatch, 3000 * 10**8, bad_ts)
        assert oracle.get_price("ETH", "USD") is None, f"updated_at={bad_ts} must be refused"


def test_chainlink_small_future_skew_tolerated_3099(monkeypatch):
    """A timestamp a few seconds in the future (clock skew) is still fresh."""
    import time

    oracle = _chainlink(monkeypatch, 3000 * 10**8, time.time() + 30)
    assert oracle.get_price("ETH", "USD") is not None


def test_price_oracle_falls_through_on_unusable_chainlink_3099(monkeypatch):
    """Composite semantics: an unusable Chainlink answer returns None so the
    oracle falls through to CoinGecko rather than serving a bad price."""
    import time

    oracle = PriceOracle()
    cg = PriceResult(base="ETH", quote="USD", price=Decimal("3000"), source="coingecko", timestamp=time.time())
    cl = _chainlink(monkeypatch, 0, time.time())
    with patch.object(oracle, "_chainlink", cl):
        with patch.object(oracle._coingecko, "get_price", return_value=cg):
            result = oracle.get_price("ETH", "USD")
    assert result is cg


def test_ait_fixed_nonpositive_price_rejected_3099(monkeypatch):
    """#3099: non-positive fixed AIT prices are refused, not served."""
    oracle = PriceOracle()
    with patch.dict(os.environ, {"AIT_USD_FIXED_PRICE": "-1"}):
        with patch.object(oracle._chainlink, "get_price", return_value=None):
            with patch.object(oracle._coingecko, "get_price", return_value=None):
                assert oracle.get_price("AIT", "USD") is None
    with patch.dict(os.environ, {"AIT_EUR_FIXED_PRICE": "0"}):
        with patch.object(oracle._chainlink, "get_price", return_value=None):
            with patch.object(oracle._coingecko, "get_price", return_value=None):
                assert oracle.get_price("AIT", "EUR") is None


# ── #3943: rate-limit backoff + cross-process reuse ──────────────────────────


def _reset_backoff(monkeypatch):
    """Backoff state is class-level (shared) — isolate each test."""
    monkeypatch.setattr(CoinGeckoOracle, "_backoff_until", 0.0)
    monkeypatch.setattr(CoinGeckoOracle, "_backoff_failures", 0)
    monkeypatch.setattr(CoinGeckoOracle, "_cache_warned_at", {})


def _gecko_fail(monkeypatch, tmp_path, calls: list):
    """A CoinGecko oracle whose every fetch 429s; `calls` counts attempts."""
    import urllib.error
    import urllib.request

    def _raise(*a, **k):
        calls.append(1)
        raise urllib.error.HTTPError("https://x", 429, "Too Many Requests", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", _raise)
    monkeypatch.setattr(CoinGeckoOracle, "_disk_cache_path", str(tmp_path / "price_cache.json"))
    monkeypatch.setattr(CoinGeckoOracle, "_cache", {})
    _reset_backoff(monkeypatch)
    return CoinGeckoOracle()


def test_429_arms_backoff_and_suppresses_network_3943(tmp_path, monkeypatch):
    """The chronic-flap shape: a 429 must not be retried on the next caller.
    The second get_price makes NO network attempt and answers None (no disk
    cache in this test) instead of hammering the free-tier limit."""
    calls: list = []
    oracle = _gecko_fail(monkeypatch, tmp_path, calls)
    assert oracle.get_price("ETH", "USD") is None
    assert len(calls) == 1
    assert CoinGeckoOracle._in_backoff()
    # Expire the memory TTL conceptually — the suppression must come from
    # backoff, not caching.
    CoinGeckoOracle._cache.clear()
    assert oracle.get_price("ETH", "USD") is None
    assert len(calls) == 1  # no second network attempt while backing off


def test_backoff_expiry_retries_once_3943(tmp_path, monkeypatch):
    calls: list = []
    oracle = _gecko_fail(monkeypatch, tmp_path, calls)
    oracle.get_price("ETH", "USD")
    assert len(calls) == 1
    # Pretend the backoff window passed: exactly one new attempt is made,
    # and its failure re-arms the backoff.
    CoinGeckoOracle._backoff_until = 0.0
    oracle.get_price("ETH", "USD")
    assert len(calls) == 2
    assert CoinGeckoOracle._in_backoff()


def test_backoff_escalates_and_success_resets_3943(tmp_path, monkeypatch):
    import time

    calls: list = []
    oracle = _gecko_fail(monkeypatch, tmp_path, calls)
    oracle.get_price("ETH", "USD")
    first_delay = CoinGeckoOracle._backoff_until - time.time()
    assert 60 < first_delay < 180  # base ~120s jittered
    CoinGeckoOracle._backoff_until = 0.0
    oracle.get_price("ETH", "USD")
    second_delay = CoinGeckoOracle._backoff_until - time.time()
    assert second_delay > first_delay  # exponential escalation

    # Recovery: a successful fetch resets the epoch.
    import time as _t

    oracle2 = _gecko(monkeypatch, tmp_path, _t.time() - 5)
    CoinGeckoOracle._backoff_until = 0.0
    result = oracle2.get_price("ETH", "USD")
    assert result is not None
    assert CoinGeckoOracle._backoff_failures == 0
    assert not CoinGeckoOracle._in_backoff()


def test_fresh_disk_entry_serves_without_network_3943(tmp_path, monkeypatch):
    """The cross-process collapse: a disk entry written moments ago by any
    other consumer answers with zero network calls — this is what keeps N
    host processes inside one upstream rate budget."""
    import time

    calls: list = []
    oracle = _gecko_fail(monkeypatch, tmp_path, calls)
    cache_file = tmp_path / "price_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "ETH/USD": {
                    "base": "ETH",
                    "quote": "USD",
                    "price": "3000",
                    "timestamp": time.time() - 10,
                    "cached_at": time.time() - 5,
                }
            }
        )
    )
    result = oracle.get_price("ETH", "USD")
    assert result is not None and result.price == Decimal("3000")
    assert calls == []  # no network at all


def test_stale_disk_entry_does_not_block_fetch_3943(tmp_path, monkeypatch):
    """A disk entry older than the reuse window is fallback-only — the
    oracle still fetches fresh data."""
    import time

    calls: list = []
    oracle = _gecko_fail(monkeypatch, tmp_path, calls)
    cache_file = tmp_path / "price_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "ETH/USD": {
                    "base": "ETH",
                    "quote": "USD",
                    "price": "2999",
                    "timestamp": time.time() - 400,
                    "cached_at": time.time() - 390,
                }
            }
        )
    )
    result = oracle.get_price("ETH", "USD")
    assert len(calls) == 1  # fetch attempted despite the disk entry
    # …and the disk fallback still answered since the fetch 429'd.
    assert result is not None and result.price == Decimal("2999")


def test_cached_fallback_warning_rate_limited_3943(tmp_path, monkeypatch, caplog):
    """The journal flap source: 'Serving cached price' fired once per caller.
    It must fire at most once per pair per 15 min."""
    import logging
    import time

    cache_file = tmp_path / "price_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "ETH/USD": {
                    "base": "ETH",
                    "quote": "USD",
                    "price": "2999",
                    "timestamp": time.time() - 400,
                    "cached_at": time.time() - 390,
                }
            }
        )
    )
    monkeypatch.setattr(CoinGeckoOracle, "_disk_cache_path", str(cache_file))
    _reset_backoff(monkeypatch)
    oracle = CoinGeckoOracle()
    with caplog.at_level(logging.WARNING):
        oracle._get_cached_from_disk("ETH/USD")
        oracle._get_cached_from_disk("ETH/USD")
        oracle._get_cached_from_disk("ETH/USD")
    warnings = [r for r in caplog.records if "Serving cached price" in r.message]
    assert len(warnings) == 1
