"""
Price feed oracle for AITBC bridge operations.

Priority order:
  1. Chainlink on-chain feeds (requires ETH_RPC_URL)
  2. CoinGecko REST API (public, no key required - fallback)

Usage:
    oracle = get_price_oracle()
    price = oracle.get_price("ETH", "USD")
"""

from __future__ import annotations

import http.client
import json
import math
import random
from decimal import Decimal, InvalidOperation
import os
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, cast

from aitbc import get_logger
from aitbc.constants import DATA_DIR

logger = get_logger(__name__)

# ── Chainlink feed addresses (Ethereum mainnet) ───────────────────────────────
# Sepolia feeds publish test values on an irregular schedule — fine for
# verification, not a mainnet price source (see CHAINLINK_MAX_AGE_SECONDS).
CHAINLINK_FEEDS_SEPOLIA: dict[str, str] = {
    "ETH/USD": "0x694AA1769357215DE4FAC081bf1f309aDC325306",
}

CHAINLINK_FEEDS_MAINNET: dict[str, str] = {
    "ETH/USD": "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419",
    "BTC/USD": "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c",
    "LINK/USD": "0x2c1d072e956AFFC0D435Cb7AC308d97936Ed4a28",
    "USDT/USD": "0x3E7d1eAB13ad0104d2750B8863b489D65364e32D",
}

# Chainlink AggregatorV3Interface ABI (minimal — latestRoundData only)
_CHAINLINK_ABI = [
    {
        "inputs": [],
        "name": "latestRoundData",
        "outputs": [
            {"name": "roundId", "type": "uint80"},
            {"name": "answer", "type": "int256"},
            {"name": "startedAt", "type": "uint256"},
            {"name": "updatedAt", "type": "uint256"},
            {"name": "answeredInRound", "type": "uint80"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# CoinGecko coin ID mapping
_COINGECKO_IDS: dict[str, str] = {
    "ETH": "ethereum",
    "BTC": "bitcoin",
    "LINK": "chainlink",
    "USDT": "tether",
    "USDC": "usd-coin",
    "BNB": "binancecoin",
    "AIT": "aitbc",
}

_COINGECKO_BASE = "https://api.coingecko.com/api/v3"

# Compute-backed AIT reference price: 1 AIT ≈ one compute-hour on the
# RTX 4060 Ti 16GB reference rig. EUR is the pricing anchor; USD and
# ETH quotes are derived via live ETH prices. Used when neither
# AIT_EUR_FIXED_PRICE nor AIT_USD_FIXED_PRICE is configured.
# Derivation (BOM amortized over a 3-year fully-booked life + wall-draw
# electricity): the companion operations reference-price publisher, published in
# website/reference.json. See docs/getting-started/ait-value-model.md.
AIT_REFERENCE_PRICE_EUR = Decimal("0.25")

# Timestamps this far in the future are not "fresh" — they indicate a broken
# or adversarial feed. Small positive skew is tolerated for clock drift.
_MAX_FUTURE_SKEW_SECONDS = 300


@dataclass
class PriceResult:
    base: str
    quote: str
    price: Decimal
    source: str
    timestamp: float = field(default_factory=time.time)
    raw: dict[str, Any] = field(default_factory=dict)

    def age_seconds(self) -> float:
        return time.time() - self.timestamp


class ChainlinkOracle:
    """Reads prices from Chainlink on-chain aggregators."""

    def __init__(self, feeds: dict[str, str] | None = None):
        if feeds is not None:
            self.feeds = feeds
        elif os.getenv("ETH_NETWORK", "").lower() == "sepolia":
            self.feeds = CHAINLINK_FEEDS_SEPOLIA
        else:
            self.feeds = CHAINLINK_FEEDS_MAINNET

    def get_price(self, base: str, quote: str = "USD") -> PriceResult | None:
        pair = f"{base}/{quote}"
        feed_addr = self.feeds.get(pair)
        if not feed_addr:
            logger.debug("No Chainlink feed for pair: %s", pair)
            return None
        try:
            from aitbc.ethereum_rpc import get_ethereum_client

            client = get_ethereum_client()
            decimals = client.call_contract(feed_addr, _CHAINLINK_ABI, "decimals")
            round_data = client.call_contract(feed_addr, _CHAINLINK_ABI, "latestRoundData")
            answer = int(round_data[1])
            updated_at = int(round_data[3])
            # #3099: a non-positive feed answer is never a valid price —
            # paying out on zero/negative is worse than retrying later.
            if answer <= 0:
                logger.warning(
                    "Chainlink %s answer non-positive (%s) — treating feed as unavailable",
                    pair,
                    answer,
                )
                return None
            # Treat a stale feed answer as unavailable — paying out on an old
            # price is worse than retrying later. Sepolia feeds are sparse
            # test data, so the default is generous (3 days). A timestamp far
            # in the future is equally untrustworthy (#3099).
            max_age = int(os.getenv("CHAINLINK_MAX_AGE_SECONDS", "259200"))
            age = time.time() - updated_at
            if age < -_MAX_FUTURE_SKEW_SECONDS or age > max_age:
                logger.warning(
                    "Chainlink %s answer unusable (age %.0fs, max_age %ss) — treating feed as unavailable",
                    pair,
                    age,
                    max_age,
                )
                return None
            price = Decimal(answer) / (Decimal(10) ** decimals)
            return PriceResult(
                base=base,
                quote=quote,
                price=price,
                source="chainlink",
                timestamp=updated_at,
                raw={"feed": feed_addr, "round_id": round_data[0], "answer": answer},
            )
        # oracle probe: any feed/web3 failure means unavailable, fall through to next source
        except Exception as e:  # noqa: BLE001
            logger.debug("Chainlink price fetch failed for %s: %s", pair, e)
            return None


class CoinGeckoOracle:
    """Reads prices from CoinGecko public REST API (no key required)."""

    _cache: ClassVar[dict[str, PriceResult]] = {}
    _cache_ttl: int = 60  # seconds (in-memory)
    _disk_cache_path: str = os.path.join(str(DATA_DIR), "price_cache.json")
    _disk_cache_max_age: int = int(os.getenv("PRICE_CACHE_MAX_AGE", "3600"))  # 1 hour default
    # #3943: the free tier limits per source IP, and every consumer process on
    # a host shares one upstream budget — backoff state is class-level like
    # the cache, so all instances in a process adapt together. A fetch
    # failure backs off exponentially (base → cap, jittered); while backing
    # off the oracle never touches the network and serves the disk fallback.
    _backoff_until: ClassVar[float] = 0.0
    _backoff_failures: ClassVar[int] = 0
    _cache_warned_at: ClassVar[dict[str, float]] = {}

    @staticmethod
    def _backoff_base_seconds() -> int:
        try:
            return int(os.getenv("COINGECKO_BACKOFF_BASE_SECONDS", "120"))
        except ValueError:
            return 120

    @staticmethod
    def _backoff_max_seconds() -> int:
        try:
            return int(os.getenv("COINGECKO_BACKOFF_MAX_SECONDS", "1800"))
        except ValueError:
            return 1800

    @classmethod
    def _in_backoff(cls) -> bool:
        return time.time() < cls._backoff_until

    def _note_fetch_failure(self, cache_key: str, err: Exception) -> None:
        """Escalate the shared backoff epoch and log once per attempt.

        Attempts are sparse by construction — one per backoff expiry — so a
        warning per attempt is the right visibility without the journal flap
        (#3943). Suppressed in-backoff calls never reach here."""
        cls = type(self)
        cls._backoff_failures += 1
        base = self._backoff_base_seconds()
        cap = self._backoff_max_seconds()
        delay = min(cap, base * (2 ** min(cls._backoff_failures - 1, 7)))
        jittered = delay * random.uniform(0.9, 1.1)
        cls._backoff_until = time.time() + jittered
        logger.warning(
            "CoinGecko price fetch failed for %s: %s — backing off %.0fs (failure %d)",
            cache_key,
            err,
            jittered,
            cls._backoff_failures,
        )

    def _note_fetch_success(self) -> None:
        cls = type(self)
        if cls._backoff_failures:
            logger.info("CoinGecko price fetch recovered after %d failure(s)", cls._backoff_failures)
        cls._backoff_failures = 0
        cls._backoff_until = 0.0

    def _get_fresh_disk(self, cache_key: str) -> PriceResult | None:
        """A disk-cached price another process fetched within the reuse
        window, or None. Cross-process reuse (#3943): every consumer on a
        host shares one upstream rate budget, so a fresh entry written by
        any of them is served without a network call. Freshness is measured
        from ``cached_at`` (when the data was fetched), not the upstream
        price timestamp. Healthy reuse is silent — no fallback warnings."""
        cache = self._read_disk_cache()
        entry = cache.get(cache_key)
        if not entry:
            return None
        cached_at = entry.get("cached_at", 0)
        if isinstance(cached_at, bool) or not isinstance(cached_at, (int, float)):
            return None
        if not math.isfinite(cached_at) or time.time() - cached_at >= self._cache_ttl:
            return None
        try:
            price = Decimal(str(entry.get("price", 0)))
        except (TypeError, ValueError, InvalidOperation):
            return None
        if not price.is_finite() or price <= 0:
            return None
        ts = entry.get("timestamp", 0)
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts <= 0:
            return None
        return PriceResult(
            base=entry.get("base", ""),
            quote=entry.get("quote", ""),
            price=price,
            source="coingecko",
            timestamp=ts,
            raw={"shared_disk_entry": True},
        )

    def _read_disk_cache(self) -> dict[str, Any]:
        """Read the on-disk last-known-good price cache."""
        try:
            with open(self._disk_cache_path) as f:
                return cast(dict[str, Any], json.load(f))
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            logger.warning("Ignoring corrupt price cache %s: %s", self._disk_cache_path, e)
            return {}

    def _write_disk_cache(self, cache: dict[str, Any]) -> None:
        """Write the on-disk last-known-good price cache."""
        try:
            os.makedirs(os.path.dirname(self._disk_cache_path), exist_ok=True)
            with open(self._disk_cache_path, "w") as f:
                json.dump(cache, f)
        except OSError as e:
            logger.warning("Failed to write price cache to %s: %s", self._disk_cache_path, e)

    def _get_cached_from_disk(self, cache_key: str) -> PriceResult | None:
        """Return a cached price from disk if it exists and is within max age."""
        cache = self._read_disk_cache()
        entry = cache.get(cache_key)
        if not entry:
            return None
        cached_ts = entry.get("timestamp", 0)
        cached_price_raw = entry.get("price", 0)
        # #3099: never serve a non-finite or non-positive cached price, and a
        # missing/garbage/future timestamp cannot be trusted as fresh. JSON
        # cache entries carry int/float timestamps; anything else (bool,
        # string, null) is unusable. float() is banned in this file
        # (no-float-money), so numeric types are accepted as-is.
        if isinstance(cached_ts, bool) or not isinstance(cached_ts, (int, float)):
            logger.warning("Ignoring unusable disk cache entry for %s", cache_key)
            return None
        try:
            cached_price = Decimal(str(cached_price_raw))
        except (TypeError, ValueError, InvalidOperation):
            logger.warning("Ignoring unusable disk cache entry for %s", cache_key)
            return None
        if not cached_price.is_finite() or cached_price <= 0 or not math.isfinite(cached_ts):
            logger.warning("Ignoring unusable disk cache entry for %s", cache_key)
            return None
        age = time.time() - cached_ts
        if age > self._disk_cache_max_age or age < -_MAX_FUTURE_SKEW_SECONDS:
            logger.debug("Disk cache for %s is stale (%.0fs > %ss)", cache_key, age, self._disk_cache_max_age)
            return None
        # #3943: the fallback answer is the designed degraded mode, not an
        # incident — warn at most once per 15 min per pair instead of once
        # per caller, or every consumer process flaps the journal alert.
        cls = type(self)
        now = time.time()
        if now - cls._cache_warned_at.get(cache_key, 0.0) >= 900:
            cls._cache_warned_at[cache_key] = now
            logger.warning("Serving cached price for %s (age %.0fs, source: cached)", cache_key, age)
        return PriceResult(
            base=entry.get("base", ""),
            quote=entry.get("quote", ""),
            price=cached_price,
            source="cached",
            timestamp=cached_ts,
            raw={"cached_at": entry.get("cached_at", "")},
        )

    def _store_to_disk(self, cache_key: str, result: PriceResult) -> None:
        """Persist a successful price result to the on-disk cache."""
        cache = self._read_disk_cache()
        cache[cache_key] = {
            "base": result.base,
            "quote": result.quote,
            "price": str(result.price),
            "timestamp": result.timestamp,
            "cached_at": time.time(),
        }
        self._write_disk_cache(cache)

    @staticmethod
    def _max_age_seconds() -> int:
        """Max accepted age of a CoinGecko ``last_updated_at`` (default 1 h, as the disk cache)."""
        try:
            return int(os.getenv("COINGECKO_MAX_AGE_SECONDS", "3600"))
        except ValueError:
            return 3600

    def get_price(self, base: str, quote: str = "USD") -> PriceResult | None:
        cache_key = f"{base}/{quote}"
        cached = self._cache.get(cache_key)
        if cached and cached.age_seconds() < self._cache_ttl:
            return cached

        coin_id = _COINGECKO_IDS.get(base.upper())
        if not coin_id:
            logger.debug("No CoinGecko ID for token: %s", base)
            return None

        # #3943: a fresh disk entry written by ANY consumer process on this
        # host answers without spending the shared upstream rate budget.
        # Its existence proves an upstream success within the reuse window,
        # so it also clears this process's backoff epoch.
        fresh = self._get_fresh_disk(cache_key)
        if fresh is not None:
            self._note_fetch_success()
            self._cache[cache_key] = fresh
            return fresh

        # #3943: while backing off, never touch the network — the disk
        # fallback (itself age-bounded) is the only answer.
        if self._in_backoff():
            logger.debug("CoinGecko fetch for %s suppressed by rate-limit backoff", cache_key)
            return self._get_cached_from_disk(cache_key)

        return self._fetch_upstream(coin_id, base, quote, cache_key)

    def _fetch_upstream(self, coin_id: str, base: str, quote: str, cache_key: str) -> PriceResult | None:
        """One upstream simple/price fetch with validation, caching and the
        failure bookkeeping (#3943 backoff) — split from get_price for the
        complexity ratchet."""
        vs_currency = quote.lower()
        try:
            import urllib.request

            url = f"{_COINGECKO_BASE}/simple/price?ids={coin_id}&vs_currencies={vs_currency}&include_last_updated_at=true"
            req = urllib.request.Request(url, headers={"User-Agent": "aitbc-oracle/1.0"})
            # base URL is a hardcoded https:// literal (_COINGECKO_BASE); only query-string values are interpolated
            with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
                data = json.loads(resp.read())

            if coin_id not in data:
                return None

            entry = data[coin_id]
            raw_price = entry.get(vs_currency)
            if raw_price is None:
                return None

            result = self._entry_to_result(base, quote, entry, raw_price, cache_key)
            if result is None:
                # Unusable entry (#3099): same path as a stale answer —
                # nothing is cached or persisted, and only the (itself
                # age- and positivity-bounded) disk fallback may answer.
                return self._get_cached_from_disk(cache_key)
            # #1769: a successful response can still carry an old
            # last_updated_at (thin/delisted market). Paying out on it is worse
            # than retrying, so an answer older than the bound is treated like
            # a failed fetch: nothing is cached or persisted, and only the
            # (itself age-bounded) disk fallback may answer.
            max_age = self._max_age_seconds()
            age = result.age_seconds()
            if age > max_age:
                logger.warning(
                    "CoinGecko %s answer stale (age %.0fs > %ss) — treating source as unavailable",
                    cache_key,
                    age,
                    max_age,
                )
                return self._get_cached_from_disk(cache_key)
            self._note_fetch_success()
            self._cache[cache_key] = result
            self._store_to_disk(cache_key, result)
            return result
        except (
            ImportError,
            OSError,
            http.client.HTTPException,
            RuntimeError,
            ArithmeticError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
        ) as e:
            self._note_fetch_failure(cache_key, e)
            # Fall back to on-disk last-known-good cache
            disk_cached = self._get_cached_from_disk(cache_key)
            if disk_cached:
                return disk_cached
            return None

    def _entry_to_result(
        self,
        base: str,
        quote: str,
        entry: dict[str, Any],
        raw_price: Any,
        cache_key: str,
    ) -> PriceResult | None:
        """Validate a CoinGecko simple/price entry into a PriceResult (#3099).

        Returns None — meaning "source unavailable" — when the price is not a
        finite positive Decimal, or when ``last_updated_at`` is missing,
        unparseable, non-positive, NaN/inf, or far in the future. In
        particular a missing timestamp is never stamped "now": that would
        defeat the #1769 staleness bound. The caller decides the fallback.
        """
        try:
            price_value = Decimal(str(raw_price))
        except (TypeError, ValueError, InvalidOperation) as e:
            logger.warning(
                "CoinGecko %s entry unusable (%s) — treating source as unavailable",
                cache_key,
                e,
            )
            return None
        # last_updated_at must be a real JSON number — a missing key, null,
        # bool, or string is unusable (#3099). float() is banned in this
        # file (no-float-money), so int/float are accepted as-is.
        updated_ts_raw = entry.get("last_updated_at")
        if updated_ts_raw is None or isinstance(updated_ts_raw, bool) or not isinstance(updated_ts_raw, (int, float)):
            logger.warning(
                "CoinGecko %s entry missing/unusable last_updated_at — treating source as unavailable",
                cache_key,
            )
            return None
        updated_ts = updated_ts_raw
        age = time.time() - updated_ts
        if (
            not price_value.is_finite()
            or price_value <= 0
            or not math.isfinite(updated_ts)
            or updated_ts <= 0
            or age < -_MAX_FUTURE_SKEW_SECONDS
        ):
            logger.warning(
                "CoinGecko %s answer invalid (price=%s, last_updated_at=%s) — treating source as unavailable",
                cache_key,
                raw_price,
                entry.get("last_updated_at"),
            )
            return None
        return PriceResult(
            base=base.upper(),
            quote=quote.upper(),
            price=price_value,
            source="coingecko",
            timestamp=updated_ts,
            raw=entry,
        )


class PriceOracle:
    """
    Composite price oracle with automatic source fallback.
    Priority: Chainlink → CoinGecko
    """

    def __init__(self):
        self._chainlink = ChainlinkOracle()
        self._coingecko = CoinGeckoOracle()

    def _ait_derived_price(self, ait_eur: Decimal, quote: str, eur_source: str) -> PriceResult | None:
        """Return the AIT price for `quote` anchored at `ait_eur`.

        EUR answers directly; USD and ETH are derived via live ETH oracle
        prices. Returns None when derivation is impossible.
        """
        # #3099: a non-positive anchor or derivation input must never produce
        # a served price.
        if not ait_eur.is_finite() or ait_eur <= 0:
            logger.warning("Refusing AIT derived price from non-positive anchor: %s", ait_eur)
            return None
        if quote.upper() == "EUR":
            return PriceResult("AIT", quote, ait_eur, eur_source, time.time(), {"source": eur_source})

        eth_usd = self._coingecko.get_price("ETH", "USD")
        eth_eur = self._coingecko.get_price("ETH", "EUR")
        if eth_usd is None or eth_eur is None:
            logger.warning("Cannot derive AIT/%s from EUR anchor — ETH oracle unavailable", quote)
            return None
        # #3099: derivation inputs must be finite and positive too.
        eth_prices_ok = all(r.price.is_finite() and r.price > 0 for r in (eth_usd, eth_eur))
        if not eth_prices_ok:
            logger.warning("Cannot derive AIT/%s from EUR anchor — ETH oracle price invalid", quote)
            return None
        if quote.upper() == "USD":
            derived = ait_eur * eth_usd.price / eth_eur.price
            return PriceResult(
                "AIT",
                quote,
                derived,
                "derived",
                time.time(),
                {"source": eur_source, "ait_eur": ait_eur, "eth_usd": eth_usd.price, "eth_eur": eth_eur.price},
            )
        if quote.upper() == "ETH":
            derived = ait_eur / eth_eur.price
            return PriceResult(
                "AIT",
                quote,
                derived,
                "derived",
                time.time(),
                {"source": eur_source, "ait_eur": ait_eur, "eth_eur": eth_eur.price},
            )
        return None

    def get_price(self, base: str, quote: str = "USD") -> PriceResult | None:
        """Get price, trying Chainlink first then CoinGecko."""
        # Special case: AIT is compute-backed, not market-listed. 1 AIT ≈ one
        # compute-hour on the RTX 4060 Ti 16GB reference rig, anchored at
        # AIT_REFERENCE_PRICE_EUR (see ait-value-model.md).
        #   AIT_EUR_FIXED_PRICE — overrides the EUR anchor
        #   AIT_USD_FIXED_PRICE — pins the USD quote directly (legacy)
        #   no env              — the €0.25 compute-backed reference
        if base.upper() == "AIT":
            result = self._get_ait_price(base, quote)
            if result is not None:
                return result

        result = self._chainlink.get_price(base, quote)
        if result is not None:
            logger.debug("Price from Chainlink %s/%s: %s", base, quote, result.price)
            return result

        result = self._coingecko.get_price(base, quote)
        if result is not None:
            logger.debug("Price from CoinGecko %s/%s: %s", base, quote, result.price)
            return result

        logger.warning("No price available for pair: %s/%s", base, quote)
        return None

    def _get_ait_price(self, base: str, quote: str) -> PriceResult | None:
        eur_fixed = os.getenv("AIT_EUR_FIXED_PRICE")
        usd_fixed = os.getenv("AIT_USD_FIXED_PRICE")

        if eur_fixed:
            try:
                result = self._ait_derived_price(Decimal(eur_fixed), quote, "fixed_eur")
                if result is not None:
                    return result
            except (ValueError, InvalidOperation):
                logger.warning("Invalid AIT_EUR_FIXED_PRICE: %s", eur_fixed)

        if usd_fixed and quote.upper() == "USD":
            try:
                price = Decimal(usd_fixed)
                if not price.is_finite() or price <= 0:
                    logger.warning("Refusing non-positive AIT_USD_FIXED_PRICE: %s", usd_fixed)
                else:
                    logger.debug("Using fixed AIT/USD price: %s", price)
                    return PriceResult(base, quote, price, "fixed", time.time(), {"source": "fixed_price"})
            except (ValueError, InvalidOperation):
                logger.warning("Invalid AIT_USD_FIXED_PRICE: %s", usd_fixed)

        if not eur_fixed and not usd_fixed:
            result = self._ait_derived_price(AIT_REFERENCE_PRICE_EUR, quote, "reference")
            if result is not None:
                return result
        return None

    def get_price_or_raise(self, base: str, quote: str = "USD") -> PriceResult:
        result = self.get_price(base, quote)
        if result is None:
            raise ValueError(f"No price feed available for {base}/{quote}")
        return result

    def get_ait_price(self) -> Decimal | None:
        """Get AIT/USD price (CoinGecko only — not on Chainlink mainnet feeds)."""
        result = self._coingecko.get_price("AIT", "USD")
        return result.price if result else None

    def health_check(self) -> dict[str, Any]:
        """Return status of each oracle source."""
        eth_cg = self._coingecko.get_price("ETH", "USD")
        eth_cl = self._chainlink.get_price("ETH", "USD")
        return {
            "coingecko": {
                "status": "ok" if eth_cg else "unavailable",
                "eth_usd": eth_cg.price if eth_cg else None,
                "source": "coingecko",
            },
            "chainlink": {
                "status": "ok" if eth_cl else "unavailable (needs ETH_RPC_URL)",
                "eth_usd": eth_cl.price if eth_cl else None,
                "source": "chainlink",
            },
        }


# Global singleton
_oracle: PriceOracle | None = None


def get_price_oracle() -> PriceOracle:
    global _oracle
    if _oracle is None:
        _oracle = PriceOracle()
    return _oracle
