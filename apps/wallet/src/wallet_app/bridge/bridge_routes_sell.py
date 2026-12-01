"""Sell-quote/lock route helpers, extracted from ``bridge_routes.py`` (#1860).

``_normalize_sell_quote`` / ``_normalize_sell_lock`` shape sell rows for the
sell status/list routes, which stay in ``bridge_routes`` and resolve these
names through its namespace (re-exported below). ``_sell_gate`` and
``_check_sell_quote_rate_limit`` are likewise called by ``bridge_sell_quote``
through ``bridge_routes`` globals, so test monkeypatches on
``wallet_app.bridge.bridge_routes`` keep intercepting them exactly as before.
"""

import logging
import os
from typing import Any

from fastapi import HTTPException
from starlette.requests import Request

from aitbc.rate_limiting import client_ip_for_rate_limit, get_rate_limiter

from wallet_app.utc_time import parse_stored, utc_now

from .bridge_db import (
    _money_str,
    count_open_sell_quotes,
    get_latest_sell_quote_by_shop,
)
from .url_redact import redact_text

# Same logger name as ``wallet_app.bridge.bridge_routes`` so log records —
# and caplog filters on that logger — are unchanged after the move.
logger = logging.getLogger("wallet_app.bridge.bridge_routes")


def _normalize_sell_quote(quote: dict[str, Any]) -> dict[str, Any]:
    return {
        "quote_id": quote.get("id"),
        "shop_ait_address": quote.get("shop_ait_address"),
        "shop_eth_address": quote.get("shop_eth_address"),
        "ait_amount": _money_str(quote.get("ait_amount")),
        "rate": _money_str(quote.get("rate_eth_usd")),
        "fee_ait": _money_str(quote.get("fee_ait")),
        "eth_amount": _money_str(quote.get("eth_amount")),
        "status": quote.get("status"),
        "expires_at": quote.get("expires_at"),
        "created_at": quote.get("created_at"),
    }


# Ordered (substring → code) rules — first match wins, so more specific
# buckets precede the generic ones.
_PUBLIC_ERROR_KEYWORDS = (
    ("fee float deficit", "fee_float"),
    ("sweep fee", "fee_float"),
    ("deadline", "deadline"),
    ("unverifiable", "unverifiable"),
    ("cap", "cap"),
    ("exceeds", "cap"),
    ("stale", "stale_price"),
    ("nonce", "sweep"),
    ("blob", "sweep"),
    ("unlandable", "sweep"),
    ("sweep", "sweep"),
    ("quote", "unmatched"),
    ("orphan", "unmatched"),
    ("match", "unmatched"),
    ("release", "release_failed"),
    ("failed", "release_failed"),
    ("dropped", "release_failed"),
    ("reverted", "release_failed"),
    ("never reached", "release_failed"),
)


def _public_error_code(error: Any) -> str | None:
    """Coarse, non-sensitive error bucket for the unauthenticated status
    route (#3354).

    The ledger ``error`` column carries operator-useful detail — exception
    strings, escrow float balances, ``operator:`` audit notes — none of
    which belongs on a public endpoint. This maps it to a small fixed
    vocabulary; the raw text stays on the admin-keyed surfaces.
    """
    if not error:
        return None
    e = str(error).lower()
    if e.startswith("operator:"):
        return "operator"
    for needle, code in _PUBLIC_ERROR_KEYWORDS:
        if needle in e:
            return code
    return "other"


def _normalize_sell_lock(lock: dict[str, Any], *, public: bool = False) -> dict[str, Any]:
    return {
        "id": lock.get("id"),
        "quote_id": lock.get("quote_id"),
        "ait_tx_hash": lock.get("ait_tx_hash"),
        "shop_ait_address": lock.get("shop_ait_address"),
        "shop_eth_address": lock.get("shop_eth_address"),
        "ait_amount": _money_str(lock.get("amount_ait")),
        "eth_amount": _money_str(lock.get("eth_amount")),
        "requoted": bool(lock.get("requoted")),
        "status": lock.get("status"),
        "eth_tx_hash": lock.get("eth_tx_hash"),
        "settle_tx_hash": lock.get("settle_tx_hash"),
        "refund_tx_hash": lock.get("refund_tx_hash"),
        "locked_height": lock.get("locked_height"),
        # #3354: the public status route gets a coarse bucket, never the
        # raw ledger error; admin-keyed callers keep the detail.
        "error": _public_error_code(lock.get("error")) if public else lock.get("error"),
        "created_at": lock.get("created_at"),
        "released_at": lock.get("released_at"),
        "settled_at": lock.get("settled_at"),
        "refunded_at": lock.get("refunded_at"),
    }


def _sell_gate() -> None:
    """Fail closed: no sell feature when the escrow is unconfigured or the
    monitor loop is proven dead (#3350 — a lane that exited at startup used
    to keep issuing quotes for locks nothing would release or refund).
    ``alive`` is tri-state: None means the loop has never run in this
    process (tests, CLI probes) — unknown is not proven dead, so only an
    explicit False refuses."""
    from .sell_escrow_monitor import sell_config_status, sell_monitor_liveness

    enabled, reason = sell_config_status()
    if not enabled:
        logger.warning("Sell escrow disabled: %s", redact_text(reason))
        raise HTTPException(status_code=503, detail="Sell escrow disabled")
    if sell_monitor_liveness()["alive"] is False:
        logger.warning("Sell escrow monitor is not running — refusing sell quote")
        raise HTTPException(status_code=503, detail="Sell escrow monitor is not running")


def _sell_quote_limits() -> tuple[int, int]:
    """``(max_open, min_interval_seconds)`` from the sell-quote env knobs,
    with the same fallbacks ``_check_sell_quote_rate_limit`` has always
    used. Shared with ``insert_sell_quote_capped`` so the advisory check
    and the atomic insert can never disagree on the limits."""
    try:
        max_open = int(os.getenv("SELL_MAX_OPEN_QUOTES_PER_SHOP", "5"))
    except (TypeError, ValueError):
        max_open = 5
    try:
        min_interval = int(os.getenv("SELL_QUOTE_MIN_INTERVAL_SECONDS", "30"))
    except (TypeError, ValueError):
        min_interval = 30
    return max_open, min_interval


def _check_sell_quote_client_limit(request: Request | None) -> None:
    """Per-caller quote quota keyed on the trusted-proxy-aware client IP
    (#3348).

    The per-shop cap keys on ``ait_address`` — a body field any caller can
    set to a victim's address — so it cannot stop someone filling a
    shop's slots. This second limit binds the *caller*: nginx-fronted
    traffic keys on ``X-Real-IP`` (honoured only from
    ``AITBC_TRUSTED_PROXIES`` peers) and a direct bind keys on the TCP
    peer, so the bucket cannot be minted per-request. ``request=None``
    (direct unit calls) shares the 'unknown' bucket.
    """
    try:
        max_per_client = int(os.getenv("SELL_QUOTE_MAX_PER_CLIENT_HOUR", "30"))
    except (TypeError, ValueError):
        max_per_client = 30
    if max_per_client <= 0:
        return
    limiter = get_rate_limiter(f"sell_quote_client_{max_per_client}", rate=max_per_client, per=3600)
    key = client_ip_for_rate_limit(request) if request is not None else "unknown"
    if not limiter.is_allowed(key):
        raise HTTPException(
            status_code=429,
            detail=f"Too many sell quotes from this client (max {max_per_client}/hour)",
        )


def _check_sell_quote_rate_limit(ait_address: str) -> None:
    """Per-shop limits: open-quote cap and a minimum interval between quotes."""
    max_open, min_interval = _sell_quote_limits()
    if count_open_sell_quotes(ait_address) >= max_open:
        raise HTTPException(
            status_code=429,
            detail=f"Too many open sell quotes for this shop (max {max_open}) — let one expire or lock first",
        )
    latest = get_latest_sell_quote_by_shop(ait_address)
    if latest and latest.get("created_at"):
        try:
            waited = (utc_now() - parse_stored(latest["created_at"])).total_seconds()
        except (TypeError, ValueError):
            waited = min_interval
        if waited < min_interval:
            raise HTTPException(
                status_code=429,
                detail=f"Quote rate limit: wait {int(min_interval - waited) + 1}s between quotes",
            )
