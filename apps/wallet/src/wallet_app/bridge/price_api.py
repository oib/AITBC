"""
ETH-AIT Price API
Fetches ETH price via the shared price oracle and calculates AIT exchange rate.
"""

import asyncio
import math
import os
import time
from wallet_app.utc_time import utc_now_iso
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.oracles.price_oracle import AIT_REFERENCE_PRICE_EUR

logger = get_logger(__name__)

# Expected failure surface below: env-var Decimal conversion
# (ValueError/InvalidOperation), lazy oracle import (ImportError), and
# oracle feed I/O (OSError/httpx). RuntimeError covers abort-style raises;
# genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
)

# Last-resort flat USD value — only used when no ETH prices are available to
# convert the EUR-anchored compute reference and no env override is set.
_AIT_USD_FALLBACK = Decimal("0.25")


def decimal_env(
    env: str,
    default: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    """Bounded Decimal env knob — always returns a usable value.

    Unset, unparseable, non-finite, or out-of-[minimum, maximum] values log a
    warning and fall back to ``default`` (a trusted literal). NaN/Infinity
    must never reach money math: ``Decimal("nan")`` parses cleanly and
    ``Decimal("inf")`` silently disables every bound built on the value.
    """
    raw = os.getenv(env)
    text = default if raw is None or raw == "" else raw
    try:
        value = Decimal(text)
    except (ArithmeticError, TypeError, ValueError):
        logger.warning("Invalid %s=%r — using default %s", env, raw, default)
        return Decimal(default)
    if not value.is_finite() or (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        logger.warning("Out-of-range %s=%r — using default %s", env, raw, default)
        return Decimal(default)
    return value


def price_pin_env(env: str) -> Decimal | None:
    """Strictly-positive finite Decimal for a price pin; None (+warn) when
    unset or invalid — the caller skips that price source."""
    raw = os.getenv(env)
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(raw)
    except (ArithmeticError, TypeError, ValueError):
        logger.warning("Invalid %s=%r — ignoring price pin", env, raw)
        return None
    if not value.is_finite() or value <= 0:
        logger.warning("Non-positive %s=%r — ignoring price pin", env, raw)
        return None
    return value


def _ait_usd_price(eth_usd: Decimal | None = None, eth_eur: Decimal | None = None) -> Decimal:
    """Resolve AIT/USD price.

    Priority:
      1. AIT_EUR_FIXED_PRICE env, derived via live ETH/USD and ETH/EUR.
      2. AIT_USD_FIXED_PRICE env (legacy flat USD override).
      3. AIT_USD_PRICE env (explicit USD override).
      4. Compute-backed reference — EUR 0.25 per compute-hour on the RTX 4060
         Ti 16GB reference rig, converted to USD via live ETH prices.
      5. Flat USD fallback when no ETH prices are available at all.
    """
    eur_fixed = price_pin_env("AIT_EUR_FIXED_PRICE")
    if eur_fixed is not None and eth_usd is not None and eth_eur is not None and eth_eur > 0:
        return eur_fixed * eth_usd / eth_eur
    usd_fixed = price_pin_env("AIT_USD_FIXED_PRICE")
    if usd_fixed is not None:
        return usd_fixed
    usd_env = price_pin_env("AIT_USD_PRICE")
    if usd_env is not None:
        return usd_env
    if eth_usd is not None and eth_eur is not None and eth_eur > 0:
        return AIT_REFERENCE_PRICE_EUR * eth_usd / eth_eur
    return _AIT_USD_FALLBACK


async def get_eth_prices() -> dict[str, Decimal] | None:
    """
    Fetch current ETH price in USD and EUR via the shared price oracle
    (Chainlink → CoinGecko, with in-memory and on-disk caching).
    Falls back to ETH_USD_FIXED_PRICE / ETH_EUR_FIXED_PRICE env vars.
    Returns None if no source yields both prices.
    """
    try:
        from aitbc.oracles.price_oracle import get_price_oracle

        oracle = get_price_oracle()
        eth_usd = await asyncio.to_thread(oracle.get_price, "ETH", "USD")
        eth_eur = await asyncio.to_thread(oracle.get_price, "ETH", "EUR")

        if eth_usd and eth_eur:
            return {"usd": eth_usd.price, "eur": eth_eur.price}
    except _OPS_ERRORS as e:
        logger.error("Failed to fetch ETH prices: %s", e)

    fixed_usd = price_pin_env("ETH_USD_FIXED_PRICE")
    fixed_eur = price_pin_env("ETH_EUR_FIXED_PRICE")
    if fixed_usd is not None and fixed_eur is not None:
        return {"usd": fixed_usd, "eur": fixed_eur}
    if fixed_usd is not None or fixed_eur is not None:
        logger.warning("ETH fixed-price pins incomplete — set both ETH_USD_FIXED_PRICE and ETH_EUR_FIXED_PRICE")
    return None


def _bridge_price_max_age() -> float:
    """Max age in seconds a price feed may reach before it is stale."""
    try:
        value = float(os.getenv("BRIDGE_PRICE_MAX_AGE", "7200"))
    except (TypeError, ValueError):
        return 7200.0
    # float("nan") parses; every `age > max_age` comparison against NaN is
    # False, which would silently disable the stale-feed gate.
    if not math.isfinite(value) or value <= 0:
        logger.warning("Invalid BRIDGE_PRICE_MAX_AGE=%r — using 7200", os.getenv("BRIDGE_PRICE_MAX_AGE"))
        return 7200.0
    return value


async def get_eth_prices_meta() -> dict[str, Any] | None:
    """ETH prices plus feed freshness.

    Returns {"usd", "eur", "feed_age_seconds", "feed_source"} or None when no
    source yields both prices. ``feed_age_seconds`` is the age of the oldest
    underlying price point (the Chainlink round's on-chain ``updatedAt`` when
    the oracle path is live); env-pinned prices are operator-set and report
    ``feed_source="env"`` with age 0 — an explicit pin is never "stale".
    """
    try:
        from aitbc.oracles.price_oracle import get_price_oracle

        oracle = get_price_oracle()
        usd_res = await asyncio.to_thread(oracle.get_price, "ETH", "USD")
        eur_res = await asyncio.to_thread(oracle.get_price, "ETH", "EUR")

        if usd_res and eur_res:
            oldest = min(usd_res.timestamp, eur_res.timestamp)
            return {
                "usd": usd_res.price,
                "eur": eur_res.price,
                "feed_age_seconds": max(0.0, time.time() - oldest),
                "feed_source": "oracle",
            }
    # feed failure falls back to the env override
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to fetch ETH prices: %s", e)

    fixed_usd = price_pin_env("ETH_USD_FIXED_PRICE")
    fixed_eur = price_pin_env("ETH_EUR_FIXED_PRICE")
    if fixed_usd is not None and fixed_eur is not None:
        return {
            "usd": fixed_usd,
            "eur": fixed_eur,
            "feed_age_seconds": 0.0,
            "feed_source": "env",
        }
    if fixed_usd is not None or fixed_eur is not None:
        logger.warning("ETH fixed-price pins incomplete — set both ETH_USD_FIXED_PRICE and ETH_EUR_FIXED_PRICE")
    return None


async def get_eth_prices_fresh() -> dict[str, Any] | None:
    """ETH prices only when the feed is younger than BRIDGE_PRICE_MAX_AGE.

    Returns None when prices are unavailable OR the feed is stale — callers
    that must not price off a dead feed (sell quotes, sell releases) use
    this; the returned dict still carries ``feed_age_seconds``.
    """
    meta = await get_eth_prices_meta()
    if meta is None:
        return None
    max_age = _bridge_price_max_age()
    if meta["feed_source"] != "env" and meta["feed_age_seconds"] > max_age:
        logger.warning(
            "ETH price feed stale: age %.0fs > BRIDGE_PRICE_MAX_AGE %.0fs",
            meta["feed_age_seconds"],
            max_age,
        )
        return None
    return meta


async def get_eth_price_usd() -> Decimal | None:
    """
    Fetch current ETH price in USD via the shared price oracle.
    Returns None if no price source is available.
    """
    prices = await get_eth_prices()
    return prices["usd"] if prices else None


async def calculate_ait_amount(
    eth_amount: Decimal,
    eth_price_usd: Decimal | None = None,
    eth_price_eur: Decimal | None = None,
) -> Decimal | None:
    """
    Calculate AIT amount based on ETH deposited.

    Formula: AIT = (ETH * ETH_USD) / AIT_USD

    Prices come through ``get_eth_prices_fresh`` (#3316): a feed older than
    BRIDGE_PRICE_MAX_AGE reads as unavailable, so deposit minting and
    deposit estimates refuse to price off a stale oracle instead of
    accepting the Chainlink-bound 72 h worst case the sell lane rejects.
    """
    if eth_price_usd is None:
        eth_prices = await get_eth_prices_fresh()
        if not eth_prices:
            return None
        eth_price_usd = eth_prices["usd"]
        eth_price_eur = eth_prices["eur"]

    ait_usd = _ait_usd_price(eth_price_usd, eth_price_eur)
    if ait_usd <= 0:
        return None

    return (eth_amount * eth_price_usd) / ait_usd


def _bridge_fee_rate() -> Decimal:
    # A negative rate pays out MORE ETH than the AIT taken in; >= 1 is
    # nonsense config. Both fall back to the default, logged.
    return decimal_env("BRIDGE_FEE_RATE", "0.005", minimum=Decimal("0"), maximum=Decimal("1"))


def _min_withdraw_ait() -> Decimal:
    return decimal_env("MIN_AIT_WITHDRAW", "0.01", minimum=Decimal("0"))


def apply_bridge_fee(gross_ait: Decimal) -> tuple[Decimal, Decimal]:
    """Return (fee_ait, net_ait) after applying the configured bridge fee rate."""
    fee_rate = _bridge_fee_rate()
    fee_ait = (gross_ait * fee_rate).quantize(Decimal("0.000001"))
    net_ait = gross_ait - fee_ait
    return fee_ait, net_ait


async def calculate_eth_amount(
    gross_ait: Decimal,
    eth_price_usd: Decimal | None = None,
    eth_price_eur: Decimal | None = None,
) -> dict[str, Any] | None:
    """
    Calculate the ETH amount for a given AIT withdrawal.

    Returns a dict with fee_ait, net_ait, amount_eth, eth_usd, ait_usd.

    Prices come through ``get_eth_prices_fresh`` (#3316): a feed older than
    BRIDGE_PRICE_MAX_AGE reads as unavailable, so withdrawal releases and
    withdrawal estimates refuse to pay out on a stale oracle — the monitor
    treats ``None`` as transient and retries on the next poll.
    """
    if eth_price_usd is None:
        eth_prices = await get_eth_prices_fresh()
        if not eth_prices:
            return None
        eth_price_usd = eth_prices["usd"]
        eth_price_eur = eth_prices["eur"]

    ait_usd = _ait_usd_price(eth_price_usd, eth_price_eur)
    if ait_usd <= 0 or eth_price_usd <= 0:
        return None

    fee_ait, net_ait = apply_bridge_fee(gross_ait)
    if net_ait <= 0:
        return None

    amount_eth = (net_ait * ait_usd) / eth_price_usd
    return {
        "gross_ait": gross_ait,
        "fee_ait": fee_ait,
        "net_ait": net_ait,
        "amount_eth": amount_eth,
        "eth_usd": eth_price_usd,
        "ait_usd": ait_usd,
    }


async def get_exchange_rate() -> dict[str, Any]:
    """
    Get current ETH-AIT exchange rate information for USD and EUR.
    """
    eth_prices = await get_eth_prices()

    if eth_prices is None:
        return {"success": False, "error": "Failed to fetch ETH prices"}

    eth_usd = eth_prices["usd"]
    eth_eur = eth_prices["eur"]
    ait_usd = _ait_usd_price(eth_usd, eth_eur)
    ait_eur = ait_usd * eth_eur / eth_usd if eth_usd > 0 else Decimal("0")

    return {
        "success": True,
        "eth_usd": eth_usd,
        "eth_eur": eth_eur,
        "ait_usd": ait_usd,
        "ait_eur": ait_eur,
        "eth_ait_rate_usd": eth_usd / ait_usd,
        "eth_ait_rate_eur": eth_eur / ait_eur if ait_eur > 0 else Decimal("0"),
        "timestamp": utc_now_iso(),
    }
