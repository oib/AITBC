"""
Oracle Service - Real-time price feed aggregation

Provides price data from multiple sources:
- Chainlink Price Feeds (mainnet/testnet)
- Aggregated market data
- Manual price updates (admin)
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.http_client import RequestIDPropagatingClient

logger = get_logger(__name__)

# #3882: ``AggregatedPriceFeed._prices``/``_last_update`` are keyed by pair
# string. Anonymous GETs cannot mint keys (unmapped pairs never cache), but
# the admin ``set_price`` path accepts arbitrary pair names — cap the cache
# so admin input cannot grow it forever. Fetched prices only ever cover the
# small fixed feed/coin_map sets, so 100 leaves ample headroom.
_MAX_ORACLE_PAIRS = 100

# #4343: a manual price is an operator override, not a cache entry — it is
# served ahead of upstream feeds until its operator-set expiry, and
# OracleService persists it through RedisStateManager so a restart does not
# silently drop it (the old code wrote it into the 300 s fetch cache, so it
# lived five minutes and then the upstream price — or nothing — replaced it).
_MANUAL_PRICE_NAMESPACE = "oracle_manual_price"
_DEFAULT_MANUAL_TTL_SECONDS = 24 * 3600
_MAX_MANUAL_TTL_SECONDS = 30 * 24 * 3600
_MIN_MANUAL_TTL_SECONDS = 60

# Expected failure surface for the price-feed helpers: filesystem/JSON,
# data-shape, runtime, httpx transport/decoding errors and decimal parse
# failures. BaseExceptions still propagate.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    InvalidOperation,
)


class PriceSource(Enum):
    """Sources of price data"""

    chainlink = "chainlink"
    aggregated = "aggregated"
    manual = "manual"
    cached = "cached"


@dataclass
class PriceData:
    """Price data point"""

    pair: str
    price: Decimal
    source: PriceSource
    timestamp: datetime
    confidence: float
    round_id: int | None = None
    block_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "price": self.price,
            "source": self.source.value,
            "timestamp": self.timestamp.isoformat(),
            "confidence": self.confidence,
            "round_id": self.round_id,
            "block_number": self.block_number,
        }


@dataclass
class _ManualOverride:
    """An operator-set price served ahead of upstream until ``expires_at`` (#4343)."""

    pair: str
    price: Decimal
    confidence: float
    set_at: datetime
    expires_at: datetime

    def to_price_data(self) -> PriceData:
        return PriceData(
            pair=self.pair,
            price=self.price,
            source=PriceSource.manual,
            timestamp=self.set_at,
            confidence=self.confidence,
        )

    def to_doc(self) -> dict[str, Any]:
        return {
            "price": str(self.price),
            "confidence": self.confidence,
            "set_at": self.set_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }

    @classmethod
    def from_doc(cls, pair: str, doc: dict[str, Any]) -> _ManualOverride | None:
        """Rebuild an override from a persisted doc; None when malformed."""
        try:
            return cls(
                pair=pair,
                price=Decimal(str(doc["price"])),
                confidence=float(doc["confidence"]),
                set_at=datetime.fromisoformat(str(doc["set_at"])),
                expires_at=datetime.fromisoformat(str(doc["expires_at"])),
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None


class ChainlinkAdapter:
    """
    Chainlink Price Feed adapter.

    Fetches prices from Chainlink oracles on Ethereum
    or other supported networks.
    """

    PRICE_FEEDS = {
        "ETH/USD": "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419",
        "LINK/USD": "0x2c1d072e956AFFC0D435Cb7AC38EF18d24d9127c",
        "DAI/USD": "0xAed0c38402a5d7df9586C690b38Fc32549649B6F",
        "USDC/USD": "0x8fFfFfd4AfB6115b954Bd326cbe7B4BA576818f6",
        "USDT/USD": "0x3E7d1eAB13ad0104d2750B8863b489D65364e32D",
        "AITBC/USD": None,
    }
    ABI = [
        {
            "inputs": [],
            "name": "latestRoundData",
            "outputs": [
                {"internalType": "uint80", "name": "roundId", "type": "uint80"},
                {"internalType": "int256", "name": "answer", "type": "int256"},
                {"internalType": "uint256", "name": "startedAt", "type": "uint256"},
                {"internalType": "uint256", "name": "updatedAt", "type": "uint256"},
                {"internalType": "uint80", "name": "answeredInRound", "type": "uint80"},
            ],
            "stateMutability": "view",
            "type": "function",
        }
    ]

    def __init__(self, rpc_url: str = "https://ethereum-rpc.publicnode.com", enabled: bool = False):
        self.rpc_url = rpc_url
        self.enabled = enabled
        self._client = RequestIDPropagatingClient(timeout=30.0)
        self._decimals = 8

    async def get_price(self, pair: str) -> PriceData | None:
        """Fetch price from Chainlink oracle"""
        if not self.enabled:
            return None
        feed_address = self.PRICE_FEEDS.get(pair)
        if not feed_address:
            logger.debug("No Chainlink feed for %s", pair)
            return None
        try:
            # eth_call latestRoundData() — selector 0xfeaf968c; return data is
            # five 32-byte words: roundId | answer | startedAt | updatedAt |
            # answeredInRound. answer is a signed int256 at 8 decimals.
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": feed_address, "data": "0xfeaf968c"}, "latest"],
            }
            response = await self._client.post(self.rpc_url, json=payload)
            if response is None or getattr(response, "status_code", 200) != 200:
                logger.debug("Chainlink RPC returned no usable response for %s", pair)
                return None
            body = response.json()
            result = body.get("result") if isinstance(body, dict) else None
            if not isinstance(result, str) or not result.startswith("0x") or len(result) < 2 + 64 * 5:
                logger.debug("Chainlink RPC returned malformed result for %s", pair)
                return None
            answer = int.from_bytes(bytes.fromhex(result[2 + 64 : 2 + 128]), "big", signed=True)
            if answer <= 0:
                return None
            round_id = int(result[2 : 2 + 64], 16)
            return PriceData(
                pair=pair,
                price=Decimal(answer) / (Decimal(10) ** self._decimals),
                source=PriceSource.chainlink,
                timestamp=datetime.now(UTC),
                confidence=0.95,
                round_id=round_id,
            )
        except _OPS_ERRORS as e:
            logger.warning("Chainlink fetch failed for %s: %s", pair, e)
            return None

    async def get_all_prices(self) -> dict[str, PriceData]:
        """Fetch all available prices from Chainlink"""
        if not self.enabled:
            return {}
        results = {}
        for pair in self.PRICE_FEEDS:
            price = await self.get_price(pair)
            if price:
                results[pair] = price
        return results


class AggregatedPriceFeed:
    """
    Aggregated price feed from multiple sources.

    Combines data from:
    - Chainlink (primary)
    - External APIs (CoinGecko, CoinMarketCap)
    - Local database
    """

    def __init__(self, session: Any = None) -> None:
        self.chainlink = ChainlinkAdapter(enabled=False)
        # #1361: the CoinGecko fallback needs its own client — ChainlinkAdapter
        # owns one privately and this class previously referenced a
        # nonexistent self._client, so every API fetch AttributeError'd into
        # the broad except and the fallback was dead code.
        self._client = RequestIDPropagatingClient(timeout=10.0)
        self._prices: dict[str, PriceData] = {}
        self._last_update: dict[str, datetime] = {}
        # #4343: operator overrides live apart from the fetch cache — they are
        # served ahead of upstream until their own expiry, never bounded by
        # the 300 s freshness window.
        self._manual_overrides: dict[str, _ManualOverride] = {}
        self._update_interval = 300
        self._lock = asyncio.Lock()
        self.session = session

    async def get_price(self, pair: str, max_age_seconds: int = 300) -> PriceData | None:
        """
        Get price for a trading pair.

        Args:
            pair: Trading pair (e.g., "ETH/USD")
            max_age_seconds: Maximum age of cached price

        Returns:
            PriceData or None if not available
        """
        async with self._lock:
            override = self._manual_overrides.get(pair)
            if override is not None:
                if override.expires_at > datetime.now(UTC):
                    return override.to_price_data()
                del self._manual_overrides[pair]
            last_update = self._last_update.get(pair)
            if last_update:
                age = (datetime.now(UTC) - last_update).total_seconds()
                if age < max_age_seconds:
                    return self._prices.get(pair)
            price = await self._fetch_price(pair)
            if price:
                self._prices[pair] = price
                self._last_update[pair] = price.timestamp
                return price
            # #2819: never serve a price older than max_age_seconds — the
            # stale-cache fallback used to return the last known price
            # indefinitely once upstream fetches failed.
            cached = self._prices.get(pair)
            cached_at = self._last_update.get(pair)
            if cached is not None and cached_at is not None:
                if (datetime.now(UTC) - cached_at).total_seconds() < max_age_seconds:
                    return cached
            return None

    # #4937: keyed by base asset so any BASE/{USD,EUR} pair resolves — the
    # mesh price source must serve ETH/EUR and AIT/USD, not just USD pairs.
    _BASE_COIN_MAP = {
        "ETH": "ethereum",
        "LINK": "chainlink",
        "USDC": "usd-coin",
        "USDT": "tether",
        "DAI": "dai",
        "AIT": "aitbc",
        "AITBC": "aitbc",
    }
    # CoinGecko vs_currencies values this feed will request.
    _SUPPORTED_QUOTES = {"usd", "eur"}

    async def get_all_prices(self) -> dict[str, PriceData]:
        """Get all available prices, including live manual overrides (#4343)."""
        pairs = ["ETH/USD", "ETH/EUR", "LINK/USD", "USDC/USD", "AIT/USD", "AITBC/USD"]
        for pair in pairs:
            await self.get_price(pair)
        result = dict(self._prices)
        now = datetime.now(UTC)
        for pair, override in self._manual_overrides.items():
            if override.expires_at > now:
                result[pair] = override.to_price_data()
        return result

    async def _fetch_price(self, pair: str) -> PriceData | None:
        """Fetch price from all sources"""
        price = await self.chainlink.get_price(pair)
        if price:
            return price
        price = await self._fetch_from_api(pair)
        if price:
            return price
        return None

    async def _fetch_from_api(self, pair: str) -> PriceData | None:
        """Fetch price from external API (CoinGecko)"""
        base, sep, quote = pair.partition("/")
        coin_id = self._BASE_COIN_MAP.get(base.upper()) if sep else None
        vs_currency = quote.lower()
        if not coin_id or vs_currency not in self._SUPPORTED_QUOTES:
            return None
        try:
            url = "https://api.coingecko.com/api/v3/simple/price"
            params = {"ids": coin_id, "vs_currencies": vs_currency, "include_24hr_change": "true"}
            response = await self._client.get(url, params=params, timeout=10)
            if response.status_code != 200:
                logger.warning("CoinGecko API returned %s", response.status_code)
                return None
            try:
                data = response.json()
            except _OPS_ERRORS as e:
                logger.warning("Failed to parse CoinGecko response: %s", e)
                return None
            if coin_id not in data:
                logger.warning("CoinGecko response missing %s", coin_id)
                return None
            price_data = data[coin_id]
            if not isinstance(price_data, dict):
                logger.warning("CoinGecko response malformed for %s", pair)
                return None
            price = price_data.get(vs_currency)
            price_data.get(f"{vs_currency}_24h_change", 0.0)  # ratchet: unawaited-async
            if price is None:
                logger.warning("CoinGecko response missing price for %s", pair)
                return None
            return PriceData(
                # str() first: the JSON value arrives as a binary float, and Decimal(0.1)
                # would preserve that error where Decimal("0.1") does not.
                pair=pair,
                price=Decimal(str(price)),
                source=PriceSource.aggregated,
                timestamp=datetime.now(UTC),
                confidence=0.9,
            )
        except _OPS_ERRORS as e:
            logger.warning("CoinGecko API error for %s: %s", pair, e)
            return None

    def set_manual_price(
        self, pair: str, price: Decimal, confidence: float = 1.0, ttl_seconds: int = _DEFAULT_MANUAL_TTL_SECONDS
    ) -> PriceData:
        """Set a manual price override (admin), served ahead of upstream feeds.

        #4343/#4377: the override carries its own operator-set expiry instead of
        borrowing the 300 s fetch-cache window — it no longer dies when the
        next upstream fetch lands, and it is not bounded by ``max_age_seconds``.
        OracleService persists it so a restart does not drop it.
        """
        # #2819: confidence propagates to every feed consumer — reject
        # non-finite or out-of-range values instead of storing them.
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence):
            raise ValueError(f"invalid oracle confidence {confidence!r}: must be a finite number")
        if not 0.0 <= confidence <= 1.0:
            raise ValueError(f"invalid oracle confidence {confidence!r}: must be within [0, 1]")
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or not _MIN_MANUAL_TTL_SECONDS <= ttl_seconds <= _MAX_MANUAL_TTL_SECONDS
        ):
            raise ValueError(
                f"invalid oracle ttl_seconds {ttl_seconds!r}: must be an integer within "
                f"[{_MIN_MANUAL_TTL_SECONDS}, {_MAX_MANUAL_TTL_SECONDS}]"
            )
        if pair not in self._manual_overrides and len(self._manual_overrides) >= _MAX_ORACLE_PAIRS:
            raise ValueError(f"oracle pair cache is full ({_MAX_ORACLE_PAIRS} pairs); refusing new pair {pair!r}")
        now = datetime.now(UTC)
        override = _ManualOverride(
            pair=pair,
            price=price,
            confidence=float(confidence),
            set_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        self._manual_overrides[pair] = override
        logger.info("Manual price set: %s = %s (expires %s)", pair, price, override.expires_at.isoformat())
        return override.to_price_data()


class OracleService:
    """
    Oracle service for the AITBC platform.

    Provides:
    - Real-time price feeds
    - Price history
    - Admin price setting
    - Multi-source aggregation
    """

    def __init__(self) -> None:
        self.feed = AggregatedPriceFeed()
        self._subscribers: list[Callable] = []
        self._lock = asyncio.Lock()
        self._running = False
        self._update_task: asyncio.Task | None = None
        # #4343: manual overrides persist through RedisStateManager (memory
        # fallback when Redis is down); ``_store`` is injectable for tests.
        self._store: Any = None
        self._manual_overrides_loaded = False

    async def start(self) -> None:
        """Start background price updates"""
        if self._running:
            return
        self._running = True
        self._update_task = create_task_with_logging(self._update_loop(), name="oracle_update_loop")
        logger.info("Oracle service started")

    def stop(self) -> None:
        """Stop background updates"""
        self._running = False
        if self._update_task:
            self._update_task.cancel()
        logger.info("Oracle service stopped")

    async def _update_loop(self) -> None:
        """Background loop for price updates"""
        while self._running:
            try:
                await self.feed.get_all_prices()
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break
            except _OPS_ERRORS as e:
                logger.error("Price update error: %s", e)
                await asyncio.sleep(10)

    def _get_store(self) -> Any:
        if self._store is None:
            from coordinator_api.contexts.infrastructure.services.redis_state import RedisStateManager

            self._store = RedisStateManager.get_instance_sync()
        return self._store

    async def _ensure_manual_overrides_loaded(self) -> None:
        """Hydrate persisted manual overrides once per process (#4343)."""
        if self._manual_overrides_loaded:
            return
        self._manual_overrides_loaded = True
        try:
            docs = await self._get_store().docs(_MANUAL_PRICE_NAMESPACE)
        except _OPS_ERRORS as e:
            logger.warning("Manual oracle override load failed: %s", e)
            return
        now = datetime.now(UTC)
        loaded = 0
        for pair, doc in docs.items():
            override = _ManualOverride.from_doc(pair, doc)
            if override is None:
                logger.warning("Dropping malformed manual oracle override for %s", pair)
                continue
            if override.expires_at <= now:
                continue
            self.feed._manual_overrides[pair] = override
            loaded += 1
        if loaded:
            logger.info("Loaded %d persisted manual oracle price override(s)", loaded)

    async def get_price(self, pair: str) -> dict[str, Any] | None:
        """Get current price for a pair"""
        await self._ensure_manual_overrides_loaded()
        price = await self.feed.get_price(pair)
        if price:
            return price.to_dict()
        return None

    async def get_all_prices(self) -> dict[str, dict[str, Any]]:
        """Get all available prices"""
        await self._ensure_manual_overrides_loaded()
        prices = await self.feed.get_all_prices()
        return {pair: data.to_dict() for pair, data in prices.items()}

    async def set_price(
        self,
        pair: str,
        price: Decimal,
        confidence: float = 1.0,
        source: str = "manual",
        ttl_seconds: int = _DEFAULT_MANUAL_TTL_SECONDS,
    ) -> dict[str, Any]:
        """Set price manually (admin function) — an override with operator-set expiry."""
        data = self.feed.set_manual_price(pair, price, confidence, ttl_seconds=ttl_seconds)
        override = self.feed._manual_overrides[pair]
        try:
            await self._get_store().set_doc(_MANUAL_PRICE_NAMESPACE, pair, override.to_doc(), ttl=ttl_seconds)
        except _OPS_ERRORS as e:
            # The in-memory override still serves this process; only the
            # restart-survival half is lost — do not fail the admin call.
            logger.warning("Manual oracle price persistence failed for %s: %s", pair, e)
        # Copy-on-read to avoid race condition during iteration
        async with self._lock:
            subscribers_copy = list(self._subscribers)
        for callback in subscribers_copy:
            try:
                create_task_with_logging(callback(data), name="oracle_callback")
            except _OPS_ERRORS as e:
                logger.warning("Price subscriber error: %s", e)
        return data.to_dict()

    async def subscribe(self, callback: Callable[..., Any]) -> None:
        """Subscribe to price updates"""
        async with self._lock:
            self._subscribers.append(callback)

    async def unsubscribe(self, callback: Callable[..., Any]) -> None:
        """Unsubscribe from price updates"""
        async with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)


_oracle_service: OracleService | None = None


def get_oracle_service() -> OracleService:
    """Get global oracle service instance"""
    global _oracle_service
    if _oracle_service is None:
        _oracle_service = OracleService()
    return _oracle_service
