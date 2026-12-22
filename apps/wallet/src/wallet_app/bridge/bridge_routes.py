"""
ETH-AIT Bridge API Routes
REST API endpoints for bridge operations.
"""

import logging
import os
import re
import sqlite3
import time
from datetime import timedelta

from wallet_app.utc_time import utc_now
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any

from aitbc.network import SharedHttpClient
from aitbc.rate_limiting import client_ip_for_rate_limit, rate_limit

logger = logging.getLogger(__name__)


from aitbc.utils import ait_to_units, units_to_ait
from aitbc.utils.chain_id import ChainIdNotConfigured, resolve_chain_id
from aitbc.utils.units import DEFAULT_TX_FEE_AIT, UNITS_PER_AIT
from aitbc.utils.validation import validate_address_strict

# Forward-compatible import used in "/v1/bridge/status"
from fastapi import Body, Depends, HTTPException, Request

import httpx

from wallet_app.deps import require_admin_api_key
from wallet_app.rpc_parse import require_account_nonce

# Expected failure surface for the best-effort fallbacks below: chain RPC
# HTTP I/O (httpx), sqlite bridge-store errors, Decimal/JSON decode, and
# data-shape errors. RuntimeError covers abort-style raises; genuine
# BaseExceptions still propagate (#1862).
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
    sqlite3.Error,
)

from .bridge_db import (
    _ETH_DEPOSIT_STATUSES,
    _WITHDRAWAL_STATUSES,
    _money_str,
    claim_deposit_mint,
    count_withdrawals,
    get_all_deposits,
    get_all_sell_locks,
    get_all_sell_quotes,
    get_all_withdrawals,
    get_deposit_by_id,
    get_deposit_by_tx_hash,
    get_deposits_by_status,
    get_sell_lock_by_ait_tx_hash,
    get_sell_lock_by_id,
    get_sell_lock_by_quote_id,
    get_sell_quote,
    get_withdrawal_by_ait_tx_hash,
    get_withdrawals_by_status,
    insert_sell_quote_capped,
    update_deposit_status,
    update_deposit_tx_hash,
)
from .bridge_monitor import (
    bridge_auto_poll_active,
    poll_once,
    set_bridge_polling_enabled,
)
from .price_api import (
    AIT_REFERENCE_PRICE_EUR,
    calculate_ait_amount,
    calculate_eth_amount,
    decimal_env,
    get_exchange_rate,
)
from .url_redact import redact_text

# Router objects live in bridge_routes_common so the route-section siblings
# (bridge_routes_deposits / _sell / _admin) decorate the same instances
# without a circular import (#1860 band split). APIRouter is re-exported
# through it for the root_router assembly below.
from .bridge_routes_common import bridge_router, exchange_router, price_router

# Pre-split import surface: names the moved sections used to import (or
# re-export) through this module. ``as``-aliases mark them intentional
# re-exports so the F401 ratchet does not strip them.
from datetime import datetime as datetime
from fastapi import APIRouter as APIRouter
from wallet_app.utc_time import parse_stored as parse_stored
from .bridge_db import (
    count_open_sell_quotes as count_open_sell_quotes,
    get_deposits_by_recipient as get_deposits_by_recipient,
    get_latest_sell_quote_by_shop as get_latest_sell_quote_by_shop,
    list_exchange_settlements as list_exchange_settlements,
)

# Backward-compatible name for any in-module references
router = exchange_router


@router.get("/price")
async def get_price() -> dict[str, Any]:
    """
    Get current ETH-AIT exchange rate.
    """
    rate_info = await get_exchange_rate()

    if not rate_info["success"]:
        raise HTTPException(status_code=503, detail=rate_info["error"])

    return {
        "pair": "ETH-AIT",
        "eth_usd": rate_info["eth_usd"],
        "ait_usd": rate_info["ait_usd"],
        "exchange_rate": rate_info["eth_ait_rate_usd"],
        "timestamp": rate_info["timestamp"],
    }


@router.get("/deposits")
def list_deposits(status: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """
    List ETH deposits.

    Query parameters:
    - status: Filter by status (pending, verified, minting, completed, exchange_prepay, exchange_prepay_posting, exchange_credited, rejected, failed)
    - limit: Maximum number of results (default: 50)
    - offset: Pagination offset (default: 0)
    """
    limit = max(0, min(limit, 500))
    if status is not None and status not in _ETH_DEPOSIT_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown deposit status: {status!r} (valid: {', '.join(sorted(_ETH_DEPOSIT_STATUSES))})",
        )
    if status is None:
        deposits = get_all_deposits(limit=limit, offset=offset)
    else:
        deposits = get_deposits_by_status(status, limit=limit, offset=offset)

    return {"deposits": deposits, "count": len(deposits)}


@router.get("/deposits/{deposit_id}")
def get_deposit(deposit_id: str) -> dict[str, Any]:
    """
    Get a specific deposit by ID.
    """
    deposit = get_deposit_by_id(deposit_id)
    if not deposit:
        deposit = get_deposit_by_tx_hash(deposit_id)

    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    return deposit


@router.post("/deposits/{deposit_id}/verify")
def verify_deposit(
    deposit_id: str,
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    """
    Verify a deposit (admin operation).
    """
    deposit = get_deposit_by_id(deposit_id)
    if not deposit:
        deposit = get_deposit_by_tx_hash(deposit_id)

    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    if deposit["status"] != "pending":
        raise HTTPException(status_code=400, detail=f"Deposit already {deposit['status']}")

    success = update_deposit_status(deposit["id"], "verified", expected_statuses={"pending"})

    if not success:
        # CAS lost to a concurrent writer — the row moved on, not a server fault.
        raise HTTPException(status_code=409, detail="Deposit status changed concurrently")

    return {"success": True, "message": "Deposit verified", "deposit_id": deposit["id"]}


# A 'minting' claim older than this is treated as abandoned and may be
# re-claimed (#4407): the claim only needs to outlive the claimant's
# scan+sign+submit window (the dedup scan covers anything submitted
# afterwards), so 15 minutes is generous. The verified-mint drain keeps
# settling claimed rows that did submit.
_MINT_CLAIM_STALE_SECONDS = 900.0


@router.post("/deposits/{deposit_id}/mint-claim")
def claim_deposit_mint_route(
    deposit_id: str,
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    """Claim the deposit's AIT mint for one lane (#4407).

    ``verified → 'minting'`` is the single-writer gate both mint lanes
    (wallet auto-mint, CLI ``mint-ait``) must win before signing — two
    lanes that both saw 'verified' would both pass the chain dedup scan
    and double-pay. A 'minting' row whose claim is older than
    ``_MINT_CLAIM_STALE_SECONDS`` is re-claimable (the previous claimant
    died before submit; anything it did submit is still found by the
    dedup scan's ``deposit_id`` tag). A fresh 'minting' claim loses with
    409 — the other lane owns the mint.
    """
    deposit = get_deposit_by_id(deposit_id)
    if not deposit:
        deposit = get_deposit_by_tx_hash(deposit_id)

    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    if deposit["status"] not in ("verified", "minting"):
        raise HTTPException(
            status_code=400,
            detail=f"Deposit is not mint-claimable (status: {deposit['status']}); expected verified or minting",
        )

    stale_before = (utc_now() - timedelta(seconds=_MINT_CLAIM_STALE_SECONDS)).isoformat()
    if not claim_deposit_mint(deposit["id"], stale_before=stale_before):
        raise HTTPException(status_code=409, detail="Deposit mint already claimed by another lane")

    return {"success": True, "message": "Deposit mint claimed", "deposit_id": deposit["id"], "status": "minting"}


@router.post("/deposits/{deposit_id}/complete")
def complete_deposit(
    deposit_id: str,
    _admin: Annotated[None, Depends(require_admin_api_key)],
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    """
    Mark a deposit as completed after AIT minting (admin operation).

    An optional ``{"tx_hash": "0x…"}`` body records the AIT transfer hash on
    the row (#2550) — the CLI has always sent it and the endpoint used to
    drop it, leaving ``ait_tx_hash`` NULL forever.
    """
    deposit = get_deposit_by_id(deposit_id)
    if not deposit:
        deposit = get_deposit_by_tx_hash(deposit_id)

    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    if deposit["status"] == "completed":
        # Idempotent: the verified-mint drain can settle a claimed row
        # before the claimant's own /complete lands (#4407) — the mint is
        # done either way, so a second complete is a no-op success.
        return {"success": True, "message": "Deposit already completed", "deposit_id": deposit["id"]}

    if deposit["status"] not in ("verified", "minting"):
        raise HTTPException(status_code=400, detail="Deposit must be verified or minting first")

    tx_hash = (body or {}).get("tx_hash")
    if tx_hash is not None:
        tx_hash = str(tx_hash).strip()
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
            raise HTTPException(status_code=400, detail="tx_hash must be a 0x-prefixed 32-byte hex hash")
        # Record the hash while the row is still mintable: a crash between
        # this write and the status flip below leaves a resumable row
        # that already names its payment.
        update_deposit_tx_hash(deposit["id"], tx_hash, expected_statuses={"verified", "minting"})

    success = update_deposit_status(deposit["id"], "completed", expected_statuses={"verified", "minting"})

    if not success:
        # CAS lost to a concurrent writer — the row moved on, not a server fault.
        raise HTTPException(status_code=409, detail="Deposit status changed concurrently")

    return {"success": True, "message": "Deposit completed", "deposit_id": deposit["id"]}


@router.post("/deposits/{deposit_id}/tx-hash")
def record_deposit_tx_hash(
    deposit_id: str,
    _admin: Annotated[None, Depends(require_admin_api_key)],
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    """Record the AIT transfer hash while the mint is still in flight.

    The CLI's manual ``mint-ait`` lane used to write ``ait_tx_hash`` only
    at ``/complete`` — a crash between submit and complete left a verified
    row naming no payment, and the resume had to re-derive the hash from
    chain history (#4215). This endpoint records it as soon as the
    transfer is admitted; ``/complete`` still re-records the same value
    and flips the status.
    """
    deposit = get_deposit_by_id(deposit_id)
    if not deposit:
        deposit = get_deposit_by_tx_hash(deposit_id)

    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    if deposit["status"] not in ("verified", "minting"):
        raise HTTPException(
            status_code=400,
            detail=f"Deposit must be verified or minting before its mint hash is recorded (status: {deposit['status']})",
        )

    tx_hash = str((body or {}).get("tx_hash") or "").strip()
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
        raise HTTPException(status_code=400, detail="tx_hash must be a 0x-prefixed 32-byte hex hash")

    if not update_deposit_tx_hash(deposit["id"], tx_hash, expected_statuses={"verified", "minting"}):
        # CAS lost to a concurrent writer — the row moved on, not a server fault.
        raise HTTPException(status_code=409, detail="Deposit status changed concurrently")

    return {"success": True, "message": "Mint tx hash recorded", "deposit_id": deposit["id"]}


@router.get("/calculate")
async def calculate_exchange(eth_amount: Decimal) -> dict[str, Any]:
    """
    Calculate AIT amount for a given ETH amount.

    Query parameters:
    - eth_amount: Amount of ETH to convert
    """
    if eth_amount <= 0:
        raise HTTPException(status_code=400, detail="ETH amount must be positive")

    ait_amount = await calculate_ait_amount(eth_amount)

    if ait_amount is None:
        raise HTTPException(status_code=503, detail="Failed to calculate exchange rate")

    return {"eth_amount": eth_amount, "ait_amount": ait_amount, "exchange_rate": ait_amount / eth_amount}


@router.get("/history")
async def get_price_history() -> dict[str, Any]:
    """Get current exchange rates.

    The all-time averages branch is gone (#3317): ``price_history`` never
    had a writer, the averages it served were fabricated constants
    (``ait_usd: 1.0`` against the €0.25 reference model), its EUR maths
    multiplied a float by a Decimal, and a failed fetch answered 200 with
    ``success: false``. Rate-fetch failure is now a 502.
    """
    from .price_api import get_exchange_rate

    current_rates = await get_exchange_rate()

    if not current_rates["success"]:
        raise HTTPException(status_code=502, detail="Failed to fetch exchange rates")

    return {
        "success": True,
        "current": current_rates,
        "timestamp": current_rates["timestamp"],
    }


def _public_rpc_url() -> str:
    """Return the configured ETH RPC URL reduced to its origin.

    Status endpoints are public. Provider URLs may embed API keys in the
    path (Infura /v3/<key>), query string, or userinfo — echo only
    scheme://host[:port], never the full URL.
    """
    from urllib.parse import urlsplit

    raw = os.getenv("ETH_RPC_URL", "")
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return ""
    if not parts.hostname:
        return ""
    return f"{parts.scheme}://{parts.hostname}{port}"


@router.get("/status")
def get_bridge_status() -> dict[str, Any]:
    """
    Get bridge service status.
    """
    import os

    return {
        "enabled": os.getenv("BRIDGE_ENABLED", "false").lower() == "true",
        "wallet_address": os.getenv("ETH_WALLET_ADDRESS", ""),
        "rpc_url": _public_rpc_url(),
        "poll_interval": int(os.getenv("BRIDGE_POLL_INTERVAL", "30")),
        "auto_poll": bridge_auto_poll_active(),
    }


def _withdraw_lane_enabled() -> bool:
    """The withdraw lane's live enablement — the same conjunction the
    monitor polls on (BRIDGE_ENABLED and BRIDGE_WITHDRAW_ENABLED, #3339).
    Read per request, not cached at import: the routes process shares its
    env with the service, and tests flip the flags per case."""
    bridge_on = os.getenv("BRIDGE_ENABLED", "false").lower() == "true"
    withdraw_on = os.getenv("BRIDGE_WITHDRAW_ENABLED", "false").lower() in ("1", "true", "yes")
    return bridge_on and withdraw_on


def _require_withdraw_lane() -> None:
    """#5010: refuse every withdraw write path while the lane is off.

    The monitor answers "bridge/withdraw not enabled" and neither records
    nor services rows in that posture — so an accepted submission burns the
    user's AIT on chain with no payout and no ledger row. The routes must
    fail closed before any validation, rate lookup, or chain relay."""
    if not _withdraw_lane_enabled():
        raise HTTPException(status_code=503, detail="Bridge withdrawals are disabled")


@bridge_router.get("/status")
def get_bridge_v1_status() -> dict[str, Any]:
    """Get bridge service status."""
    import os

    enabled = os.getenv("BRIDGE_ENABLED", "false").lower() == "true"
    return {
        "status": "ready",
        "message": ("Bridge deposits are enabled." if enabled else "Bridge deposits are disabled (BRIDGE_ENABLED=false)."),
        "deposit_address": os.getenv("ETH_WALLET_ADDRESS", ""),
        "enabled": enabled,
        # #5010: the withdraw lane's state is part of the service posture —
        # a client can now tell its burn would be refused before trying.
        "withdraw_enabled": _withdraw_lane_enabled(),
        "network": os.getenv("ETH_NETWORK", "sepolia"),
        "rpc_url": _public_rpc_url(),
        "poll_interval": int(os.getenv("BRIDGE_POLL_INTERVAL", "30")),
        "auto_poll": bridge_auto_poll_active(),
        "fee_rate": float(decimal_env("BRIDGE_FEE_RATE", "0.005", minimum=Decimal("0"), maximum=Decimal("1"))),
        "min_deposit": os.getenv("MIN_ETH_DEPOSIT", "0.001"),
    }


_BRIDGE_KICK_FILE = Path(os.getenv("BRIDGE_KICK_FILE", "/var/lib/aitbc/bridge_poll_kick"))
_KICK_COOLDOWN_SECONDS = 30.0
_kick_last_by_ip: dict[str, float] = {}


def _kick_bridge_poll() -> None:
    """Signal the standalone bridge monitor to run a poll burst.

    The monitor watches this file's mtime and, on a fresh touch, polls ETH
    ~3 times over the next 60 seconds. Best-effort: a missing/unwritable
    file must never break the API surface that calls it.
    """
    try:
        _BRIDGE_KICK_FILE.touch(exist_ok=True)
        os.utime(_BRIDGE_KICK_FILE, None)
    except OSError as exc:
        logger.warning("Could not touch bridge kick file %s: %s", _BRIDGE_KICK_FILE, exc)


def _kick_for_ip(ip: str) -> dict[str, Any]:
    """Rate-limit a poll kick per client IP — shared by /poll-request and the
    deposit estimate's demand signal (#1079). Prunes the map so one /64 cannot
    grow it without bound."""
    now = time.monotonic()
    for stale_ip in [k for k, ts in _kick_last_by_ip.items() if now - ts >= _KICK_COOLDOWN_SECONDS]:
        del _kick_last_by_ip[stale_ip]
    elapsed = now - _kick_last_by_ip.get(ip, 0.0)
    if elapsed < _KICK_COOLDOWN_SECONDS:
        return {"kicked": False, "retry_after_seconds": int(_KICK_COOLDOWN_SECONDS - elapsed)}
    _kick_last_by_ip[ip] = now
    _kick_bridge_poll()
    return {"kicked": True, "burst_window_seconds": 60, "polls": 3}


@bridge_router.post("/poll-request")
def bridge_request_poll(request: Request) -> dict[str, Any]:
    """Public kick: ask the bridge monitor to poll ETH now.

    Lets the website's "Check Status" button drive the deposit poller on
    demand — the monitor runs a ~3-poll burst over 60s rather than this
    request blocking. Rate-limited per client IP; unlike POST /poll (the
    in-wallet scanner, admin-only) this triggers the crediting monitor.
    """
    ip = client_ip_for_rate_limit(request)
    return _kick_for_ip(ip)


@bridge_router.post("/poll")
async def trigger_bridge_poll(
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    """Manually trigger one bridge poll cycle (admin operation)."""
    result = await poll_once()
    if result.get("skipped"):
        logger.warning("Bridge poll skipped: %s", redact_text(str(result.get("reason", "unknown"))))
        raise HTTPException(
            status_code=503,
            detail="Bridge poll skipped",
        )
    return {
        "success": True,
        "message": "Bridge poll completed",
        "scanned": result.get("scanned", 0),
        "recorded": result.get("recorded", 0),
        "address": result.get("address", ""),
    }


@bridge_router.post("/polling")
def set_bridge_polling(
    body: dict[str, Any],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    """Enable or disable the automatic bridge polling loops (admin operation)."""
    # #3362: one switch for every auto-poll lane — deposits, sell escrow,
    # and exchange settlement — so an operator pause actually stops the
    # money-moving lanes too, not just the deposit scanner.
    # Strict boolean parse (#3321): bool("false") is True — a string
    # "false" used to ENABLE polling. Accept real booleans and the
    # unambiguous string forms; reject everything else.
    raw = body.get("enabled", True)
    if isinstance(raw, bool):
        enabled = raw
    elif isinstance(raw, str) and raw.strip().lower() in {"true", "1", "yes"}:
        enabled = True
    elif isinstance(raw, str) and raw.strip().lower() in {"false", "0", "no"}:
        enabled = False
    else:
        raise HTTPException(status_code=422, detail="enabled must be a boolean")
    set_bridge_polling_enabled(enabled)
    from .exchange_settlement_monitor import set_exchange_polling_enabled
    from .sell_escrow_monitor import set_sell_polling_enabled

    set_sell_polling_enabled(enabled)
    set_exchange_polling_enabled(enabled)
    return {
        "success": True,
        "message": f"Bridge auto-poll {'enabled' if enabled else 'disabled'}",
        "auto_poll": bridge_auto_poll_active(),
    }


@bridge_router.get("/price")
async def get_bridge_price() -> dict[str, Any]:
    """Get bridge exchange price."""
    rate_info = await get_exchange_rate()
    if not rate_info["success"]:
        raise HTTPException(status_code=503, detail=rate_info["error"])
    return {
        "eth_usd": rate_info["eth_usd"],
        "ait_usd": rate_info["ait_usd"],
        "eth_eur": rate_info.get("eth_eur"),
        "ait_eur": rate_info.get("ait_eur"),
        "exchange_rate": rate_info["eth_ait_rate_usd"],
        "timestamp": rate_info["timestamp"],
    }


# Largest body amount the bridge will price: 1e18 units is already orders of
# magnitude above any real ETH/AIT quantity, and anything bigger crashes
# Decimal quantize() (context precision 28) downstream — a client-triggerable
# 500 (#3318).
_MAX_REASONABLE_AMOUNT = Decimal("1000000000000000000")


def _positive_decimal_field(body: dict[str, Any], field: str) -> Decimal:
    """Parse a required positive finite Decimal from a JSON body (#3318).

    ``Decimal(str(...))`` accepts "NaN"/"sNaN"/"Infinity" — and arbitrarily
    huge finite values — which then crash ``<=`` comparisons and
    ``quantize()`` downstream. Reject anything non-finite, non-positive or
    absurd here with a 400.
    """
    try:
        value = Decimal(str(body.get(field, 0)))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"{field} must be a number") from exc
    if not value.is_finite():
        raise HTTPException(status_code=400, detail=f"{field} must be a finite number")
    if value <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be positive")
    if value >= _MAX_REASONABLE_AMOUNT:
        raise HTTPException(status_code=400, detail=f"{field} is unreasonably large")
    return value


@bridge_router.post("/deposit")
async def bridge_deposit(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Calculate bridge deposit instructions and estimate."""
    eth_amount = _positive_decimal_field(body, "eth_amount")

    ait_address = body.get("ait_address") or ""
    if not ait_address:
        raise HTTPException(status_code=400, detail="ait_address is required")
    try:
        ait_address = validate_address_strict(ait_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ait_address: {exc}") from exc

    import os

    bridge_eth_address = os.getenv("ETH_WALLET_ADDRESS", "")
    if not bridge_eth_address:
        raise HTTPException(status_code=503, detail="Bridge ETH address not configured")

    min_deposit = decimal_env("MIN_ETH_DEPOSIT", "0.001", minimum=Decimal("0"))
    if eth_amount < min_deposit:
        raise HTTPException(status_code=400, detail=f"Minimum deposit is {min_deposit} ETH")

    ait_amount = await calculate_ait_amount(eth_amount)
    if ait_amount is None:
        raise HTTPException(status_code=503, detail="Failed to calculate AIT amount")

    rate_info = await get_exchange_rate()
    eth_usd_price = str(rate_info["eth_usd"]) if rate_info.get("success") else None
    ait_usd_price = str(rate_info["ait_usd"]) if rate_info.get("success") else None

    transaction_data_hex = "0x" + ait_address.encode("utf-8").hex()

    # Strongest demand signal there is: someone just asked where to send ETH.
    # The kick still goes through the per-IP cooldown (#1079) — an estimate
    # call cannot bypass /poll-request's rate limit.
    _kick_for_ip(client_ip_for_rate_limit(request))

    return {
        "status": "ready",
        "message": "Send ETH to the bridge address with your AIT address in transaction data",
        "instructions": {
            "send_eth_to": bridge_eth_address,
            "network": os.getenv("ETH_NETWORK", "sepolia"),
            "amount_eth": _money_str(eth_amount),
            "transaction_data": ait_address,
            "transaction_data_hex": transaction_data_hex,
            "min_deposit": _money_str(min_deposit),
        },
        "estimate": {
            "eth_amount": _money_str(eth_amount),
            "estimated_ait_amount": _money_str(round(ait_amount, 6)),
            "eth_usd_price": _money_str(eth_usd_price),
            "ait_usd_price": _money_str(ait_usd_price),
            "ait_recipient": ait_address,
        },
    }


# Deposit read routes + normalizers moved to bridge_routes_deposits.py
# (#1860 band split). Imported at the position the section used to occupy
# so bridge_router registration order — and the OpenAPI path order built
# from it — is unchanged; the names are re-exported for the
# wallet_app.bridge.bridge_routes import surface.
from .bridge_routes_deposits import (
    _normalize_deposit as _normalize_deposit,
    _normalize_deposits as _normalize_deposits,
    bridge_deposits_by_recipient as bridge_deposits_by_recipient,
    bridge_get_deposit as bridge_get_deposit,
    bridge_list_deposits as bridge_list_deposits,
)


@bridge_router.get("/estimate")
async def bridge_estimate(eth_amount: Decimal, ait_address: str) -> dict[str, Any]:
    """Estimate AIT for a given ETH amount."""
    if eth_amount <= 0:
        raise HTTPException(status_code=400, detail="eth_amount must be positive")
    if not ait_address:
        raise HTTPException(status_code=400, detail="ait_address is required")
    try:
        ait_address = validate_address_strict(ait_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ait_address: {exc}") from exc

    ait_amount = await calculate_ait_amount(eth_amount)
    if ait_amount is None:
        raise HTTPException(status_code=503, detail="Failed to calculate AIT amount")

    return {
        "eth_amount": _money_str(eth_amount),
        "ait_amount": _money_str(ait_amount),
        "ait_recipient": ait_address,
    }


@price_router.get("/exchange/price.json")
async def exchange_price_json() -> dict[str, Any]:
    """Price ticker JSON used by the website."""
    rate_info = await get_exchange_rate()
    if not rate_info["success"]:
        # #3318: a ticker endpoint answering 200 {"error": ...} hides an
        # outage from monitors — surface it as a real error status.
        raise HTTPException(status_code=503, detail=rate_info.get("error", "Price unavailable"))
    return {
        "price_usd": str(rate_info["ait_usd"]),
        "price_eur": str(rate_info.get("ait_eur") or AIT_REFERENCE_PRICE_EUR),
        "price_eth": str(rate_info.get("eth_ait_rate_usd") and 1 / rate_info["eth_ait_rate_usd"] or 0),
        "eth_eur": str(rate_info.get("eth_eur", "0")),
        "currency": "USD",
        "timestamp": rate_info["timestamp"],
        "source": "derived",
    }


def _withdraw_max_eth_per_tx() -> Decimal:
    """#4234: the withdraw lane's per-transaction ETH payout cap.

    Same env/default the release gate enforces
    (``bridge_withdraw_monitor.WITHDRAW_MAX_ETH_PER_TX``) — quoted here so
    estimate/build can refuse an amount that could only ever park
    'insufficient_reserve' forever. #4232 moves the caps into the
    validated withdraw_env path; this read migrates with it.
    """
    return decimal_env("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "0.05", minimum=Decimal("0"))


def _reject_over_per_tx_cap(amount_eth: Decimal) -> None:
    cap = _withdraw_max_eth_per_tx()
    if amount_eth > cap:
        raise HTTPException(
            status_code=400,
            detail=f"Quote exceeds per-transaction cap ({_money_str(cap)} ETH) — split the withdrawal",
        )


@bridge_router.post("/withdraw/estimate")
async def bridge_withdraw_estimate(body: dict[str, Any]) -> dict[str, Any]:
    """Estimate the ETH amount for a given AIT withdrawal."""
    _require_withdraw_lane()
    ait_amount = _positive_decimal_field(body, "ait_amount")

    eth_address = body.get("eth_address") or ""
    if not eth_address:
        raise HTTPException(status_code=400, detail="eth_address is required")
    try:
        eth_address = validate_address_strict(eth_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid eth_address: {exc}") from exc

    min_withdraw = decimal_env("MIN_AIT_WITHDRAW", "0.01", minimum=Decimal("0"))
    if ait_amount < min_withdraw:
        raise HTTPException(status_code=400, detail=f"Minimum withdrawal is {min_withdraw} AIT")

    estimate = await calculate_eth_amount(ait_amount)
    if not estimate:
        raise HTTPException(status_code=503, detail="Failed to calculate ETH amount")

    # #4234: an over-per-tx quote can never release — the amount is fixed
    # and the cap never recovers — so refuse it here instead of ledgering
    # a withdrawal that parks 'insufficient_reserve' forever.
    _reject_over_per_tx_cap(estimate["amount_eth"])

    return {
        "status": "ready",
        "ait_amount": _money_str(ait_amount),
        "eth_address": eth_address,
        "fee_ait": _money_str(estimate["fee_ait"]),
        "net_ait": _money_str(estimate["net_ait"]),
        "eth_amount": _money_str(estimate["amount_eth"].quantize(Decimal("0.00000001"))),
        "eth_usd_price": _money_str(estimate["eth_usd"]),
        "ait_usd_price": _money_str(estimate["ait_usd"]),
    }


def _configured_chain_id() -> str:
    """Resolve the service chain id, surfacing misconfiguration as a 503."""
    try:
        return resolve_chain_id()
    except ChainIdNotConfigured as exc:
        raise HTTPException(status_code=503, detail="Chain id is not configured") from exc


async def _resolve_withdraw_nonce(from_address: str, blockchain_rpc_url: str) -> int:
    """Fetch the account nonce for an unsigned BRIDGE_WITHDRAW (#3318).

    Upstream status maps through — an unknown from_address is a client
    error (404), upstream 5xx is our bad gateway (502), timeouts 504 — and
    the internal RPC URL never reaches the client.
    """
    try:
        account_resp = await SharedHttpClient.get(f"{blockchain_rpc_url}/rpc/account/{from_address}", timeout=10.0)
        account_resp.raise_for_status()
        account_data = account_resp.json()
        # #3044: a malformed 200 must not fabricate nonce 0 into the unsigned
        # BRIDGE_WITHDRAW the caller is about to sign — require_account_nonce
        # raises → the except below answers 503, fail closed.
        return require_account_nonce(account_data, context=from_address)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=404, detail="Unknown from_address") from exc
        raise HTTPException(status_code=502, detail="Blockchain RPC error") from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Blockchain RPC timed out") from exc
    except httpx.TransportError as exc:
        raise HTTPException(status_code=502, detail="Blockchain RPC unreachable") from exc
    except _OPS_ERRORS as exc:
        logger.exception("Failed to resolve account nonce for %s", from_address)
        raise HTTPException(status_code=503, detail="Failed to build transaction") from exc


@bridge_router.post("/withdraw/build")
async def bridge_withdraw_build(body: dict[str, Any]) -> dict[str, Any]:
    """Build an unsigned BRIDGE_WITHDRAW transaction for the caller to sign."""
    _require_withdraw_lane()
    ait_amount = _positive_decimal_field(body, "ait_amount")

    eth_address = body.get("eth_address") or ""
    if not eth_address:
        raise HTTPException(status_code=400, detail="eth_address is required")
    try:
        eth_address = validate_address_strict(eth_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid eth_address: {exc}") from exc

    from_address = body.get("from_address") or ""
    if not from_address:
        raise HTTPException(status_code=400, detail="from_address is required")
    try:
        from_address = validate_address_strict(from_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid from_address: {exc}") from exc

    min_withdraw = decimal_env("MIN_AIT_WITHDRAW", "0.01", minimum=Decimal("0"))
    if ait_amount < min_withdraw:
        raise HTTPException(status_code=400, detail=f"Minimum withdrawal is {min_withdraw} AIT")

    estimate = await calculate_eth_amount(ait_amount)
    if not estimate:
        raise HTTPException(status_code=503, detail="Failed to calculate ETH amount")

    # #4234: same per-tx cap as /withdraw/estimate — an unsigned tx built
    # for an over-cap amount could only ever park 'insufficient_reserve'.
    _reject_over_per_tx_cap(estimate["amount_eth"])

    blockchain_rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
    chain_id = _configured_chain_id()

    nonce = await _resolve_withdraw_nonce(from_address, blockchain_rpc_url)

    fee_ait = Decimal("0.01")
    amount_units = ait_to_units(ait_amount)
    fee_units = ait_to_units(fee_ait)

    unsigned_tx = {
        "type": "BRIDGE_WITHDRAW",
        "chain_id": chain_id,
        "from": from_address,
        "to": "0x0000000000000000000000000000000000000000",
        "amount": amount_units,
        "fee": fee_units,
        "nonce": nonce,
        "payload": {"eth_address": eth_address, "amount": amount_units},
    }

    return {
        "status": "ready",
        "message": "Sign this transaction and submit it via /v1/bridge/withdraw/submit",
        "instructions": {
            # #3318: the internal RPC URL stays server-side; the public relay
            # route is the submit target clients should use.
            "submit_to": "/v1/bridge/withdraw/submit",
            "method": "POST",
            "body": unsigned_tx,
        },
        "estimate": {
            "ait_amount": _money_str(ait_amount),
            "fee_ait": _money_str(estimate["fee_ait"]),
            "net_ait": _money_str(estimate["net_ait"]),
            "eth_amount": _money_str(estimate["amount_eth"].quantize(Decimal("0.00000001"))),
            "eth_address": eth_address,
        },
    }


@bridge_router.post("/withdraw/submit")
@rate_limit(rate=10, per=60)
async def bridge_withdraw_submit(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Relay a signed BRIDGE_WITHDRAW transaction to the AITBC blockchain."""
    _require_withdraw_lane()
    signed_tx = body.get("signed_tx")
    if not signed_tx or not isinstance(signed_tx, dict):
        raise HTTPException(status_code=400, detail="signed_tx is required")
    if signed_tx.get("type") != "BRIDGE_WITHDRAW":
        raise HTTPException(status_code=400, detail="signed_tx must be a BRIDGE_WITHDRAW transaction")

    blockchain_rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(f"{blockchain_rpc_url}/rpc/transaction", json=signed_tx)
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        # #3318: upstream 4xx means the signed tx itself was refused (client
        # error); upstream 5xx is our bad gateway. The RPC error text — which
        # embeds the internal URL — never reaches the client.
        if exc.response.status_code < 500:
            raise HTTPException(status_code=400, detail="Blockchain rejected the transaction") from exc
        raise HTTPException(status_code=502, detail="Blockchain RPC error") from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Blockchain RPC timed out") from exc
    except httpx.TransportError as exc:
        raise HTTPException(status_code=502, detail="Blockchain RPC unreachable") from exc
    except _OPS_ERRORS as exc:
        raise HTTPException(status_code=502, detail="Blockchain RPC returned an unreadable response") from exc

    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="Blockchain RPC returned an unreadable response")
    tx_hash = result.get("transaction_hash") or result.get("tx_hash") or ""
    if not tx_hash:
        # #3318: 'submitted' with no hash is a lie — the relay cannot name
        # what it submitted, so treat the upstream contract violation as a
        # bad gateway rather than reporting success.
        raise HTTPException(status_code=502, detail="Blockchain RPC returned no transaction hash")
    return {
        "status": "submitted",
        "ait_tx_hash": tx_hash,
        "message": "Withdrawal submitted. Monitor status with /v1/bridge/withdraw/{ait_tx_hash}",
    }


@bridge_router.get("/withdraw/{ait_tx_hash}")
async def bridge_get_withdraw(ait_tx_hash: str) -> dict[str, Any]:
    """Get the status of an AIT->ETH withdrawal."""
    withdrawal = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if withdrawal:
        return _normalize_withdrawal(withdrawal)

    # Fallback: query the chain if the monitor has not processed it yet.
    blockchain_rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{blockchain_rpc_url}/rpc/transaction/{ait_tx_hash}")
            response.raise_for_status()
            tx = response.json()
            if tx and tx.get("type") == "BRIDGE_WITHDRAW":
                return {
                    "ait_tx_hash": ait_tx_hash,
                    "status": tx.get("status", "pending"),
                    "eth_address": (tx.get("payload") or {}).get("eth_address", ""),
                    "amount_ait": _money_str(units_to_ait(tx.get("value", 0))),
                    "eth_tx_hash": None,
                    "refund_tx_hash": None,
                    "monitor_status": "waiting",
                }
    except _OPS_ERRORS:
        logger.debug("On-chain withdrawal lookup failed for %s", ait_tx_hash, exc_info=True)

    raise HTTPException(status_code=404, detail="Withdrawal not found")


@bridge_router.get("/withdrawals")
def bridge_list_withdrawals(status: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """List AIT->ETH withdrawals."""
    limit = max(0, min(limit, 500))
    if status is not None and status not in _WITHDRAWAL_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown withdrawal status: {status!r} (valid: {', '.join(sorted(_WITHDRAWAL_STATUSES))})",
        )
    if status is None:
        withdrawals = get_all_withdrawals(limit=limit, offset=offset)
    else:
        withdrawals = get_withdrawals_by_status(status, limit=limit, offset=offset)
    return {
        "withdrawals": [_normalize_withdrawal(w) for w in withdrawals],
        "count": len(withdrawals),
        "total": count_withdrawals(status),
        "limit": limit,
        "offset": offset,
    }


def _normalize_withdrawal(withdrawal: dict[str, Any]) -> dict[str, Any]:
    """Normalize a bridge DB withdrawal to the shape the website expects."""
    return {
        "id": withdrawal.get("id"),
        "ait_tx_hash": withdrawal.get("ait_tx_hash"),
        "from_address": withdrawal.get("from_address"),
        "eth_address": withdrawal.get("eth_address"),
        "ait_amount": _money_str(withdrawal.get("amount_ait")),
        "fee_ait": _money_str(withdrawal.get("fee_ait")),
        "net_ait": _money_str(withdrawal.get("net_ait")),
        "eth_amount": _money_str(withdrawal.get("amount_eth")),
        "status": withdrawal.get("status"),
        "eth_tx_hash": withdrawal.get("eth_tx_hash"),
        "refund_tx_hash": withdrawal.get("refund_tx_hash"),
        "error": withdrawal.get("error"),
        "created_at": withdrawal.get("created_at"),
        "completed_at": withdrawal.get("completed_at") or withdrawal.get("refunded_at"),
    }


# Sell normalizers + gates moved to bridge_routes_sell.py (#1860 band
# split). Re-exported here: bridge_sell_quote/status/list resolve these
# names through this module's globals, so monkeypatches on
# wallet_app.bridge.bridge_routes keep intercepting them.
from .bridge_routes_sell import (
    _check_sell_quote_client_limit,
    _check_sell_quote_rate_limit,
    _normalize_sell_lock,
    _normalize_sell_quote,
    _sell_gate,
    _sell_quote_limits,
)


def _validate_sell_quote_params(body: dict[str, Any]) -> tuple[Decimal, str, str]:
    """Validate the sell-quote body; returns (ait_amount, eth_address, ait_address)."""
    ait_amount = _positive_decimal_field(body, "ait_amount")

    min_sell = decimal_env("MIN_AIT_WITHDRAW", "0.01", minimum=Decimal("0"))
    # #3356: a sale at/below the refund sweep fee can never be refunded —
    # _refund_lock parks it 'below_fee' with the AIT stranded in escrow.
    # The minimum sell must sit strictly above the fee (one chain unit of
    # headroom), whichever is larger.
    fee_floor = Decimal(str(DEFAULT_TX_FEE_AIT)) + Decimal(1) / Decimal(UNITS_PER_AIT)
    min_sell = max(min_sell, fee_floor)
    if ait_amount < min_sell:
        raise HTTPException(status_code=400, detail=f"Minimum sell is {min_sell:.8f} AIT")

    eth_address = body.get("eth_address") or ""
    if not eth_address:
        raise HTTPException(status_code=400, detail="eth_address is required")
    try:
        eth_address = validate_address_strict(eth_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid eth_address: {exc}") from exc

    ait_address = body.get("ait_address") or ""
    if not ait_address:
        raise HTTPException(status_code=400, detail="ait_address is required")
    try:
        ait_address = validate_address_strict(ait_address)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ait_address: {exc}") from exc

    return ait_amount, eth_address, ait_address


@bridge_router.post("/sell/quote")
async def bridge_sell_quote(
    body: dict[str, Any],
    request: Request,
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    """Issue a quote for selling AIT for ETH via the hub escrow."""
    _sell_gate()
    ait_amount, eth_address, ait_address = _validate_sell_quote_params(body)

    from .sell_escrow_monitor import _sell_config, compute_sell_quote

    try:
        cfg = _sell_config()
    except ValueError as exc:
        logger.warning("Sell escrow disabled: %s", redact_text(str(exc)))
        raise HTTPException(status_code=503, detail="Sell escrow disabled") from exc

    # #3348: the caller-keyed quota runs before the shop-keyed checks —
    # ait_address is a body field anyone can set to a victim's address.
    _check_sell_quote_client_limit(request)
    _check_sell_quote_rate_limit(ait_address)

    computed = await compute_sell_quote(ait_amount)
    if computed is None:
        raise HTTPException(status_code=503, detail="Price feed unavailable or stale")

    if computed["eth_amount"] > cfg.max_eth_per_tx:
        raise HTTPException(
            status_code=400,
            detail=f"Quote exceeds per-transaction cap ({_money_str(cfg.max_eth_per_tx)} ETH)",
        )

    expires_at = (utc_now() + timedelta(seconds=cfg.quote_expiry_seconds)).isoformat()
    max_open, min_interval = _sell_quote_limits()

    # #3348: cap check + INSERT in one IMMEDIATE transaction — a concurrent
    # burst cannot overshoot the per-shop open-quote cap between the
    # advisory check above and this write.
    quote_id, reject = insert_sell_quote_capped(
        shop_ait_address=ait_address,
        shop_eth_address=eth_address,
        ait_amount=ait_amount,
        rate_eth_usd=computed["rate_eth_usd"],
        ait_usd=computed["ait_usd"],
        fee_ait=computed["fee_ait"],
        eth_amount=computed["eth_amount"],
        expires_at=expires_at,
        feed_age_seconds=computed["feed_age_seconds"],
        max_open=max_open,
        min_interval_seconds=min_interval,
    )
    if reject == "open_cap":
        raise HTTPException(
            status_code=429,
            detail=f"Too many open sell quotes for this shop (max {max_open}) — let one expire or lock first",
        )
    if reject == "interval":
        raise HTTPException(
            status_code=429,
            detail=f"Quote rate limit: wait {min_interval}s between quotes",
        )
    if quote_id is None:
        raise HTTPException(status_code=409, detail="Sell quote insert rejected")

    return {
        "quote_id": quote_id,
        "rate": _money_str(computed["rate_eth_usd"]),
        "fee_ait": _money_str(computed["fee_ait"]),
        "eth_amount": _money_str(computed["eth_amount"].quantize(Decimal("0.00000001"))),
        "expires_at": expires_at,
        "escrow_address": cfg.escrow_address,
        "status": "quoted",
    }


@bridge_router.get("/sell/status/{identifier}")
def bridge_sell_status(identifier: str) -> dict[str, Any]:
    """Sell status by quote id, lock id, or lock transaction hash."""
    quote = get_sell_quote(identifier)
    if quote:
        # The escrow address is env-config, not a quote column — the lock CLI
        # needs it to build the lock TRANSFER. #3361: scope to the quote's
        # shop — quote ids are listable, so an unfiltered earliest-created
        # lookup can surface a stranger's orphan lock naming the same quote.
        lock = get_sell_lock_by_quote_id(identifier, shop_ait_address=quote.get("shop_ait_address"))
        return {
            "kind": "quote",
            "escrow_address": os.getenv("AIT_SELL_ESCROW", ""),
            **_normalize_sell_quote(quote),
            # The quote row stays 'locked' once a lock is recorded — the live
            # state lives on the lock row (settled/refunded/...), so embed it.
            # #3354: public route — coarse error bucket, never raw ledger text.
            "lock": _normalize_sell_lock(lock, public=True) if lock else None,
        }
    lock = get_sell_lock_by_ait_tx_hash(identifier) or get_sell_lock_by_id(identifier)
    if lock:
        return {"kind": "lock", **_normalize_sell_lock(lock, public=True)}
    raise HTTPException(status_code=404, detail="Sell quote or lock not found")


@bridge_router.get("/sell/list")
def bridge_sell_list(
    limit: int = 50,
    offset: int = 0,
    _admin: Annotated[None, Depends(require_admin_api_key)] = None,
) -> dict[str, Any]:
    """List sell quotes and locks.

    Admin-keyed like /settlements: the enumerable index carries every
    shop's AIT and ETH payout addresses — participant data, not a public
    board (#1458). The nginx edge injects X-API-Key for this route so
    remote operator callers stay keyless.
    """
    limit = max(0, min(limit, 500))
    quotes = get_all_sell_quotes(limit=limit, offset=offset)
    locks = get_all_sell_locks(limit=limit, offset=offset)
    return {
        "quotes": [_normalize_sell_quote(q) for q in quotes],
        "locks": [_normalize_sell_lock(lk) for lk in locks],
        "count": len(locks),
        "limit": limit,
        "offset": offset,
    }


# Settlement listing, the admin ETH-float view and the sell config-status
# document moved to bridge_routes_admin.py (#1860 band split). Imported at
# the position the section used to occupy so bridge_router registration
# order is unchanged; names re-exported for the import surface.
from .bridge_routes_admin import (
    _normalize_settlement as _normalize_settlement,
    _release_window as _release_window,
    bridge_float as bridge_float,
    bridge_sell_config_status as bridge_sell_config_status,
    bridge_settlements as bridge_settlements,
)


# Root router that combines exchange + bridge + price endpoints
from fastapi import APIRouter as _APIRouter

root_router = _APIRouter()
root_router.include_router(exchange_router)
root_router.include_router(bridge_router)
root_router.include_router(price_router)


# Public name used by wallet_app.main
router = root_router
