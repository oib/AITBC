"""
AIT→ETH Bridge Withdrawal Monitor

Polls the AITBC chain for confirmed ``BRIDGE_WITHDRAW`` transactions and releases
ETH from the configured bridge wallet to the Ethereum address in the withdrawal
payload. Failed releases are automatically refunded by an on-chain transfer
from the funding wallet.
"""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from wallet_app.rpc_parse import require_account_nonce  # noqa: F401 — re-export: bridge_refund/tests resolve via this module
from wallet_app.utc_time import parse_stored, utc_now
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.network import SharedHttpClient
from aitbc.utils import ait_to_units, resolve_secret, units_to_ait  # noqa: F401 — ait_to_units re-exported for bridge_refund/withdraw_admin via this module
from aitbc.utils.chain_id import resolve_chain_id  # noqa: F401 — re-export: bridge_refund/tests patch monitor_env.resolve_chain_id
from aitbc.crypto.signature_recovery import canonical_address

from . import bridge_refund as _refund_lane
from .bridge_db import (
    get_awaiting_depth_withdrawals,
    get_pending_release_withdrawals,
    get_resumable_withdrawals,
    get_withdraw_scan_cursor,
    get_withdrawal_by_ait_tx_hash,
    get_withdrawal_eth_committed_since,
    init_db,
    insert_withdrawal,
    eth_release_lock_holder_pid,
    release_eth_release_lock,
    try_eth_release_lock,
    set_withdraw_scan_cursor,
    update_withdrawal_block,
    update_withdrawal_pricing,
    update_withdrawal_status,
)
from .price_api import calculate_eth_amount
from .url_redact import redact_text
from aitbc_errors import AITBCError
from eth_keys.exceptions import BadSignature
from eth_utils.exceptions import ValidationError as EthValidationError

logger = get_logger(__name__)

# Expected failure surface below: ETH/EVM RPC HTTP I/O (httpx), lazy eth_*
# imports (ImportError), key/address decode (ValueError/TypeError),
# sqlite bridge-store errors, Decimal/JSON decode, and data-shape errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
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
    AITBCError,
    BadSignature,
    EthValidationError,
)

# Configuration
ETH_RPC_URL = os.getenv("ETH_RPC_URL", "https://eth.llamarpc.com")
# #3333: second independent ETH endpoint — an 'absent_expired' release may
# only resolve 'not_sent' (→ refund) when THIS endpoint also reports the
# release absent with the nonce unspent. Unset means absence never
# earns 'not_sent' — rows park for the operator instead.
ETH_VERIFY_RPC_URL = os.getenv("ETH_VERIFY_RPC_URL", "")
ETH_NETWORK = os.getenv("ETH_NETWORK", "sepolia")
ETH_WALLET_ADDRESS = os.getenv("ETH_WALLET_ADDRESS", "")
ETH_WALLET_PRIVATE_KEY = resolve_secret("ETH_WALLET_PRIVATE_KEY")
BRIDGE_ADMIN_PRIVATE_KEY = resolve_secret("BRIDGE_ADMIN_PRIVATE_KEY")

BLOCKCHAIN_RPC_URL = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
GENESIS_WALLET_ADDRESS = os.getenv("GENESIS_WALLET_ADDRESS", "")
GENESIS_WALLET_PRIVATE_KEY = resolve_secret("GENESIS_WALLET_PRIVATE_KEY")

BRIDGE_ENABLED = os.getenv("BRIDGE_ENABLED", "false").lower() == "true"
WITHDRAW_ENABLED = os.getenv("BRIDGE_WITHDRAW_ENABLED", "true").lower() == "true"


def release_lane_role_allows() -> bool:
    """#3336: ETH-release lanes run on the hub only — env-derived
    BLOCKCHAIN_MODE (same env set as the admin CLIs' _host_gates); a
    follower with the release-key env would pay every release twice
    from its own per-host ledger."""
    return os.getenv("BLOCKCHAIN_MODE") == "hub"


WITHDRAW_POLL_INTERVAL = int(os.getenv("BRIDGE_WITHDRAW_POLL_INTERVAL", "30"))
MIN_AIT_WITHDRAW = Decimal(os.getenv("MIN_AIT_WITHDRAW", "0.01"))
# ETH-14: release gas comes from eth_estimateGas — never a static value.
# Post-Glamsterdam (Sepolia 2026-10-06, EIP-8037 state-gas) a transfer to a
# previously unseen address costs ~207k units; the old fixed 100k guaranteed
# an out-of-gas revert that the ledger still recorded 'completed'.
# ETH_WITHDRAW_GAS is now an *explicit override only* (operator escape
# hatch); unset means estimate. Margin/floor/cap bound the estimate path;
# an estimate error or an over-cap result fails closed before signing.
ETH_WITHDRAW_GAS = os.getenv("ETH_WITHDRAW_GAS", "")
ETH_WITHDRAW_GAS_MARGIN = Decimal(os.getenv("ETH_WITHDRAW_GAS_MARGIN", "1.25"))
ETH_WITHDRAW_GAS_MAX = int(os.getenv("ETH_WITHDRAW_GAS_MAX", "300000"))
_ETH_GAS_FLOOR = 21_000
# Grace window for an *absence-only* outcome on a just-broadcast release.
# Receipt verification now runs on the happy path ~one poll after the
# send, and a lagging / load-balanced RPC can report "no tx, no receipt,
# nonce not pending" while the transaction is still in flight. Refunding
# on that view would double-pay once it seals — so within the grace
# window an absence-only result reports 'unknown' (re-checked next poll)
# instead of 'not_sent'. A status-0 receipt is never ambiguous and keeps
# returning 'not_sent' at any age.
ETH_RELEASE_ABSENCE_GRACE_SECONDS = int(os.getenv("ETH_RELEASE_ABSENCE_GRACE_SECONDS", "600"))
ETH_WITHDRAW_MIN_RESERVE = Decimal(os.getenv("ETH_WITHDRAW_MIN_RESERVE", "0.005"))
# #3331: withdraw-lane payout caps — the permissionless AIT->ETH lane had
# none while sell/exchange/deposit all cap. Over-cap rows park in
# 'insufficient_reserve' (reserve-counted, retried by the pending-release
# drain) — queued, never refunded. Defaults mirror the exchange lane.
WITHDRAW_MAX_ETH_PER_TX = Decimal(os.getenv("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "0.05"))
WITHDRAW_MAX_ETH_PER_DAY = Decimal(os.getenv("BRIDGE_WITHDRAW_MAX_ETH_PER_DAY", "0.5"))
WITHDRAW_MAX_PAYOUT_FRACTION = Decimal(os.getenv("BRIDGE_MAX_PAYOUT_FRACTION", "0.5"))
# ETH nonce serialization across the three release lanes (withdraw, sell
# escrow, exchange settlement): the nonce comes from
# eth_getTransactionCount(pending), so two lanes racing fetch→sign→broadcast
# can read the same count and collide — the loser then parks in
# needs_review. One shared lock keeps a lane's whole nonce→sign→broadcast
# section atomic; the second lane's pending-count then sees the first's tx.
ETH_RELEASE_NONCE_LOCK = asyncio.Lock()
# WITHDRAW-RETRY-LOCK-1 (#1921): the cross-process half of the nonce
# serialization — see bridge_db.try_eth_release_lock. Monitor lanes wait on
# it by polling (never blocking the event loop); the flock dies with its
# holder. #3340: the wait is bounded — a suspended or hung holder (Ctrl-Z,
# wedged RPC inside the critical section) must not stall every ETH lane
# forever; on expiry the lane raises pre-intent and the row retries next
# poll. The holder's pid is recorded in the lock file for the alerts.
_ETH_RELEASE_LOCK_POLL_SECONDS = 0.5
_ETH_RELEASE_LOCK_WARN_AFTER_SECONDS = 30.0
_ETH_RELEASE_LOCK_ALERT_SECONDS = float(os.getenv("ETH_RELEASE_LOCK_ALERT_SECONDS", "300"))
_ETH_RELEASE_LOCK_WAIT_SECONDS = float(os.getenv("ETH_RELEASE_LOCK_WAIT_SECONDS", "300"))


@asynccontextmanager
async def _eth_release_file_lock() -> AsyncIterator[None]:
    """Hold the cross-process ETH-release flock for a nonce→sign→record→
    broadcast section.

    ``ETH_RELEASE_NONCE_LOCK`` serializes release lanes inside this process
    only; ``withdraw_admin release-retry`` is a separate process signing
    from the same ``ETH_WALLET_ADDRESS`` nonce space. While an admin retry
    holds the flock this lane waits — polling with ``asyncio.sleep`` so the
    wallet service's event loop is never stalled — then proceeds. Re-entrant
    within a process (the admin CLI wraps its whole command and calls
    ``_release_eth_for_withdrawal`` inside it).

    #3340: the wait is bounded by ``ETH_RELEASE_LOCK_WAIT_SECONDS``
    (default 300s) — expiry raises ``TimeoutError`` *before* any intent is
    persisted, so every caller's existing pre-intent path treats it as a
    retry-later fault, never a release outcome. Alerts fire at 30s and then
    every ``ETH_RELEASE_LOCK_ALERT_SECONDS`` (default 300s) with the
    holder pid recorded in the lock file.
    """
    waited = 0.0
    next_alert = _ETH_RELEASE_LOCK_WARN_AFTER_SECONDS
    while True:
        fd = try_eth_release_lock()
        if fd is not None:
            break
        if waited >= _ETH_RELEASE_LOCK_WAIT_SECONDS:
            raise TimeoutError(
                f"ETH-release flock still held after {waited:.0f}s "
                f"(holder pid {eth_release_lock_holder_pid()}) — treating as pre-intent retry"
            )
        await asyncio.sleep(_ETH_RELEASE_LOCK_POLL_SECONDS)
        waited += _ETH_RELEASE_LOCK_POLL_SECONDS
        if waited >= next_alert:
            logger.warning(
                "ETH-release flock held by another process for %.0fs (holder pid %s) — waiting",
                waited,
                eth_release_lock_holder_pid(),
            )
            next_alert += _ETH_RELEASE_LOCK_ALERT_SECONDS
    try:
        yield
    finally:
        release_eth_release_lock(fd)


# Confirmation depth a release receipt must reach before it counts as proof.
# Defaults to the deposit-side BRIDGE_CONFIRMATIONS (3) so both directions
# agree on finality.
ETH_RELEASE_CONFIRMATIONS = int(os.getenv("BRIDGE_RELEASE_CONFIRMATIONS", os.getenv("BRIDGE_CONFIRMATIONS", "3")))
# F3: AIT-side seal depth a BRIDGE_WITHDRAW must reach before its ETH is
# released. Defaults to the deposit-side depth; paying on a tip tx lets a
# shallow reorg leave the release unfunded (the AIT burn un-seals).
WITHDRAW_SEAL_DEPTH = int(os.getenv("BRIDGE_WITHDRAW_SEAL_DEPTH", os.getenv("BRIDGE_CONFIRMATIONS", "3")))
# Refund an auto-rejected withdrawal only when the gross covers the refund
# fee — paying a 0.01 fee to return a 0.005 dust withdrawal is worse than
# alerting on it.
_REFUND_FEE_AIT = Decimal("0.01")
# #2917/AUDIT-MONEY-68: refund nonces serialize in-process and come from a
# pending-aware floor — reading only the sealed account nonce made every
# refund in a pass sign the same (sender, nonce), and the mempool kept only
# the first while the rest were terminally marked 'failed'.
_REFUND_NONCE_LOCK = asyncio.Lock()
_REFUND_NONCE_ATTEMPTS = 2
_REFUND_MEMPOOL_LIMIT = 500
# F3: page size for the BRIDGE_WITHDRAW scan and a per-poll page cap — a
# backlog deeper than the cap drains over subsequent polls because every
# fetched row is ledgered before the next page is fetched.
_WITHDRAW_PAGE_SIZE = 50
_MAX_PAGES_PER_POLL = 20

_db_initialized = False
_withdraw_polling_enabled: bool = True

_NETWORK_CHAIN_IDS = {
    "mainnet": 1,
    "sepolia": 11155111,
    "goerli": 5,
    "holesky": 17000,
}


def _ensure_db() -> None:
    """Initialize the bridge database exactly once per process."""
    global _db_initialized
    if not _db_initialized:
        init_db()
        _db_initialized = True


def _eth_chain_id() -> int:
    """Return the Ethereum chain id for the configured network."""
    try:
        return int(ETH_NETWORK)
    except _OPS_ERRORS:
        return _NETWORK_CHAIN_IDS.get(ETH_NETWORK.lower(), 11155111)


def _release_private_key() -> str:
    """Return the private key that can sign releases for ETH_WALLET_ADDRESS."""
    return ETH_WALLET_PRIVATE_KEY or BRIDGE_ADMIN_PRIVATE_KEY


def _validate_release_key() -> tuple[str, str] | tuple[None, str]:
    """Derive the release address from the configured key and confirm it matches."""
    key = _release_private_key()
    if not key:
        return (None, "No ETH_WALLET_PRIVATE_KEY or BRIDGE_ADMIN_PRIVATE_KEY configured")
    try:
        # Function-local: eth_account's coincurve chain stays out of the
        # wallet service import graph; this runs only on release validation.
        from eth_account import Account as EthAccount

        account = EthAccount.from_key(key)
        derived = account.address
    except _OPS_ERRORS as e:
        return (None, f"Failed to derive release address from private key: {e}")
    if canonical_address(derived).lower() != canonical_address(ETH_WALLET_ADDRESS).lower():
        return (None, f"Release key derives to {derived}, expected {ETH_WALLET_ADDRESS}")
    return (key, "")


def _is_valid_eth_address(address: str) -> bool:
    """Return True if ``address`` is a canonical 42-character 0x address."""
    try:
        normalized = canonical_address(address)
    except _OPS_ERRORS:
        return False
    return normalized.startswith("0x") and len(normalized) == 42


async def _post_eth_rpc(payload: Any, timeout: float, *, url: str | None = None) -> httpx.Response:
    """POST to an Ethereum RPC endpoint, retrying briefly on transient
    transport errors.

    Mirrors bridge_monitor._post_eth_rpc -- Sepolia/Infura occasionally drops
    a single connection attempt that succeeds again a moment later.
    ``url`` defaults to ETH_RPC_URL; the #3333 second-endpoint absence
    proof passes ETH_VERIFY_RPC_URL.
    """
    delays = (0.5, 1.5)
    last_exc: httpx.TransportError | None = None
    for attempt in range(len(delays) + 1):
        try:
            return await SharedHttpClient.post(url or ETH_RPC_URL, json=payload, timeout=timeout)
        except httpx.TransportError as e:
            last_exc = e
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
    if last_exc is None:
        raise RuntimeError("HTTP retry loop exhausted without an error")
    raise last_exc


async def _eth_rpc_url(url: str, method: str, params: list[Any]) -> Any:
    """_eth_rpc against an explicit endpoint — the #3333 second-endpoint
    absence proof must not share the primary's view."""
    payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
    try:
        response = await _post_eth_rpc(payload, timeout=10.0, url=url)
        response.raise_for_status()
    except httpx.HTTPError as e:
        # httpx error text embeds the full request URL — redact it (ETH-15).
        raise RuntimeError(f"{method} request failed: {redact_text(str(e))}") from e
    data = response.json()
    if "error" in data:
        raise RuntimeError(f"{method} error: {data['error']}")
    return data.get("result")


async def _eth_rpc(method: str, params: list[Any]) -> Any:
    """Call the Ethereum RPC and return the ``result`` field."""
    return await _eth_rpc_url(ETH_RPC_URL, method, params)


async def _eth_balance(address: str) -> Decimal:
    """Return the ETH balance of ``address`` in ETH (Decimal)."""
    result = await _eth_rpc("eth_getBalance", [address, "latest"])
    return Decimal(int(result, 16)) / Decimal(10**18)


async def _eth_nonce(address: str) -> int:
    """Return the transaction count for ``address``."""
    result = await _eth_rpc("eth_getTransactionCount", [address, "pending"])
    return int(result, 16)


async def _eth_gas_price() -> int:
    """Return the current gas price in wei (integer)."""
    result = await _eth_rpc("eth_gasPrice", [])
    return int(result, 16)


async def _eth_estimate_gas(to_address: str, value_wei: int) -> int:
    """eth_estimateGas for the exact release call from the bridge wallet."""
    result = await _eth_rpc(
        "eth_estimateGas",
        [
            {
                "from": canonical_address(ETH_WALLET_ADDRESS),
                "to": canonical_address(to_address),
                "value": hex(value_wei),
            },
            "latest",
        ],
    )
    return int(result, 16)


async def _release_gas_limit(to_address: str, amount_eth: Decimal) -> int:
    """Gas limit for a release tx: estimate x margin, floored, hard-capped.

    Fail closed: an RPC error or an over-cap estimate raises before any
    signing or intent write — a release is never sent with unverified gas.
    A set ETH_WITHDRAW_GAS overrides the estimate entirely (documented
    escape hatch — a stale static value is exactly how ETH-14 happened).
    """
    if ETH_WITHDRAW_GAS:
        limit = int(ETH_WITHDRAW_GAS)
        if limit <= 0 or limit > ETH_WITHDRAW_GAS_MAX:
            raise RuntimeError(f"ETH_WITHDRAW_GAS={limit} outside (0, {ETH_WITHDRAW_GAS_MAX}]")
        logger.warning("ETH_WITHDRAW_GAS=%d override in use — estimate skipped", limit)
        return limit
    estimate = await _eth_estimate_gas(to_address, int(amount_eth * Decimal(10**18)))
    limit = max(_ETH_GAS_FLOOR, math.ceil(Decimal(estimate) * ETH_WITHDRAW_GAS_MARGIN))
    if limit > ETH_WITHDRAW_GAS_MAX:
        raise RuntimeError(
            f"release gas estimate {estimate} (x{ETH_WITHDRAW_GAS_MARGIN} = {limit}) "
            f"exceeds ETH_WITHDRAW_GAS_MAX={ETH_WITHDRAW_GAS_MAX}"
        )
    return limit


class ReserveUnknownError(RuntimeError):
    """#3072: a reserve term could not be read — the float gate must fail
    closed. An unknown reserve is an operator page, not a zero."""


class ReserveQueuedError(RuntimeError):
    """#3331: a reserve/cap gate refused the release — the row was parked
    in 'insufficient_reserve' and must be retried later, never resolved
    as a release failure. Supersedes #3328's InsufficientReserveError:
    same park-and-retry mechanism, now covering the whole cap family."""


def _reserve_unknown(term: str, exc: BaseException) -> None:
    logger.critical(
        "ETH float reserve term %r UNKNOWN (%s: %s) — outgoing ETH payouts fail closed this pass",
        term,
        type(exc).__name__,
        exc,
    )
    raise ReserveUnknownError(f"ETH reserve term {term!r} unreadable: {exc}") from exc


def _reserve_term(term: str, reader: Any, *args: Any, missing_table_zero: bool = True, **kwargs: Any) -> Decimal:
    """#3072: classify one reserve term as unprovisioned / healthy / unknown.

    ``missing_table_zero`` covers pre-feature databases that legitimately
    lack the term's tables (pre-ETH-10 sell locks, pre-phase-3 exchange
    settlements) — ``no such table`` is zero liability there. Every other
    read failure — lock contention, corrupt file, permission drift, a
    missing table where the schema should exist — is UNKNOWN and
    propagates as :class:`ReserveUnknownError` so payout lanes fail
    closed instead of paying out custodied funds they cannot see.
    """
    try:
        return cast(Decimal, reader(*args, **kwargs))
    except sqlite3.OperationalError as e:
        if missing_table_zero and "no such table" in str(e).lower():
            return Decimal("0")
        _reserve_unknown(term, e)
    except Exception as e:  # noqa: BLE001 - any read fault is unknown, never zero
        _reserve_unknown(term, e)
    raise AssertionError("unreachable")  # pragma: no cover


def _pending_eth_reserve(
    exclude_sell_lock: str | None = None,
    exclude_settlement: str | None = None,
    exclude_withdrawal: str | None = None,
) -> Decimal:
    """Sum of ETH currently allocated to pending or insufficient-reserve withdrawals.

    Includes pending sell-escrow locks (ETH-10), open exchange
    settlements (ETH-8 phase 3), and uncommitted exchange prepaid
    deposits (#3045): all lanes draw from the same bridge-wallet float,
    so each side's reserve check must see the others' claims. The
    sell-side sum excludes 'failed' rows.

    ``exclude_sell_lock``/``exclude_settlement`` (#2894) let a release
    pass discount the row it is about to pay — that row's eth_amount is
    already inside the payment's ``required``, so leaving it in the
    reserve double-counts it and max-size releases can never clear the
    available-balance gate. ``exclude_withdrawal`` (#3329) is the same
    discount for the withdrawals term: the row being released is 'pending'
    and its amount_eth sits in both ``required`` and this sum.

    #3072: every term is three-state — unprovisioned (zero), healthy
    (value), unknown (read failure). Unknown raises
    :class:`ReserveUnknownError`; the payout lanes let it propagate so a
    database fault blocks releases instead of silently spending custodied
    liabilities.
    """
    from .bridge_db import get_exchange_pending_eth_reserve, get_pending_withdrawals, get_sell_pending_eth_reserve

    withdraw_sum = _reserve_term(
        "withdrawals",
        lambda: Decimal(
            sum(
                (
                    Decimal(w["amount_eth"])
                    for w in get_pending_withdrawals()
                    if exclude_withdrawal is None or w["ait_tx_hash"] != exclude_withdrawal
                ),
                Decimal("0"),
            )
        ),
        missing_table_zero=True,
    )
    sell_sum = _reserve_term(
        "sell_locks",
        get_sell_pending_eth_reserve,
        exclude_ait_tx_hash=exclude_sell_lock,
    )
    exchange_sum = _reserve_term(
        "exchange_settlements",
        get_exchange_pending_eth_reserve,
        exclude_id=exclude_settlement,
    )
    # #3045: open funded BUY debits are prepaid ETH sitting in this same
    # float — deposits minus committed trade cost is still claimable
    # backing, invisible to the settlement-rows term until a trade
    # matches. Lazy import: exchange_settlement_monitor imports this
    # module, so a top-level import would cycle. missing_table_zero=False:
    # an exchange.db that exists but lacks the prepaid tables is a schema
    # mismatch — unknown, not unprovisioned.
    from .exchange_settlement_monitor import exchange_prepaid_float_liability

    prepaid_sum = _reserve_term(
        "exchange_prepaid",
        exchange_prepaid_float_liability,
        missing_table_zero=False,
    )
    return withdraw_sum + sell_sum + exchange_sum + prepaid_sum


def _sign_release_tx(
    account: Any,
    to_address: str,
    amount_eth: Decimal,
    nonce: int,
    gas_price: int,
    gas_limit: int,
) -> tuple[str, str]:
    """Build and sign the release transaction, returning (raw_tx, tx_hash).

    The hash is deterministic for the signed payload, so it is known
    *before* broadcast — the monitor persists it as the send id so a
    crash between broadcast and status write can still identify the
    transaction on-chain. ``gas_limit`` comes from _release_gas_limit.
    """
    value_wei = int(amount_eth * Decimal(10**18))
    tx = {
        "to": canonical_address(to_address),
        "value": value_wei,
        "gas": gas_limit,
        "gasPrice": gas_price,
        "nonce": nonce,
        "chainId": _eth_chain_id(),
    }
    signed = account.sign_transaction(tx)
    raw = signed.raw_transaction
    if isinstance(raw, bytes):
        raw = "0x" + raw.hex()
    tx_hash = signed.hash.hex()
    if not tx_hash.startswith("0x"):
        tx_hash = "0x" + tx_hash
    return raw, tx_hash


async def _broadcast_release_tx(raw: str) -> str:
    """Broadcast a signed raw transaction, returning the tx hash the node reports."""
    result = await _eth_rpc("eth_sendRawTransaction", [raw])
    if not result or not isinstance(result, str):
        raise RuntimeError(f"eth_sendRawTransaction returned unexpected result: {result}")
    return result


# #3330: the AIT refund lane lives in bridge_refund (module-size ratchet).
# These bindings keep the names — and their monkeypatch points — on this
# module: callers and tests resolve _refund_withdrawal & friends exactly as
# before, and bridge_refund reaches back through this module for every
# monitor-owned symbol so patches keep intercepting.
_compute_tx_hash = _refund_lane._compute_tx_hash
_refund_nonce = _refund_lane._refund_nonce
_refund_nonce_refusal = _refund_lane._refund_nonce_refusal
_submit_bridge_refund = _refund_lane._submit_bridge_refund
_refund_withdrawal = _refund_lane._refund_withdrawal


_STATUS_PERSIST_ATTEMPTS = 3
_STATUS_PERSIST_DELAYS = (0.5, 1.5)


async def _update_status_with_retry(
    ait_tx_hash: str,
    status: str,
    *,
    eth_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    release_nonce: int | None = None,
    error: str | None = None,
    expected_statuses: Collection[str] | None = None,
) -> bool:
    """Persist a withdrawal status, retrying transient DB errors.

    A status write that fails after an ETH send must never be allowed to
    fall through to a refund path: the caller either persists or raises,
    and the caller's except branch verifies on-chain before doing anything.
    ``expected_statuses`` is the CAS predicate (#1918) — forwarded verbatim.
    """
    last_exc: Exception | None = None
    for attempt in range(_STATUS_PERSIST_ATTEMPTS):
        try:
            return update_withdrawal_status(
                ait_tx_hash,
                status,
                eth_tx_hash=eth_tx_hash,
                refund_tx_hash=refund_tx_hash,
                error=error,
                release_nonce=release_nonce,
                expected_statuses=expected_statuses,
            )
        except Exception as e:  # noqa: BLE001 - persist retry — any store failure alike
            last_exc = e
            logger.error(
                "Failed to persist withdrawal %s status %s (attempt %d/%d): %s",
                ait_tx_hash,
                status,
                attempt + 1,
                _STATUS_PERSIST_ATTEMPTS,
                e,
            )
            if attempt < _STATUS_PERSIST_ATTEMPTS - 1:
                await asyncio.sleep(_STATUS_PERSIST_DELAYS[attempt])
    raise RuntimeError(f"could not persist withdrawal {ait_tx_hash} status {status}: {last_exc}")


def _withdrawal_release_intent_recorded(ait_tx_hash: str) -> bool:
    """#3327/#3328: True when the row carries a persisted release intent.

    The intent write (``eth_tx_hash`` + ``release_nonce``) lands before
    broadcast; only a failure AFTER it may reach the not-sent resolver.
    A pre-intent failure — gas/estimate RPC, balance read, low float,
    release-key or flock fault — left nothing on chain, so the row must
    stay open for retry, never be refunded as 'not_sent'. An unreadable
    row answers False: leaving it is always the safe side.
    """
    try:
        row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    except Exception:  # noqa: BLE001 - unreadable row: do not resolve blind
        return False
    if not row:
        return False
    return bool(row.get("eth_tx_hash") or row.get("release_nonce") is not None)


async def _release_eth_for_withdrawal(
    withdrawal_id: str,
    ait_tx_hash: str,
    eth_address: str,
    amount_eth: Decimal,
    *,
    intent_status: str = "releasing",
    nonce: int | None = None,
    expected_statuses: Collection[str] | None = None,
) -> str:
    """Send the ETH release transaction and return the Ethereum tx hash.

    Ordering guarantees (ETH-9/ETH-14): the intent (``intent_status`` +
    nonce + deterministic tx hash) is persisted BEFORE broadcast, and the
    row stays there — 'completed' is written only by the verified-outcome
    paths (_resume_unfinished_releases / _resolve_release_failure / the
    release-retry command), never right after broadcast. A reverted or
    dropped release can never again be recorded as paid.

    ``intent_status`` is 'releasing_retry' for operator-driven re-releases
    so the resume pass parks a failed retry ('needs_review_release')
    instead of auto-refunding — the refund decision stays with the
    operator. ``nonce`` overrides the pending-count nonce (used to reuse a
    provably free nonce when a prior broadcast never sealed).
    """
    # Reserve guard: we need the withdrawal amount plus gas cost in ETH.
    gas_price = await _eth_gas_price()
    gas_limit = await _release_gas_limit(eth_address, amount_eth)
    estimated_gas_cost_eth = Decimal(gas_price * gas_limit) / Decimal(10**18)
    required = amount_eth + estimated_gas_cost_eth
    balance = await _eth_balance(ETH_WALLET_ADDRESS)
    # #3329: exclude this withdrawal's own amount_eth — it is already
    # inside `required`; counting it in the reserve double-charges the
    # row and anything above ~half the float fails the gate.
    available = balance - _pending_eth_reserve(exclude_withdrawal=ait_tx_hash)

    async def _queue_reserve(reason: str) -> None:
        """#3331: park the row in 'insufficient_reserve' — reserve-counted
        and re-driven by the pending-release drain — then raise so no
        caller resolves it as a release failure."""
        await _update_status_with_retry(
            ait_tx_hash,
            "insufficient_reserve",
            error=reason,
            expected_statuses=expected_statuses,
        )
        raise ReserveQueuedError(reason)

    # #3331: the same cap family the sell/exchange lanes enforce — a
    # permissionless withdraw must not take the whole unreserved float.
    # Over-cap queues (never refunds); the drain retries when the window
    # or the float recovers.
    if amount_eth > WITHDRAW_MAX_ETH_PER_TX:
        await _queue_reserve(f"{amount_eth} ETH exceeds BRIDGE_WITHDRAW_MAX_ETH_PER_TX={WITHDRAW_MAX_ETH_PER_TX}")
    since = (utc_now() - timedelta(hours=24)).isoformat()
    if get_withdrawal_eth_committed_since(since) + amount_eth > WITHDRAW_MAX_ETH_PER_DAY:
        await _queue_reserve(
            f"{amount_eth} ETH exceeds BRIDGE_WITHDRAW_MAX_ETH_PER_DAY={WITHDRAW_MAX_ETH_PER_DAY} "
            f"(committed {get_withdrawal_eth_committed_since(since)} ETH in 24h)"
        )
    if amount_eth > balance * WITHDRAW_MAX_PAYOUT_FRACTION:
        await _queue_reserve(
            f"{amount_eth} ETH exceeds BRIDGE_MAX_PAYOUT_FRACTION={WITHDRAW_MAX_PAYOUT_FRACTION} of float {balance}"
        )
    # ETH_WITHDRAW_MIN_RESERVE was parsed but never enforced on this lane —
    # the release must leave that much unreserved float behind.
    if available - required < ETH_WITHDRAW_MIN_RESERVE:
        deficit = required + ETH_WITHDRAW_MIN_RESERVE - available
        await _queue_reserve(
            f"insufficient ETH reserve: deficit {deficit} — need {required} + "
            f"{ETH_WITHDRAW_MIN_RESERVE} reserve, have {available}"
        )

    key, error = _validate_release_key()
    if not key:
        raise RuntimeError(error)
    from eth_account import Account as EthAccount

    account = EthAccount.from_key(key)
    async with ETH_RELEASE_NONCE_LOCK:
        # #1921: the flock covers the same nonce→sign→record→broadcast
        # section across processes — an admin release-retry cannot collide
        # on the account nonce while this lane holds it.
        async with _eth_release_file_lock():
            if nonce is None:
                nonce = await _eth_nonce(ETH_WALLET_ADDRESS)
            raw, eth_tx_hash = _sign_release_tx(account, eth_address, amount_eth, nonce, gas_price, gas_limit)

            # Persist intent BEFORE broadcast: a crash after this line leaves
            # evidence (nonce + deterministic hash) the resume check can verify.
            persisted = await _update_status_with_retry(
                ait_tx_hash,
                intent_status,
                eth_tx_hash=eth_tx_hash,
                release_nonce=nonce,
                expected_statuses=expected_statuses,
            )
            if not persisted:
                # CAS lost (#1918): the row moved on since the caller read it —
                # broadcasting now would pay a state nobody owns. Raise so the
                # caller's failure path (which verifies on-chain first) owns it.
                raise RuntimeError(f"withdrawal {ait_tx_hash} status write lost CAS — row moved on; release not broadcast")

            sent = await _broadcast_release_tx(raw)
    if sent.lower() != eth_tx_hash.lower():
        logger.warning("Broadcast reported %s; keeping signed hash %s", sent, eth_tx_hash)

    logger.info(
        "Broadcast release %s ETH to %s (ETH tx: %s, gas %d) for withdrawal %s — awaiting receipt proof",
        amount_eth,
        eth_address,
        eth_tx_hash,
        gas_limit,
        withdrawal_id,
    )
    return eth_tx_hash


async def _record_rejected_withdrawal(
    ait_tx_hash: str,
    sender: str,
    eth_address: str,
    gross_ait: Decimal,
    reason: str,
    ait_block_height: int | None,
    ait_block_hash: str | None,
) -> None:
    """Ledger a withdrawal that can never be paid, then refund when economical.

    A rejected row is never silent: the ledger carries the reason and the
    sender's AIT is refunded when the gross covers the refund fee — below
    that it can only alert (paying 0.01 to return dust would cost more
    than the refund itself).
    """
    insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address=sender,
        eth_address=eth_address,
        amount_ait=gross_ait,
        fee_ait=Decimal("0"),
        net_ait=gross_ait,
        amount_eth=Decimal("0"),
        status="rejected",
        error=reason,
        ait_block_height=ait_block_height,
        ait_block_hash=ait_block_hash,
    )
    logger.error("Withdrawal %s rejected: %s", ait_tx_hash, reason)
    if gross_ait >= _REFUND_FEE_AIT:
        # The row was just inserted 'rejected' — CAS on that observed status.
        await _refund_withdrawal(ait_tx_hash, sender, gross_ait, reason, expected_statuses={"rejected"})


def is_transient_rpc_error(exc: BaseException) -> bool:
    """True for httpx transport-level failures against the chain RPC.

    Connect/timeout/pool/protocol errors mean the request never got a
    response — the expected shape of a co-located ``aitbc-blockchain-rpc``
    restart during a deploy, or a dropped connection. They self-heal on the
    next poll and are warning-class (#2753: a routine restart produced four
    ERROR lines in one cycle and tripped AITBCJournalErrors). A real RPC
    outage still surfaces through the rpc unit's own alerting.
    """
    return isinstance(exc, httpx.TransportError)


class PollSkipWarner:
    """Rate-limits 'poll skipped' warnings for the bridge monitor loops.

    A skipped poll used to be invisible: the summary only reaches the loop's
    DEBUG path, so a dead key slot or config drift stalled the settlement and
    refund lanes for ~2 days with zero log lines (#2354 — the 19→21 Nov
    ait-sell-escrow outage). The first skip warns immediately; while skips
    persist it re-warns every ``interval_seconds`` with the consecutive count.
    """

    def __init__(self, log: Any, *, interval_seconds: float = 900.0) -> None:
        self._log = log
        self._interval = interval_seconds
        self._last_warn = 0.0
        self.streak = 0

    def note(self, summary: dict[str, Any], label: str) -> None:
        """Record one poll summary; warn on the skip transition and periodically."""
        if not summary.get("skipped"):
            self.streak = 0
            return
        self.streak += 1
        now = time.monotonic()
        if now - self._last_warn < self._interval:
            return
        self._last_warn = now
        self._log.warning(
            "%s poll skipped (%d consecutive): %s",
            label,
            self.streak,
            summary.get("reason", "unknown"),
        )


def tx_sealed_confirmed(tx: dict[str, Any]) -> bool:
    """#1916: sealed-for-money-movement means ``status == 'confirmed'`` AND a
    ``block_height``. ``sync_block_import`` stores apply-failed txs as
    ``status='failed'`` WITH a block_height — height alone is not proof the
    AIT leg applied, and a failed leg must never release real value."""
    return tx.get("block_height") is not None and (tx.get("status") or "") == "confirmed"


def canonical_recheck_verdict(canonical: dict[str, Any] | None) -> tuple[str, str | None]:
    """#2920: classify the canonical re-check view before release.

    Returns ``("orphaned", reason)`` when the tx provably left the chain or
    its AIT leg failed, ``("pending", None)`` for the unsealed views —
    ``state == 'pending'`` (pooled but unsealed, a reorged-out withdraw
    awaiting re-seal) and ``status == 'rejected'`` (apply-rejected, a
    documented NON-terminal listing: the identical tx can still seal,
    #2745/#3326) — and ``("confirmed", None)`` when the sealed canonical
    row may proceed to the depth check."""
    if canonical is None:
        return "orphaned", "withdraw tx no longer sealed in the canonical chain — the reorg un-burned the AIT"
    if canonical.get("state") == "pending" or (canonical.get("status") or "") in ("pending", "rejected"):
        return "pending", None
    if (canonical.get("status") or "") != "confirmed":
        return "orphaned", f"canonical AIT leg status {canonical.get('status')!r} — the burn never applied"
    return "confirmed", None


async def _fetch_withdraw_tx(ait_tx_hash: str) -> dict[str, Any] | None:
    """Canonical view of a BRIDGE_WITHDRAW tx, or None if the chain no longer seals it."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f"{BLOCKCHAIN_RPC_URL}/rpc/transaction/{ait_tx_hash}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = response.json()
        return cast(dict[str, Any], data) if isinstance(data, dict) else None


async def _supersede_orphaned_withdrawal(tx: dict[str, Any]) -> str:
    """#3326: CAS an 'orphaned' ledger row back to 'awaiting_depth' at the
    sealed position after the identical tx re-appeared confirmed.

    The row's UNIQUE ait_tx_hash means the pipeline cannot insert a second
    row — the orphan is corrected in place. 'awaiting_depth' is the honest
    re-entry: the drain re-verifies the canonical view, restarts the depth
    wait on the recorded position, and runs the normal price+release path.
    An orphaned row never sent ETH and never refunded, so nothing can
    double-pay. CAS on 'orphaned' — a row that moved on since the read
    reports 'duplicate' instead."""
    ait_tx_hash = str(tx.get("tx_hash") or tx.get("hash") or "")
    moved = update_withdrawal_status(
        ait_tx_hash,
        "awaiting_depth",
        error="orphaned verdict superseded — tx sealed confirmed; depth wait restarted (#3326)",
        expected_statuses={"orphaned"},
    )
    if not moved:
        return "duplicate"
    update_withdrawal_block(ait_tx_hash, int(tx["block_height"]), tx.get("block_hash"))
    logger.warning(
        "Withdrawal %s: orphaned row superseded — tx sealed confirmed at height %s",
        ait_tx_hash,
        tx.get("block_height"),
    )
    return "awaiting_depth"


async def _ledger_dedupe_outcome(tx: dict[str, Any], ait_tx_hash: str) -> str | None:
    """Existing-row gate for ``_process_withdrawal``: ``None`` when no
    ledger row exists (continue processing), else the outcome to return.

    'duplicate' for a known hash — except an 'orphaned' row meeting a
    sealed-confirmed scan row, which is superseded (#3326): the earlier
    verdict was wrong and the burn did apply."""
    existing = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if existing is None:
        return None
    if existing.get("status") == "orphaned" and tx_sealed_confirmed(tx):
        return await _supersede_orphaned_withdrawal(tx)
    return "duplicate"


async def _nonconfirmed_listed_outcome(
    tx: dict[str, Any],
    *,
    sender: str,
    eth_address: str,
    gross_ait: Decimal,
    block_height: Any,
    block_hash: str | None,
) -> str | None:
    """Outcome for a listed tx whose status is not 'confirmed'; ``None``
    when the tx IS confirmed (continue processing).

    #1916: a failed-sealed tx carries block_height but moved no AIT — it is
    not a withdrawal at all, and this check MUST precede every
    _record_rejected_withdrawal call: those refund the sender, and a failed
    leg has no burned AIT to refund — paying it out would mint unbacked
    value. Ledger it 'orphaned' (terminal, no refund).
    #3326: only SEALED non-confirmed rows orphan here — an unsealed listing
    ('rejected' apply-rejected is documented non-terminal: the identical tx
    can seal later, #2745; 'pending' likewise) is skipped entirely so the
    next scan re-evaluates it instead of stranding a live burn behind a
    terminal 'orphaned' row."""
    if (tx.get("status") or "") == "confirmed":
        return None
    if block_height is None:
        return "awaiting_seal"
    insert_withdrawal(
        ait_tx_hash=str(tx.get("tx_hash") or tx.get("hash") or ""),
        from_address=sender,
        eth_address=canonical_address(eth_address) if _is_valid_eth_address(eth_address) else eth_address,
        amount_ait=gross_ait,
        fee_ait=Decimal("0"),
        net_ait=gross_ait,
        amount_eth=Decimal("0"),
        status="orphaned",
        error=f"AIT leg sealed with status {tx.get('status')!r} — no value moved, nothing owed",
        ait_block_height=int(block_height),
        ait_block_hash=block_hash,
    )
    logger.error(
        "Withdrawal %s orphaned: AIT leg status %r — no ETH sent, no refund",
        tx.get("tx_hash") or tx.get("hash"),
        tx.get("status"),
    )
    return "orphaned"


async def _process_withdrawal(tx: dict[str, Any], head_height: int) -> str:
    """Process a single BRIDGE_WITHDRAW transaction.

    Returns the outcome: 'released' | 'awaiting_depth' | 'rejected' |
    'orphaned' | 'duplicate' | 'unprocessable' | 'error'. Every reachable
    outcome writes a ledger row — nothing is silently skipped (F3).
    """
    ait_tx_hash = tx.get("tx_hash") or tx.get("hash", "")
    if not ait_tx_hash:
        logger.error("ALERT: BRIDGE_WITHDRAW row with no tx hash cannot be ledgered: %s", tx)
        return "unprocessable"

    dedupe = await _ledger_dedupe_outcome(tx, ait_tx_hash)
    if dedupe is not None:
        return dedupe

    sender = tx.get("sender") or tx.get("from", "")
    payload = tx.get("payload") or {}
    eth_address = payload.get("eth_address") or ""
    value = int(tx.get("value", 0) or 0)
    block_height = tx.get("block_height")
    block_hash = tx.get("block_hash")
    gross_ait = units_to_ait(value)

    nonconfirmed = await _nonconfirmed_listed_outcome(
        tx,
        sender=sender,
        eth_address=eth_address,
        gross_ait=gross_ait,
        block_height=block_height,
        block_hash=block_hash,
    )
    if nonconfirmed is not None:
        return nonconfirmed

    if not _is_valid_eth_address(eth_address):
        await _record_rejected_withdrawal(
            ait_tx_hash, sender, eth_address, gross_ait, f"invalid eth_address {eth_address!r}", block_height, block_hash
        )
        return "rejected"

    if gross_ait < MIN_AIT_WITHDRAW:
        await _record_rejected_withdrawal(
            ait_tx_hash,
            sender,
            eth_address,
            gross_ait,
            f"below MIN_AIT_WITHDRAW: {gross_ait} AIT < {MIN_AIT_WITHDRAW}",
            block_height,
            block_hash,
        )
        return "rejected"

    # F3: pay only on a buried withdraw — a tip tx can still reorg out.
    # Too-shallow rows wait as 'awaiting_depth' and the drain rechecks them.
    if block_height is None or head_height - int(block_height) < WITHDRAW_SEAL_DEPTH:
        insert_withdrawal(
            ait_tx_hash=ait_tx_hash,
            from_address=sender,
            eth_address=canonical_address(eth_address),
            amount_ait=gross_ait,
            fee_ait=Decimal("0"),
            net_ait=gross_ait,
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            error=f"sealed at height {block_height}, head {head_height} — needs {WITHDRAW_SEAL_DEPTH} confirmations",
            ait_block_height=int(block_height) if block_height is not None else None,
            ait_block_hash=block_hash,
        )
        return "awaiting_depth"

    # Canonical re-check just before release: between the page fetch and now
    # the tx may have reorged to a different block — or off the chain entirely.
    canonical = await _fetch_withdraw_tx(ait_tx_hash)
    verdict, orphan_reason = canonical_recheck_verdict(canonical)
    if verdict == "orphaned":
        # #1916: height alone is not proof value moved — a vanished or
        # failed-sealed AIT leg orphans the row; no ETH, no refund.
        insert_withdrawal(
            ait_tx_hash=ait_tx_hash,
            from_address=sender,
            eth_address=canonical_address(eth_address),
            amount_ait=gross_ait,
            fee_ait=Decimal("0"),
            net_ait=gross_ait,
            amount_eth=Decimal("0"),
            status="orphaned",
            error=orphan_reason,
            ait_block_height=block_height,
            ait_block_hash=block_hash,
        )
        logger.error("Withdrawal %s orphaned before release — %s", ait_tx_hash, orphan_reason)
        return "orphaned"
    if verdict == "pending":
        # #2920: the canonical lookup found the tx pooled but unsealed — a
        # reorged-out withdraw awaiting re-seal, not a dead one. Park it at
        # awaiting_depth so the drain rechecks; 'orphaned' here would lose
        # the payout forever when the tx re-seals.
        insert_withdrawal(
            ait_tx_hash=ait_tx_hash,
            from_address=sender,
            eth_address=canonical_address(eth_address),
            amount_ait=gross_ait,
            fee_ait=Decimal("0"),
            net_ait=gross_ait,
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            error="canonical view is mempool-pending — awaiting re-seal",
            ait_block_height=None,
            ait_block_hash=None,
        )
        return "awaiting_depth"
    # verdict == "confirmed" implies a sealed view; the guards keep mypy
    # honest without an assert (banned in production code).
    canon_height = canonical.get("block_height") if canonical else None
    canon_hash = canonical.get("block_hash") if canonical else None
    if canon_height != block_height or (canon_hash and block_hash and canon_hash != block_hash):
        # Re-sealed in a different block — restart the depth wait on the
        # canonical position rather than trusting the reorged page row.
        insert_withdrawal(
            ait_tx_hash=ait_tx_hash,
            from_address=sender,
            eth_address=canonical_address(eth_address),
            amount_ait=gross_ait,
            fee_ait=Decimal("0"),
            net_ait=gross_ait,
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            error=f"re-sealed at height {canon_height} (was {block_height}) — depth wait restarted",
            ait_block_height=int(canon_height) if canon_height is not None else None,
            ait_block_hash=canon_hash,
        )
        logger.warning(
            "Withdrawal %s re-sealed at a different height (%s -> %s); depth wait restarted",
            ait_tx_hash,
            block_height,
            canon_height,
        )
        return "awaiting_depth"

    return await _price_record_and_release(
        ait_tx_hash=ait_tx_hash,
        sender=sender,
        eth_address=eth_address,
        gross_ait=gross_ait,
        block_height=block_height,
        block_hash=block_hash,
    )


async def _price_record_and_release(
    *,
    ait_tx_hash: str,
    sender: str,
    eth_address: str,
    gross_ait: Decimal,
    block_height: Any,
    block_hash: str | None,
) -> str:
    """Price the confirmed withdrawal, ledger it pending, release the ETH leg."""
    estimate = await calculate_eth_amount(gross_ait)
    if not estimate:
        logger.error("Failed to calculate ETH amount for withdrawal %s", ait_tx_hash)
        return "error"

    amount_eth = estimate["amount_eth"]
    fee_ait = estimate["fee_ait"]
    net_ait = estimate["net_ait"]

    withdrawal_id = insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address=sender,
        eth_address=canonical_address(eth_address),
        amount_ait=gross_ait,
        fee_ait=fee_ait,
        net_ait=net_ait,
        amount_eth=amount_eth,
        ait_block_height=int(block_height),
        ait_block_hash=block_hash,
    )
    logger.info(
        "Recorded withdrawal %s: %s AIT -> %s ETH for %s",
        withdrawal_id,
        gross_ait,
        amount_eth,
        eth_address,
    )

    try:
        # insert_withdrawal wrote 'pending' — the release intent CASes on it.
        await _release_eth_for_withdrawal(withdrawal_id, ait_tx_hash, eth_address, amount_eth, expected_statuses={"pending"})
        return "released"
    except ReserveUnknownError:
        # #3072: the reserve read fault is pre-flight — nothing was signed
        # or broadcast. Routing it into _resolve_release_failure would
        # verify 'not_sent' and refund the AIT for what is really a
        # temporary store fault; the row stays 'pending' and the
        # pending-release drain retries it once reads recover.
        raise
    except ReserveQueuedError as e:
        # #3331: cap/reserve gate parked the row 'insufficient_reserve' —
        # queued for the pending-release drain, never a release failure.
        logger.info("Withdrawal %s queued by reserve gate: %s", ait_tx_hash, e)
        return "pending"
    except _OPS_ERRORS as e:
        logger.error("ETH release failed for withdrawal %s: %s", ait_tx_hash, e)
        # #3328: a pre-intent failure (gas/estimate RPC, balance read,
        # release key, flock) left nothing on chain — the row stays
        # 'pending' for the drain; only a persisted intent may reach the
        # not-sent resolver.
        if not _withdrawal_release_intent_recorded(ait_tx_hash):
            logger.warning("Withdrawal %s: pre-intent release failure — row stays pending for retry", ait_tx_hash)
            return "pending"
        # Never refund blind: a DB error after the broadcast can land us here
        # with the ETH already gone. Verify against the chain first.
        await _resolve_release_failure(ait_tx_hash, sender, gross_ait, e)
        return "released"


def _receipt_status(receipt: dict[str, Any]) -> int:
    """Normalize an eth_getTransactionReceipt status (hex string or int) to int."""
    status = receipt.get("status")
    return int(status, 16) if isinstance(status, str) else int(status or 0)


async def _release_receipt_outcome(eth_tx_hash: str) -> str | None:
    """Outcome for the recorded hash: 'sent'/'not_sent'/'unknown', or None
    when the hash is absent from the chain entirely (fall back to nonce)."""
    tx = await _eth_rpc("eth_getTransactionByHash", [eth_tx_hash])
    receipt = await _eth_rpc("eth_getTransactionReceipt", [eth_tx_hash])
    if receipt is not None:
        latest_block = int(await _eth_rpc("eth_blockNumber", []), 16)
        receipt_block = int(receipt.get("blockNumber") or "0x0", 16)
        depth = latest_block - receipt_block + 1 if receipt_block else 0
        if _receipt_status(receipt) != 1:
            # Reverted send: ETH never moved, nonce burned by our tx — but
            # only once the revert is buried. A shallow status-0 receipt can
            # still reorg out and re-seal as a success; 'not_sent' on it
            # refunds the AIT while the re-sealed tx pays the ETH (#2919,
            # same depth gate withdraw_admin._release_verdict applies).
            if depth >= ETH_RELEASE_CONFIRMATIONS:
                return "not_sent"
            return "unknown"
        if receipt_block and depth >= ETH_RELEASE_CONFIRMATIONS:
            return "sent"
        # Confirmed but below the required depth — re-checked next poll.
        return "unknown"
    if tx is not None:
        # Broadcast reached a node but is not mined yet — undecidable.
        return "unknown"
    return None


# #3332: rows the resume pass cannot resolve (e.g. 'nonce_consumed' on a
# 'needs_review' row) must not ERROR every poll — report once per
# (row, reason) per process, then stay at debug until the row resolves
# or the service restarts. The set is in-memory on purpose: a restart
# re-earns one report, never suppresses a fresh incident silently.
_UNRESOLVABLE_LOGGED: set[tuple[str, str]] = set()


def _log_unresolvable(ait_tx_hash: Any, reason: str, msg: str, *args: Any) -> None:
    """ERROR once per (row, reason), DEBUG on repeats — see above."""
    key = (str(ait_tx_hash), reason)
    if key in _UNRESOLVABLE_LOGGED:
        logger.debug(msg, *args)
        return
    _UNRESOLVABLE_LOGGED.add(key)
    logger.error(msg, *args)


async def _release_nonce_outcome(row: dict[str, Any]) -> tuple[str | None, str | None]:
    """(outcome, reason) from the recorded nonce, or (None, None) when the
    nonce view cannot decide.

    'nonce_consumed' — the latest nonce passed the recorded release nonce
    without a qualifying receipt for the recorded hash: a manual send or
    replacement may have taken the nonce while the recorded release never
    landed. A real anomaly, never routine lag.
    'nonce_pending' — the recorded nonce is still visible in the pending
    pool: the broadcast reached the chain and awaits mining. Routine.
    """
    nonce = row.get("release_nonce")
    if nonce is None:
        return None, None
    latest = int(await _eth_rpc("eth_getTransactionCount", [ETH_WALLET_ADDRESS, "latest"]), 16)
    pending = int(await _eth_rpc("eth_getTransactionCount", [ETH_WALLET_ADDRESS, "pending"]), 16)
    if latest > nonce:
        _log_unresolvable(
            row.get("ait_tx_hash"),
            "nonce_consumed",
            "Withdrawal %s: release nonce %d consumed but no qualifying receipt for recorded hash %s (latest=%d, pending=%d)",
            row.get("ait_tx_hash"),
            nonce,
            row.get("eth_tx_hash"),
            latest,
            pending,
        )
        return "unknown", "nonce_consumed"
    if pending > nonce:
        return "unknown", "nonce_pending"
    return None, None


def _release_intent_age_seconds(row: dict[str, Any]) -> float:
    """Seconds since the release intent was persisted for this row.

    ``released_at`` is refreshed by every non-terminal status write on both
    withdrawal rows and sell locks — for an in-flight row it is the moment
    the 'releasing'/'releasing_retry' intent (nonce + deterministic hash)
    was written, i.e. the broadcast time. A missing or unparseable value
    means infinitely old — no grace — so crash-recovery rows keep their
    previous resolution.
    """
    raw = row.get("released_at")
    if not raw:
        return float("inf")
    try:
        return (utc_now() - parse_stored(raw)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


async def _confirm_release_absence(row: dict[str, Any]) -> bool:
    """#3333: does the SECOND endpoint independently report this release
    absent — no receipt, no mempool tx, nonce still unspent?

    One endpoint's absence view can miss a signed blob still floating in
    another txpool; refunding on it pays the ETH on top of the AIT
    refund. Requires ETH_VERIFY_RPC_URL — unset, unreadable, or
    disagreeing all return False (never refund on a maybe-blob).
    """
    url = ETH_VERIFY_RPC_URL
    if not url:
        return False
    try:
        eth_tx_hash = row.get("eth_tx_hash")
        if eth_tx_hash:
            receipt = await _eth_rpc_url(url, "eth_getTransactionReceipt", [eth_tx_hash])
            if receipt is not None:
                return False
            tx = await _eth_rpc_url(url, "eth_getTransactionByHash", [eth_tx_hash])
            if tx is not None:
                return False
        nonce = row.get("release_nonce")
        if nonce is not None:
            latest = int(await _eth_rpc_url(url, "eth_getTransactionCount", [ETH_WALLET_ADDRESS, "latest"]), 16)
            pending = int(await _eth_rpc_url(url, "eth_getTransactionCount", [ETH_WALLET_ADDRESS, "pending"]), 16)
            if latest > int(nonce) or pending > int(nonce):
                return False
        return True
    except Exception as e:  # noqa: BLE001 - an unreadable second endpoint confirms nothing
        logger.warning("Second-endpoint absence check failed for %s: %s", row.get("ait_tx_hash"), redact_text(str(e)))
        return False


async def _compose_release_outcome_detail(row: dict[str, Any]) -> tuple[str, str]:
    """(outcome, reason) — the _compose_release_outcome contract plus *why*
    'unknown' was returned, so a caller can log an in-grace absence quietly
    and anything genuinely unverifiable loudly (ETH-15).

    reason is one of: 'chain_view' (a receipt or mempool view decided),
    'nonce_consumed'/'nonce_pending' (the nonce view — see
    _release_nonce_outcome), 'absent_in_grace' (nothing visible, still
    young — normal propagation lag), 'absent_expired', or 'verify_error'.
    """
    try:
        eth_tx_hash = row.get("eth_tx_hash")
        if eth_tx_hash:
            outcome = await _release_receipt_outcome(eth_tx_hash)
            if outcome is not None:
                return outcome, "chain_view"
        nonce_outcome, nonce_reason = await _release_nonce_outcome(row)
        if nonce_outcome is not None:
            return nonce_outcome, nonce_reason or "nonce_view"
        # Absence-only view: no receipt, no tx, nonce not visibly pending.
        # A lagging endpoint can report this for a tx still in flight —
        # within ETH_RELEASE_ABSENCE_GRACE_SECONDS it is 'unknown', never
        # a refund trigger (a proven revert above already returned).
        if _release_intent_age_seconds(row) < ETH_RELEASE_ABSENCE_GRACE_SECONDS:
            return "unknown", "absent_in_grace"
        # #3333: past grace, absence on ONE endpoint is still not proof —
        # the signed blob stays valid at a still-free nonce and a copy in
        # another txpool can seal later on top of the refund. 'not_sent'
        # now requires a second independent endpoint to confirm the same
        # absence; a row with no recorded intent never broadcast, so its
        # absence is proof by construction.
        if (row.get("eth_tx_hash") or row.get("release_nonce") is not None) and not await _confirm_release_absence(row):
            return "unknown", "absent_expired"
        return "not_sent", "absent_expired"
    except Exception as e:  # noqa: BLE001 - verify containment — an unverifiable outcome is unknown, never guessed
        logger.error("Release outcome verification failed for %s: %s", row.get("ait_tx_hash"), e)
        return "unknown", "verify_error"


async def _compose_release_outcome(row: dict[str, Any]) -> str:
    """Verify a persisted release row's ETH outcome: 'sent'/'not_sent'/'unknown'.

    Shared by the withdrawal and sell-escrow monitors — the single
    implementation of "is the ETH out?". The row dict must carry
    ``eth_tx_hash``, ``release_nonce`` and ``ait_tx_hash`` (log context).
    """
    outcome, _reason = await _compose_release_outcome_detail(row)
    return outcome


async def _verify_release_outcome_detail(ait_tx_hash: str) -> tuple[str, str]:
    """_verify_release_outcome plus the 'unknown' reason — see
    _compose_release_outcome_detail for the reason vocabulary."""
    try:
        row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    except Exception as e:  # noqa: BLE001 - verify containment — row unreadable means outcome unknown
        logger.error("Could not read withdrawal %s for release verification: %s", ait_tx_hash, e)
        return "unknown", "verify_error"
    if not row:
        # A missing row proves nothing about the chain.
        return "unknown", "verify_error"

    return await _compose_release_outcome_detail(row)


async def _verify_release_outcome(ait_tx_hash: str) -> str:
    """Return 'sent', 'not_sent' or 'unknown' for a withdrawal's ETH release.

    'sent' requires a successful receipt for the *recorded* tx hash at
    ``ETH_RELEASE_CONFIRMATIONS`` depth. A consumed nonce alone is never
    proof — a manual send from the bridge wallet can consume it while the
    recorded release never landed. 'not_sent' is only returned on positive
    proof — failed receipt, or neither the hash nor the nonce ever appeared
    on-chain. Anything ambiguous, including a missing row or RPC failures,
    is 'unknown' so the caller never refunds blind.
    """
    outcome, _reason = await _verify_release_outcome_detail(ait_tx_hash)
    return outcome


async def _resolve_release_failure(ait_tx_hash: str, sender: str, gross_ait: Decimal, exc: Exception) -> None:
    """Decide what a failed release attempt means — refund only on proof.

    'sent'  -> the ETH did leave; completing the row is the only safe end.
    'not_sent' -> proven never released; mark failed and refund the AIT.
    'unknown' -> do not refund; mark needs_review for the operator.
    """
    # The prior status is genuinely ambiguous here (the release-intent write
    # may or may not have landed before the failure) — re-read the row and
    # CAS every transition on what it holds now (#1918).
    row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    expected = {row["status"]} if row else None
    outcome = await _verify_release_outcome(ait_tx_hash)
    if outcome == "sent":
        logger.warning(
            "ETH release for withdrawal %s succeeded despite error (%s); completing the row",
            ait_tx_hash,
            exc,
        )
        try:
            await _update_status_with_retry(ait_tx_hash, "completed", expected_statuses=expected)
        except Exception as persist_err:  # noqa: BLE001 - persist best-effort inside the confirmed-error path
            logger.error("Could not persist completion for %s: %s", ait_tx_hash, persist_err)
    elif outcome == "not_sent":
        failed = update_withdrawal_status(ait_tx_hash, "failed", error=str(exc), expected_statuses=expected)
        if not failed:
            # CAS lost (#1918): the row moved on — do not broadcast a refund
            # for a state another writer already owns.
            logger.warning("Withdrawal %s 'failed' write lost CAS — row moved on; refund not sent", ait_tx_hash)
            return
        # Refund the AIT so the user is not left with a burned balance.
        await _refund_withdrawal(ait_tx_hash, sender, gross_ait, str(exc), expected_statuses={"failed"})
    else:
        if not update_withdrawal_status(
            ait_tx_hash,
            "needs_review",
            error=f"release outcome unverifiable: {exc}",
            expected_statuses=expected,
        ):
            logger.warning("Withdrawal %s 'needs_review' write lost CAS — row moved on", ait_tx_hash)
            return
        logger.error(
            "Withdrawal %s marked needs_review — ETH release outcome unverifiable: %s",
            ait_tx_hash,
            exc,
        )


async def _resume_unfinished_releases() -> dict[str, int]:
    """Re-verify 'releasing'/'needs_review' rows against the chain.

    Runs every poll and covers restart-after-crash: the persisted nonce
    and deterministic tx hash let the check prove what already happened.
    Proven-sent rows complete; proven-unsent rows fail and refund;
    unknown rows stay open for the operator.
    """
    resolved = {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}
    for row in get_resumable_withdrawals():
        try:
            outcome, reason = await _verify_release_outcome_detail(row["ait_tx_hash"])
            if outcome == "sent":
                await _update_status_with_retry(row["ait_tx_hash"], "completed", expected_statuses={row["status"]})
                resolved["completed"] += 1
                logger.info("Resumed withdrawal %s: ETH release confirmed on chain", row["ait_tx_hash"])
            elif outcome == "not_sent":
                if row["status"] == "releasing_retry":
                    # Operator-driven retry: park, never auto-refund — the
                    # refund path is the operator's deliberate fallback
                    # (mark-review), not an automatic outcome (ETH-14).
                    update_withdrawal_status(
                        row["ait_tx_hash"],
                        "needs_review_release",
                        error="release retry reverted or never landed — operator decision required",
                        expected_statuses={row["status"]},
                    )
                    resolved["parked"] += 1
                    logger.error(
                        "Withdrawal %s: release retry proven unsent — parked needs_review_release",
                        row["ait_tx_hash"],
                    )
                else:
                    failed = update_withdrawal_status(
                        row["ait_tx_hash"],
                        "failed",
                        error="release never reached the chain",
                        expected_statuses={row["status"]},
                    )
                    if not failed:
                        # CAS lost (#1918): the row moved on — no refund for
                        # a state another writer already owns.
                        logger.warning(
                            "Withdrawal %s 'failed' write lost CAS (was %s) — row moved on; refund not sent",
                            row["ait_tx_hash"],
                            row["status"],
                        )
                        resolved["still_open"] += 1
                        continue
                    await _refund_withdrawal(
                        row["ait_tx_hash"],
                        row["from_address"],
                        Decimal(str(row["amount_ait"])),
                        "release never reached the chain",
                        expected_statuses={"failed"},
                    )
                    resolved["failed"] += 1
            else:
                resolved["still_open"] += 1
                age = _release_intent_age_seconds(row)
                age_txt = f"{int(age)}s" if age != float("inf") else "unknown"
                if reason == "absent_in_grace":
                    # Normal propagation lag on a just-broadcast send —
                    # routine, not an incident (ETH-15).
                    logger.info(
                        "Withdrawal %s (%s) not yet visible on-chain — inside absence grace; rechecking (age=%s)",
                        row["ait_tx_hash"],
                        row["status"],
                        age_txt,
                    )
                elif reason in ("chain_view", "nonce_pending") and age < ETH_RELEASE_ABSENCE_GRACE_SECONDS:
                    # Just-broadcast release whose chain view is merely
                    # pending or below confirmation depth — a normal
                    # delay, not an incident (ETH-18). verify_error and a
                    # consumed nonce keep ERROR regardless of age.
                    logger.info(
                        "Withdrawal %s (%s) not yet confirmed on-chain — reason=%s, age=%s (grace %ds); rechecking",
                        row["ait_tx_hash"],
                        row["status"],
                        reason,
                        age_txt,
                        ETH_RELEASE_ABSENCE_GRACE_SECONDS,
                    )
                else:
                    _log_unresolvable(
                        row["ait_tx_hash"],
                        f"resume:{reason or 'unknown'}",
                        "Withdrawal %s (%s) still unverifiable — needs review (reason=%s, age=%s)",
                        row["ait_tx_hash"],
                        row["status"],
                        reason,
                        age_txt,
                    )
        except Exception as e:  # noqa: BLE001 - row containment — a failed resume check must not kill the pass
            resolved["still_open"] += 1
            logger.error("Resume check failed for withdrawal %s: %s", row.get("ait_tx_hash"), e)
    return resolved


async def get_bridge_withdraw_transactions(before_id: int | None = None) -> list[dict[str, Any]]:
    """Fetch a page of BRIDGE_WITHDRAW transactions, newest first.

    ``before_id`` pages backwards: pass the lowest ``transaction_id`` seen
    so far to fetch the next-older page (F3 — a burst larger than the page
    size must not strand rows beyond the first 50).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        url = f"{BLOCKCHAIN_RPC_URL}/rpc/transactions"
        params: dict[str, str | int] = {
            "transaction_type": "BRIDGE_WITHDRAW",
            "limit": _WITHDRAW_PAGE_SIZE,
        }
        if before_id is not None:
            params["before_id"] = before_id
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            return cast(list[dict[str, Any]], data.get("transactions", []))
        if isinstance(data, list):
            return cast(list[dict[str, Any]], data)
        return []


async def _fetch_chain_head_height() -> int | None:
    """Current chain head height, or None when the RPC cannot say."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f"{BLOCKCHAIN_RPC_URL}/rpc/height")
        response.raise_for_status()
        height = response.json().get("height")
        return int(height) if height is not None else None


async def _awaiting_row_pricing_and_gate(
    row: dict[str, Any],
    head_height: int,
    canon_height: Any,
    canon_hash: str | None,
) -> Decimal | None:
    """Re-seal bookkeeping, seal-depth gate, pricing, and the 'pending' CAS
    for one awaiting-depth row. Returns the priced ETH amount when the row
    is ready to release, ``None`` when it must keep waiting."""
    ait_tx_hash = row["ait_tx_hash"]
    if canon_height != row["ait_block_height"] or (
        canon_hash and row["ait_block_hash"] and canon_hash != row["ait_block_hash"]
    ):
        update_withdrawal_block(
            ait_tx_hash,
            int(canon_height) if canon_height is not None else row["ait_block_height"],
            canon_hash,
        )
        logger.warning(
            "Withdrawal %s re-sealed at a different height (%s -> %s)",
            ait_tx_hash,
            row["ait_block_height"],
            canon_height,
        )
    if canon_height is None or head_height - int(canon_height) < WITHDRAW_SEAL_DEPTH:
        return None
    # Deep enough in the canonical block — price and release now.
    gross_ait = Decimal(str(row["amount_ait"]))
    estimate = await calculate_eth_amount(gross_ait)
    if not estimate:
        logger.error("Failed to calculate ETH amount for withdrawal %s", ait_tx_hash)
        return None
    amount_eth = estimate["amount_eth"]
    # Store the priced legs before releasing — the row carried
    # amount_eth=0 while it waited for depth.
    update_withdrawal_pricing(
        ait_tx_hash,
        fee_ait=estimate["fee_ait"],
        net_ait=estimate["net_ait"],
        amount_eth=amount_eth,
    )
    # update_withdrawal_status COALESCEs error — clear it with "".
    # The row was 'awaiting_depth' at read; the release intent then
    # CASes on the 'pending' this write just recorded (#1918).
    pending = update_withdrawal_status(
        ait_tx_hash,
        "pending",
        error="",
        expected_statuses={row["status"]},
    )
    if not pending:
        # CAS lost — the row moved on since the snapshot; releasing
        # now would pay a state nobody owns.
        logger.warning("Withdrawal %s 'pending' write lost CAS — row moved on; release skipped", ait_tx_hash)
        return None
    return cast(Decimal, amount_eth)


async def _drain_awaiting_depth(head_height: int) -> dict[str, int]:
    """Re-check 'awaiting_depth' rows against the canonical chain.

    A row deep enough moves to 'pending' and releases; a tx that vanished
    from the chain is 'orphaned' (the reorg un-burned the AIT — no refund);
    a tx re-sealed elsewhere restarts its depth wait on the new position.
    """
    drained = {"released": 0, "orphaned": 0, "still_waiting": 0}
    for row in get_awaiting_depth_withdrawals():
        ait_tx_hash = row["ait_tx_hash"]
        try:
            canonical = await _fetch_withdraw_tx(ait_tx_hash)
            verdict, orphan_reason = canonical_recheck_verdict(canonical)
            if verdict == "orphaned":
                # #1916: a vanished or failed-sealed canonical leg — the
                # burn never applied; orphan, never release, never refund.
                update_withdrawal_status(
                    ait_tx_hash,
                    "orphaned",
                    error=orphan_reason,
                    expected_statuses={row["status"]},
                )
                drained["orphaned"] += 1
                logger.error("Withdrawal %s orphaned — %s", ait_tx_hash, orphan_reason)
                continue
            if verdict == "pending":
                # #2920: pooled but unsealed — a reorged-out tx awaiting
                # re-seal; keep waiting, never orphan a live payout.
                drained["still_waiting"] += 1
                continue
            # verdict == "confirmed" implies a sealed view.
            canon_height = canonical.get("block_height") if canonical else None
            canon_hash = canonical.get("block_hash") if canonical else None
            amount_eth = await _awaiting_row_pricing_and_gate(row, head_height, canon_height, canon_hash)
            if amount_eth is None:
                drained["still_waiting"] += 1
                continue
            await _release_eth_for_withdrawal(
                row["id"], ait_tx_hash, row["eth_address"], amount_eth, expected_statuses={"pending"}
            )
            drained["released"] += 1
        except ReserveUnknownError:
            # #3072: pre-flight reserve fault — the row just CAS'd to
            # 'pending' and stays there for the pending-release drain.
            # Every remaining row hits the same unreadable reserve, so
            # stop the pass rather than erroring row by row.
            drained["still_waiting"] += 1
            break
        except ReserveQueuedError:
            # #3331: cap/reserve gate parked the row 'insufficient_reserve'
            # — the pending-release drain owns it from here. Per-row
            # amounts differ, so smaller rows may still fit.
            drained["still_waiting"] += 1
            continue
        except _OPS_ERRORS as e:
            drained["still_waiting"] += 1
            logger.error("Awaiting-depth drain failed for withdrawal %s: %s", ait_tx_hash, e)
            # #3327/#3328: the failure happened before any release intent
            # persisted — a transient RPC/price/DB fault, not a release
            # outcome. Resolving would read 'no intent' as proven not_sent
            # and refund a burn that may still be shallow or reorgable.
            # Leave the row; the next poll re-runs the whole gate.
            if not _withdrawal_release_intent_recorded(ait_tx_hash):
                continue
            try:
                await _resolve_release_failure(ait_tx_hash, row["from_address"], Decimal(str(row["amount_ait"])), e)
            except Exception as e2:  # noqa: BLE001 - containment: a failed drain row must not kill the pass
                logger.error("Post-drain release-failure resolution also failed for %s: %s", ait_tx_hash, e2)
    return drained


async def _drain_pending_releases() -> dict[str, int]:
    """Re-drive priced 'pending' withdrawals whose release never ran.

    #3072: a ReserveUnknownError — or a crash between the priced insert
    # and the release — leaves the row 'pending': ledgered, reserve-counted,
    # but with no re-drive it would sit forever. Each poll retries the
    # release; an unknown reserve aborts the pass (every row fails the
    # same gate) and any other failure resolves exactly like a fresh
    # release attempt.
    """
    drained = {"released": 0, "still_waiting": 0}
    for row in get_pending_release_withdrawals():
        amount_eth = Decimal(str(row["amount_eth"] or 0))
        if amount_eth <= 0:
            drained["still_waiting"] += 1
            continue
        try:
            await _release_eth_for_withdrawal(
                row["id"],
                row["ait_tx_hash"],
                row["eth_address"],
                amount_eth,
                # #3328: 'insufficient_reserve' rows re-drive here too —
                # the CAS must predicate on the status the row holds.
                expected_statuses={row["status"]},
            )
            drained["released"] += 1
        except ReserveUnknownError:
            # Same unreadable reserve gates every row — fail the pass
            # closed; the critical log already fired in _reserve_unknown.
            drained["still_waiting"] += 1
            break
        except ReserveQueuedError:
            # #3331: still over a cap/window — stays 'insufficient_reserve'
            # (or re-parked there) for a later poll; per-row amounts
            # differ, so smaller rows may still fit.
            drained["still_waiting"] += 1
            continue
        except _OPS_ERRORS as e:
            drained["still_waiting"] += 1
            logger.error("Pending-release drain failed for withdrawal %s: %s", row["ait_tx_hash"], e)
            # #3327/#3328: same pre-intent guard as the awaiting-depth
            # drain — a transient fault before the intent persisted is not
            # a release outcome; the row stays 'pending'/'insufficient_reserve'
            # for retry.
            if not _withdrawal_release_intent_recorded(row["ait_tx_hash"]):
                continue
            try:
                await _resolve_release_failure(row["ait_tx_hash"], row["from_address"], Decimal(str(row["amount_ait"])), e)
            except Exception as e2:  # noqa: BLE001 - containment: a failed drain row must not kill the pass
                logger.error("Post-drain release-failure resolution also failed for %s: %s", row["ait_tx_hash"], e2)
    return drained


async def poll_withdrawals_once() -> dict[str, Any]:
    """Run a single withdrawal poll cycle."""
    if not BRIDGE_ENABLED or not WITHDRAW_ENABLED:
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": "bridge/withdraw not enabled"}
    if not release_lane_role_allows():
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": "not the hub role (#3336)"}
    if not ETH_WALLET_ADDRESS:
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": "ETH_WALLET_ADDRESS not set"}

    _ensure_db()

    key, error = _validate_release_key()
    if not key:
        logger.error("Withdrawal monitor disabled: %s", error)
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": error}

    # Re-verify rows left mid-flight by a crash or restart before scanning
    # for new withdrawals — the same on-chain checks decide their fate.
    try:
        resume = await _resume_unfinished_releases()
        if any(resume.values()):
            logger.info("Release resume pass: %s", resume)
    except Exception as e:  # noqa: BLE001 - resume pass containment — logged, retried next poll
        logger.error("Release resume pass failed: %s", e)

    # F3: seal depth — never release on a tip-block withdraw. An unreadable
    # head fails closed: nothing new is processed this poll.
    try:
        head_height = await _fetch_chain_head_height()
    except Exception as e:  # noqa: BLE001 - head fetch containment — no head, no release
        poll_log = logger.warning if is_transient_rpc_error(e) else logger.error
        poll_log("Could not fetch chain head — skipping withdraw scan this poll: %s", e)
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": f"chain head unavailable: {e}"}
    if head_height is None:
        logger.error("Chain head height missing — skipping withdraw scan this poll")
        return {"scanned": 0, "recorded": 0, "skipped": True, "reason": "chain head unavailable"}

    await _run_release_drains(head_height)

    return await _scan_withdraw_transactions(head_height)


async def _run_release_drains(head_height: int) -> None:
    """Awaiting-depth promotion, then pending-release retries.

    Each pass is contained: a failed drain logs and the next poll
    retries — it must never take down the scan or the monitor loop.
    """
    try:
        drained = await _drain_awaiting_depth(head_height)
        if any(drained.values()):
            logger.info("Awaiting-depth drain: %s", drained)
    except Exception as e:  # noqa: BLE001 - drain containment — logged, retried next poll
        logger.error("Awaiting-depth drain failed: %s", e)

    try:
        pending_drained = await _drain_pending_releases()
        if any(pending_drained.values()):
            logger.info("Pending-release drain: %s", pending_drained)
    except Exception as e:  # noqa: BLE001 - drain containment — logged, retried next poll
        logger.error("Pending-release drain failed: %s", e)


async def _scan_withdraw_transactions(head_height: int) -> dict[str, Any]:
    """Page backwards through BRIDGE_WITHDRAW history until a page is
    fully-known (dedupe by ait_tx_hash row), the persisted scan cursor is
    consumed, or history is exhausted — bounded at _MAX_PAGES_PER_POLL
    pages per poll.

    #2918/AUDIT-MONEY-69: an all-known page only proves the region above it
    is ledgered — it says nothing about rows below the last scan's stop
    point. The scan therefore persists its deepest ``before_id`` in
    ``bridge_monitor_state``: a mid-scan RPC failure or the page cap leaves
    a contiguous unscanned tail, and the next poll jumps straight to the
    persisted cursor instead of stranding the tail behind an all-duplicate
    first page. A backlog deeper than one poll's page budget drains over
    subsequent polls the same way. The cursor is rewritten on every exit —
    including an exception mid-scan — so the resume point always reflects
    the deepest fully-processed page.
    """
    scanned = 0
    recorded = 0
    outcomes: dict[str, int] = {}
    owed = get_withdraw_scan_cursor()
    cursor = owed
    before_id: int | None = None
    try:
        for _page in range(_MAX_PAGES_PER_POLL):
            transactions = await get_bridge_withdraw_transactions(before_id=before_id)
            if not transactions:
                cursor = None
                break
            scanned += len(transactions)
            all_known, page_recorded = await _scan_withdraw_page(transactions, head_height, outcomes)
            recorded += page_recorded
            ids = [t["transaction_id"] for t in transactions if isinstance(t.get("transaction_id"), int)]
            if not ids:
                cursor = None
                break
            page_min = min(ids)
            if all_known:
                if owed is None:
                    cursor = None
                    break
                # The whole page is already ledgered: everything between here
                # and the persisted cursor is known too — jump straight to
                # the owed backlog point instead of paging the duplicate
                # middle. `cursor` tracks the deepest point still owed, so a
                # failure on the next fetch resumes exactly here.
                before_id = owed
                owed = None
                if cursor is None or before_id < cursor:
                    cursor = before_id
                continue
            if len(transactions) < _WITHDRAW_PAGE_SIZE:
                cursor = None
                break
            before_id = page_min
            if cursor is None or page_min < cursor:
                cursor = page_min
        else:
            logger.error(
                "Withdraw scan hit the %d-page cap (%d rows) with backlog remaining — resuming at transaction_id %s next poll",
                _MAX_PAGES_PER_POLL,
                scanned,
                cursor,
            )
    finally:
        set_withdraw_scan_cursor(cursor)

    return {"scanned": scanned, "recorded": recorded, "skipped": False, **outcomes}


async def _scan_withdraw_page(
    transactions: list[dict[str, Any]], head_height: int, outcomes: dict[str, int]
) -> tuple[bool, int]:
    """Process one fetched page of BRIDGE_WITHDRAW rows.

    Returns ``(all_known, recorded)`` — all_known is True only when every
    row deduped against the ledger, recorded counts rows that produced a
    ledger entry this page. Per-row failures are contained and counted as
    ``error`` outcomes so one poisoned row cannot abort the page.
    """
    all_known = True
    recorded = 0
    for tx in transactions:
        try:
            outcome = await _process_withdrawal(tx, head_height)
        except _OPS_ERRORS as e:
            outcome = "error"
            logger.error("Error processing withdrawal tx %s: %s", tx.get("tx_hash", ""), e)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if outcome in ("released", "awaiting_depth", "rejected", "orphaned"):
            recorded += 1
        if outcome != "duplicate":
            all_known = False
    return all_known, recorded


async def withdrawal_monitor_loop() -> None:
    """Main loop for the AIT->ETH withdrawal monitor."""
    if not BRIDGE_ENABLED or not WITHDRAW_ENABLED:
        logger.info("Withdrawal monitoring disabled")
        return
    if not release_lane_role_allows():
        logger.info(
            "Withdrawal monitoring disabled — BLOCKCHAIN_MODE=%r, release lanes are hub-only (#3336)",
            os.getenv("BLOCKCHAIN_MODE"),
        )
        return
    if not ETH_WALLET_ADDRESS:
        logger.info("Withdrawal monitoring disabled (ETH_WALLET_ADDRESS not set)")
        return

    _ensure_db()
    logger.info("Starting AIT->ETH withdrawal monitor")
    logger.info("Withdrawal poll interval: %ss", WITHDRAW_POLL_INTERVAL)

    while True:
        if not _withdraw_polling_enabled:
            logger.info("Withdrawal auto-poll disabled, sleeping")
            await asyncio.sleep(1)
            continue

        try:
            summary = await poll_withdrawals_once()
            if not summary.get("skipped"):
                # INFO on activity (a recorded row or any outcome bucket),
                # DEBUG on a routine empty sweep — see bridge_monitor.py.
                quiet_keys = {"scanned", "recorded", "skipped", "duplicate", "still_open", "reason"}
                did_work = summary.get("recorded", 0) > 0 or any(
                    count for key, count in summary.items() if key not in quiet_keys
                )
                log = logger.info if did_work else logger.debug
                log("Withdrawal poll completed: %s", summary)
        except _OPS_ERRORS as e:
            logger.error("Error in withdrawal monitor loop: %s", e)

        for _ in range(WITHDRAW_POLL_INTERVAL):
            if not _withdraw_polling_enabled:
                break  # type: ignore[unreachable]
            await asyncio.sleep(1)


def start_withdrawal_monitoring() -> asyncio.Task[None] | None:
    """Start the withdrawal monitor as an asyncio task."""
    if not BRIDGE_ENABLED or not WITHDRAW_ENABLED:
        return None
    if not release_lane_role_allows():
        logger.info(
            "Withdraw monitor not started — BLOCKCHAIN_MODE=%r, release lanes are hub-only (#3336)",
            os.getenv("BLOCKCHAIN_MODE"),
        )
        return None

    try:
        task = create_task_with_logging(withdrawal_monitor_loop(), name="bridge_withdraw_monitor")
        return task
    except RuntimeError:
        logger.debug("No event loop running; starting withdrawal monitor in a thread", exc_info=True)
        import threading

        def _run_sync() -> None:
            asyncio.run(withdrawal_monitor_loop())

        monitor_thread = threading.Thread(target=_run_sync, daemon=True)
        monitor_thread.start()
        return None


def set_withdraw_polling_enabled(enabled: bool) -> None:
    global _withdraw_polling_enabled
    _withdraw_polling_enabled = enabled
