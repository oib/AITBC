"""Mesh price oracle client — the coordinator's ``/v1/oracle/*`` as the single
on-mesh price source (#4937).

When ``AITBC_PRICE_ORACLE_URL`` is set, the bridge price consumers (wallet
deposit estimate + sell quote, exchange order band, bridge-monitor payout)
read ETH/USD, ETH/EUR and AIT/USD from one endpoint instead of each resolving
Chainlink/CoinGecko/env-pins through their own ladder — the divergence that
let an estimate, a sell quote and the monitor payout price the same ETH
inflow ~2.4x apart on the sandbox mesh.

The coordinator feed stays fresh with egress on (its own CoinGecko upstream,
300 s cache); operators pin fixture prices through ``POST /v1/oracle/price``
— manual overrides are served ahead of upstream until their TTL and report
``source="manual"``, which consumers treat as never-stale (the env-pin
contract).

Consumers must treat the snapshot atomically: use the mesh answer only when
EVERY pair they need is present, positive and fresh — a partial mesh answer
must never mix with the local ladder, or the split comes back one pair at a
time.

Env:
  ``AITBC_PRICE_ORACLE_URL``       coordinator-api base URL
                                   (e.g. ``http://127.0.0.1:8203``)
  ``AITBC_PRICE_ORACLE_API_KEY``   credential sent as ``X-Api-Key``; falls
                                   back to ``COORDINATOR_API_KEY`` then
                                   ``AGENT_COORDINATOR_API_KEY``. Must be a
                                   credential the coordinator accepts for
                                   ``/v1/oracle/*`` (AuthLevel.ANY — a
                                   ``MINER_API_KEYS`` entry works).
  ``AITBC_PRICE_ORACLE_CACHE_TTL`` seconds one ``/prices`` snapshot is reused
                                   process-wide (default 30; 0 disables reuse)
"""

from __future__ import annotations

import http.client
import json
import math
import os
import time
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from aitbc import get_logger

logger = get_logger(__name__)

# Expected failure surface: transport (OSError/http.client), payload shape
# (ValueError/KeyError/TypeError/AttributeError), decimal parse
# (InvalidOperation/ArithmeticError). BaseExceptions still propagate.
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    ArithmeticError,
    http.client.HTTPException,
)

_DEFAULT_CACHE_TTL_SECONDS = 30.0
_FETCH_TIMEOUT_SECONDS = 5.0
# Failure warnings throttle to one per window — a down coordinator must not
# flap the journal on every price call.
_WARN_INTERVAL_SECONDS = 60.0

# url -> (monotonic fetch time, {pair: MeshPrice})
_cache: dict[str, tuple[float, dict[str, MeshPrice]]] = {}
_last_warn_at = 0.0


@dataclass(frozen=True)
class MeshPrice:
    """One pair from the coordinator oracle snapshot."""

    pair: str
    price: Decimal
    source: str
    timestamp: float | None  # epoch seconds; None when unparseable

    def age_seconds(self) -> float:
        """Feed age; manual overrides never go stale (env-pin contract)."""
        if self.source == "manual":
            return 0.0
        if self.timestamp is None:
            return math.inf
        return max(0.0, time.time() - self.timestamp)


def oracle_url() -> str | None:
    """Configured coordinator base URL, or None when the mesh source is off."""
    raw = os.getenv("AITBC_PRICE_ORACLE_URL", "").strip()
    return raw.rstrip("/") or None


def api_key() -> str | None:
    """Credential for the oracle endpoint, or None to send the request bare."""
    for env in (
        "AITBC_PRICE_ORACLE_API_KEY",
        "COORDINATOR_API_KEY",
        "AGENT_COORDINATOR_API_KEY",
        "MINER_API_KEY",
    ):
        raw = os.getenv(env, "").strip()
        if raw:
            return raw
    return None


def _cache_ttl_seconds() -> float:
    try:
        value = float(os.getenv("AITBC_PRICE_ORACLE_CACHE_TTL", str(_DEFAULT_CACHE_TTL_SECONDS)))
    except (TypeError, ValueError):
        return _DEFAULT_CACHE_TTL_SECONDS
    if not math.isfinite(value) or value < 0:
        return _DEFAULT_CACHE_TTL_SECONDS
    return value


def _parse_timestamp(raw: Any) -> float | None:
    """ISO-8601 timestamp → epoch seconds; None when absent/unparseable."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _entry_to_mesh_price(pair: str, entry: Any) -> MeshPrice | None:
    """Validate one ``prices`` entry; None when unusable (#3099 rules)."""
    if not isinstance(entry, dict):
        return None
    try:
        price = Decimal(str(entry.get("price")))
    except (TypeError, ValueError, InvalidOperation):
        return None
    if not price.is_finite() or price <= 0:
        return None
    source = entry.get("source")
    return MeshPrice(
        pair=pair,
        price=price,
        source=source if isinstance(source, str) else "",
        timestamp=_parse_timestamp(entry.get("timestamp")),
    )


def _warn_throttled(message: str, *args: Any) -> None:
    global _last_warn_at
    now = time.monotonic()
    if now - _last_warn_at < _WARN_INTERVAL_SECONDS:
        return
    _last_warn_at = now
    logger.warning(message, *args)


def _fetch_prices(url: str, timeout: float) -> dict[str, MeshPrice] | None:
    """One GET /v1/oracle/prices → validated pair map; None on any failure."""
    endpoint = f"{url}/v1/oracle/prices"
    headers = {"User-Agent": "aitbc-mesh-oracle/1.0", "Accept": "application/json"}
    key = api_key()
    if key:
        headers["X-Api-Key"] = key
    try:
        req = urllib.request.Request(endpoint, headers=headers)
        # endpoint is operator-configured (AITBC_PRICE_ORACLE_URL); only the
        # path suffix is fixed — http allowed for in-mesh loopback/LAN URLs.
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            body = json.loads(resp.read())
    except _OPS_ERRORS as e:
        _warn_throttled("Mesh price oracle fetch failed (%s): %s", endpoint, e)
        return None
    prices_raw = body.get("prices") if isinstance(body, dict) else None
    if not isinstance(prices_raw, dict):
        _warn_throttled("Mesh price oracle returned malformed payload (%s)", endpoint)
        return None
    prices: dict[str, MeshPrice] = {}
    for pair, entry in prices_raw.items():
        parsed = _entry_to_mesh_price(str(pair), entry)
        if parsed is not None:
            prices[parsed.pair] = parsed
    return prices


def get_prices(timeout: float = _FETCH_TIMEOUT_SECONDS) -> dict[str, MeshPrice] | None:
    """Snapshot of coordinator oracle prices, or None when unconfigured/down.

    Returns ``{pair: MeshPrice}`` for every usable pair the endpoint served.
    A short process-wide TTL cache keeps one snapshot authoritative across a
    consumer's eth/ait lookups so a run cannot straddle an upstream update.
    """
    url = oracle_url()
    if url is None:
        return None
    ttl = _cache_ttl_seconds()
    now = time.monotonic()
    cached = _cache.get(url)
    if ttl > 0 and cached is not None and now - cached[0] < ttl:
        return cached[1]
    prices = _fetch_prices(url, timeout)
    if prices is None:
        return None
    if ttl > 0:
        _cache[url] = (now, prices)
    return prices


def _reset_cache_for_tests() -> None:
    """Drop the snapshot cache and warning throttle (tests only)."""
    global _last_warn_at
    _cache.clear()
    _last_warn_at = 0.0


__all__ = ["MeshPrice", "api_key", "get_prices", "oracle_url"]
