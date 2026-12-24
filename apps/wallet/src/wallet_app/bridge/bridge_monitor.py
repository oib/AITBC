"""
ETH-AIT Bridge Monitor
Polls Ethereum RPC for incoming ETH transactions to the bridge wallet address.
"""

import asyncio
import json
import os
import sqlite3
import threading
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.network import SharedHttpClient
from aitbc.utils import ait_to_units, resolve_secret, units_to_ait
from aitbc.utils.chain_id import resolve_chain_id

from aitbc.crypto.signature_recovery import canonical_address

from .bridge_db import (
    claim_deposit_mint,
    get_deposit_by_id,
    get_deposit_by_tx_hash,
    get_deposit_scan_cursor,
    get_monitor_state,
    get_verified_mint_rows,
    init_db,
    insert_deposit,
    insert_exchange_prepay_deposit,
    set_deposit_scan_cursor,
    set_monitor_state,
    sum_pending_mint_ait,
    update_deposit_status,
    update_deposit_tx_hash,
)
from .price_api import calculate_ait_amount
from .url_redact import redact_text
from wallet_app.rpc_parse import parse_account_balance, require_account_nonce
from aitbc_errors import AITBCError

logger = get_logger(__name__)

# Expected failure surface below: ETH/EVM RPC HTTP I/O (httpx via
# SharedHttpClient), lazy eth_*/crypto imports (ImportError), sqlite
# bridge-store errors, JSON/Decimal decode, and data-shape errors.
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
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus the eth_keys/eth_utils signature-failure types.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``BadSignature``/``ValidationError`` can only be raised by a
    call that already imported the eth stack (the signing paths below
    lazy-import it) — so resolving the types here keeps eth_keys/eth_utils/
    eth_hash out of this module's import graph (#3884). Import failure
    degrades to the base tuple, matching an environment without the optional
    eth deps installed.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from eth_keys.exceptions import BadSignature
            from eth_utils.exceptions import ValidationError as EthValidationError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (BadSignature, EthValidationError)
    return _ops_error_types_cache


# Configuration
ETH_RPC_URL = os.getenv("ETH_RPC_URL", "https://eth.llamarpc.com")
ETH_WALLET_ADDRESS = os.getenv("ETH_WALLET_ADDRESS", "")
POLL_INTERVAL = int(os.getenv("BRIDGE_POLL_INTERVAL", "30"))  # seconds
if POLL_INTERVAL <= 0:
    # <=0 makes the sleep loop below a busy-spin against the ETH RPC (#3321).
    raise ValueError(f"BRIDGE_POLL_INTERVAL must be a positive integer, got {POLL_INTERVAL}")
BRIDGE_ENABLED = os.getenv("BRIDGE_ENABLED", "false").lower() == "true"
# The wallet's embedded ETH-deposit watcher is a legacy duplicate of the
# dedicated aitbc-bridge-monitor service — two monitors pay deposits twice.
# It stays off unless explicitly enabled, and it should never hold a payout
# key (see the key-split plan).
DEPOSIT_MONITOR_ENABLED = os.getenv("BRIDGE_DEPOSIT_MONITOR_ENABLED", "false").lower() == "true"
# The withdraw-lane duplicates that used to live here were dead constants —
# the live copies are in bridge_withdraw_monitor, which parses them lazily
# and validates them at startup (#3339). The #3357 single-live-copy pin
# string-matches this file, so the retired names are not spelled out here.

BLOCKCHAIN_RPC_URL = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
GENESIS_WALLET_ADDRESS = os.getenv("GENESIS_WALLET_ADDRESS", "")
GENESIS_WALLET_PRIVATE_KEY = resolve_secret("GENESIS_WALLET_PRIVATE_KEY")
# #3312: ETH-side sender allowlist whose inflows are operator float
# top-ups, not customer deposits — mirrors aitbc-bridge-monitor's
# BRIDGE_FUNDING_SOURCES. Case-insensitive on both sides.
_FUNDING_SOURCES = frozenset(a.strip().lower() for a in os.getenv("BRIDGE_FUNDING_SOURCES", "").split(",") if a.strip())
MIN_ETH_DEPOSIT = Decimal(os.getenv("MIN_ETH_DEPOSIT", "0.001"))


# #3314 auto-mint caps — the same env names and defaults as the dedicated
# bridge-monitor's #2828 payout policy, applied to the genesis mint
# account's AIT float: a single mint may not exceed
# BRIDGE_MAX_PAYOUT_FRACTION of the *available* float (balance minus AIT
# committed to other non-terminal wallet mint rows, minus one fee
# headroom) nor the absolute BRIDGE_MAX_PAYOUT_AIT ceiling; the stricter
# binds. Non-finite env values are rejected here rather than downstream —
# Decimal("NaN") would raise InvalidOperation inside every comparison and
# Decimal("Infinity") would overflow ait_to_units (#2822 precedent).
def _parse_mint_payout_caps() -> tuple[Decimal, Decimal | None]:
    try:
        fraction = Decimal(os.getenv("BRIDGE_MAX_PAYOUT_FRACTION", "0.5"))
    except ArithmeticError:
        fraction = Decimal("0.5")
    if not fraction.is_finite() or not (Decimal(0) < fraction <= Decimal(1)):
        logger.warning(
            "BRIDGE_MAX_PAYOUT_FRACTION %s outside (0,1] — falling back to 0.5; "
            "a misconfigured cap must not silently disable a safety control",
            fraction,
        )
        fraction = Decimal("0.5")
    max_payout_ait: Decimal | None = None
    raw_abs = os.getenv("BRIDGE_MAX_PAYOUT_AIT", "")
    if raw_abs:
        try:
            parsed_abs = Decimal(raw_abs)
            if parsed_abs.is_finite() and parsed_abs > 0:
                max_payout_ait = parsed_abs
            elif not parsed_abs.is_finite():
                logger.warning("BRIDGE_MAX_PAYOUT_AIT %s not finite — ignored", raw_abs)
            else:
                logger.warning("BRIDGE_MAX_PAYOUT_AIT %s not positive — ignored", raw_abs)
        except ArithmeticError:
            logger.warning("BRIDGE_MAX_PAYOUT_AIT %r unparseable — ignored", raw_abs)
    return fraction, max_payout_ait


_MINT_MAX_PAYOUT_FRACTION, _MINT_MAX_PAYOUT_AIT = _parse_mint_payout_caps()
_MINT_FEE_AIT = Decimal("0.01")
_MINT_MEMPOOL_LIMIT = 500
_VERIFIED_MINT_DRAIN_LIMIT = 50

_db_initialized = False
_bridge_polling_enabled: bool = True
_bridge_monitor_task: asyncio.Task[None] | None = None
_bridge_monitor_thread: threading.Thread | None = None
_LAST_SCANNED_BLOCK: int | None = None
# #4235: first block owed by the current/last scan window — the rollback
# hold for a watcher that has no cursor yet (fresh bootstrap).
_LAST_WINDOW_START: int | None = None

# Persisted auto-poll toggle (#3321) — survives restart via the shared
# bridge_monitor_state channel. Loaded lazily by monitor_loop so a status
# read never creates the ledger DB as a side effect.
_POLLING_STATE_KEY = "wallet_deposit_auto_poll"
_polling_pref_loaded = False


def _ensure_db() -> None:
    """Initialize the bridge database exactly once per process."""
    global _db_initialized
    if not _db_initialized:
        init_db()
        _db_initialized = True


def _load_polling_pref() -> None:
    """Restore the persisted auto-poll toggle once per process (#3321)."""
    global _bridge_polling_enabled, _polling_pref_loaded
    if _polling_pref_loaded:
        return
    _polling_pref_loaded = True
    try:
        _ensure_db()
        raw = get_monitor_state(_POLLING_STATE_KEY)
        if raw is not None:
            _bridge_polling_enabled = raw == "true"
            logger.info("Bridge auto-poll restored from ledger state: %s", _bridge_polling_enabled)
    # the pref is best-effort; the default stands
    except Exception as e:  # noqa: BLE001
        logger.debug("bridge auto-poll state read failed: %s", e)


def is_bridge_polling_enabled() -> bool:
    """Return the auto-poll toggle state (not whether a watcher runs —
    see ``bridge_auto_poll_active``)."""
    return _bridge_polling_enabled


def bridge_auto_poll_active() -> bool:
    """True only when auto-poll is actually running: toggle on AND a live
    monitor task/thread (#3321 — the fleet default has no watcher, so the
    bare toggle used to misreport ``auto_poll: true``)."""
    if not _bridge_polling_enabled:
        return False
    task_alive = _bridge_monitor_task is not None and not _bridge_monitor_task.done()
    thread_alive = _bridge_monitor_thread is not None and _bridge_monitor_thread.is_alive()
    return task_alive or thread_alive


def set_bridge_polling_enabled(enabled: bool) -> bool:
    """Enable or disable the automatic bridge polling loop at runtime.

    Persists the toggle to ``bridge_monitor_state`` so a restart does not
    silently re-enable polling (#3321); the in-memory value stays
    authoritative when the ledger write fails.
    """
    global _bridge_polling_enabled, _polling_pref_loaded
    _bridge_polling_enabled = enabled
    _polling_pref_loaded = True
    logger.info("Bridge auto-poll %s", "enabled" if enabled else "disabled")
    try:
        _ensure_db()
        set_monitor_state(_POLLING_STATE_KEY, "true" if enabled else "false")
    # the toggle must not fail on a ledger write
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not persist bridge auto-poll state: %s", e)
    return _bridge_polling_enabled


def _canonical_address(address: str) -> str | None:
    """Normalize a 0x address to its canonical EIP-55 form.

    Strict EVM check (#3323): the lenient ``canonical_address`` plus a
    0x/42-length test accepted ``0x`` + 40 non-hex chars, so a junk
    recipient parsed "successfully" and only failed later at mint time.
    Legacy ait1/aitbc1 spellings are rejected.
    """
    if not address:
        return None
    try:
        return canonical_address(address, strict=True)
    except ValueError:
        return None


def _parse_exchange_deposit_tag(tx_input: str | None) -> str | None:
    """The exchange-prepay tag — ``EXCHANGE_DEPOSIT:<addr>`` as UTF-8 in the
    tx input data. The order-placement funding instruction shows the buyer
    exactly this tag, so the prefix match is case-insensitive on the tag but
    the address text is returned verbatim (the settlement monitor
    canonicalizes and validates it)."""
    if not tx_input or tx_input == "0x":
        return None
    try:
        data = tx_input[2:] if tx_input.startswith("0x") else tx_input
        if len(data) % 2:
            data = "0" + data
        decoded = bytes.fromhex(data).decode("utf-8").strip()
    except (ValueError, UnicodeDecodeError):
        return None
    if decoded.upper().startswith("EXCHANGE_DEPOSIT:"):
        return decoded.split(":", 1)[1].strip() or None
    return None


def _parse_recipient_from_input(tx_input: str | None) -> str | None:
    """Extract an AIT/EVM address from the transaction input data field."""
    if not tx_input or tx_input == "0x":
        return None
    try:
        data = tx_input[2:] if tx_input.startswith("0x") else tx_input
        if len(data) % 2:
            data = "0" + data
        decoded_bytes = bytes.fromhex(data)
    except ValueError:
        return None

    # First try UTF-8 decoding (website encodes the AIT address as UTF-8 hex).
    try:
        decoded = decoded_bytes.decode("utf-8").strip()
        if decoded:
            canonical = _canonical_address(decoded)
            if canonical:
                return canonical
    except UnicodeDecodeError:
        pass

    # Fallback: raw 20 bytes (40 hex chars)
    if len(decoded_bytes) == 20:
        return "0x" + decoded_bytes.hex()

    return None


def _hex_quantity(value: int) -> str:
    """Return a positive integer as a 0x-prefixed hex quantity."""
    return hex(value)


def _normalize_eth_tx(tx: dict[str, Any]) -> dict[str, Any]:
    """Ensure the fields the bridge monitor uses are plain hex strings."""

    def _to_hex(v: Any) -> str:
        if isinstance(v, bytes):
            return "0x" + v.hex()
        if isinstance(v, int):
            return hex(v)
        return str(v)

    return {
        "hash": _to_hex(tx.get("hash")),
        "from": _to_hex(tx.get("from")),
        "to": _to_hex(tx.get("to")),
        "value": _to_hex(tx.get("value")),
        "input": _to_hex(tx.get("input") or tx.get("data")),
    }


async def _post_eth_rpc(payload: Any, timeout: float) -> httpx.Response:
    """POST to ETH_RPC_URL, retrying briefly on transient transport errors.

    Sepolia/Infura occasionally drops a single connection attempt (~1% of
    polls observed in practice) that succeeds again a moment later -- retry
    twice with a short backoff before letting the caller's except-block log
    it as a real failure.
    """
    delays = (0.5, 1.5)
    last_exc: httpx.TransportError | None = None
    for attempt in range(len(delays) + 1):
        try:
            return await SharedHttpClient.post(ETH_RPC_URL, json=payload, timeout=timeout)
        except httpx.TransportError as e:
            last_exc = e
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
    if last_exc is None:
        raise RuntimeError("HTTP retry loop exhausted without an error")
    raise last_exc


async def _rpc(method: str, params: list[Any], req_id: int = 1) -> Any:
    """Send a single JSON-RPC request and return the ``result`` field."""
    payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": req_id}
    try:
        response = await _post_eth_rpc(payload, timeout=10.0)
        response.raise_for_status()
    except httpx.HTTPError as e:
        # httpx error text embeds the full request URL — redact it (ETH-15).
        raise RuntimeError(f"{method} request failed: {redact_text(str(e))}") from e
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected response for {method}: {data!r}")
    if "error" in data:
        raise RuntimeError(f"{method} error: {data['error']}")
    return data.get("result")


async def _rpc_batch(payloads: list[dict[str, Any]]) -> dict[int, Any]:
    """Send a JSON-RPC batch and map responses by request ``id``."""
    try:
        response = await _post_eth_rpc(payloads, timeout=30.0)
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise RuntimeError(f"batch request failed: {redact_text(str(e))}") from e
    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Expected JSON-RPC batch response list, got {type(data)}")

    results: dict[int, Any] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        req_id = item.get("id")
        if req_id is None:
            continue
        results[req_id] = item
    return results


def _scan_window_start(confirmed_head: int, lookback: int, reorg_margin: int) -> int:
    """First block owed this poll (#3311).

    The persisted cursor is the owed point — blocks at-or-below it were
    fully scanned by an earlier process, so only a brand-new watcher (no
    cursor anywhere) bootstraps with the configured lookback window.
    Steady state scans only new blocks, overlapping by ``reorg_margin`` so
    a short reorg does not let a deposit slip past us.
    """
    if _LAST_SCANNED_BLOCK is not None:
        return max(0, _LAST_SCANNED_BLOCK - reorg_margin + 1)
    try:
        persisted = get_deposit_scan_cursor()
    except _ops_error_types() as e:
        logger.warning("Deposit scan cursor read failed (%s) — bootstrapping lookback window", e)
        persisted = None
    if persisted is not None:
        return max(0, persisted - reorg_margin + 1)
    return max(0, confirmed_head - lookback + 1)


def _advance_scan_cursor(block: int) -> None:
    """Move the in-memory and persisted scan cursor to ``block``.

    A failed persist only means the next process rescans the overlap —
    dedupe makes that safe — so it never discards already-collected txs.
    """
    global _LAST_SCANNED_BLOCK
    _LAST_SCANNED_BLOCK = block
    try:
        set_deposit_scan_cursor(block)
    except _ops_error_types() as e:
        logger.warning("Deposit scan cursor persist failed: %s", e)


def _cursor_rollback_holds(prev_global: int | None, prev_persisted: int | None) -> tuple[int | None, int | None]:
    """#4235: (memory, persisted) cursor values to restore after an errored
    poll. Steady state restores the pre-scan snapshots. A fresh watcher
    has no cursor anywhere — holding None deleted the persisted cursor,
    so the next poll re-bootstrapped at the NEW head and the lookback
    window slid off the errored deposit. Hold the block before this
    poll's window start instead: the whole range rescans next poll.
    """
    if prev_global is None and prev_persisted is None and _LAST_WINDOW_START is not None:
        hold = max(0, _LAST_WINDOW_START - 1)
        return hold, hold
    return prev_global, prev_persisted


async def _scan_block_window(block_numbers: list[int], target: str) -> tuple[list[dict[str, Any]], bool]:
    """Fetch and filter one batch window; returns (txs, any_block_errored)."""
    batch_payloads = [
        {
            "jsonrpc": "2.0",
            "method": "eth_getBlockByNumber",
            "params": [_hex_quantity(bn), True],
            "id": bn,
        }
        for bn in block_numbers
    ]
    batch_results = await _rpc_batch(batch_payloads)
    relevant_txs: list[dict[str, Any]] = []
    any_error = False
    for bn in block_numbers:
        # #3311: a missing batch item must not read as an empty block —
        # .get(bn) (no default) keeps "absent" distinguishable from
        # "present with result null"; both are errors below.
        if _collect_block_txs(batch_results.get(bn), bn, target, relevant_txs):
            any_error = True
    return relevant_txs, any_error


async def get_eth_transactions(address: str) -> list[dict[str, Any]]:
    """
    Fetch recent transactions for an Ethereum address using RPC.

    Uses a JSON-RPC batch to fetch the block range in a single HTTP POST, and
    only scans blocks newer than the last successful poll (plus a small reorg
    margin). This avoids the previous one-request-per-block burst every cycle.
    """
    global _LAST_WINDOW_START
    lookback = int(os.getenv("BRIDGE_ETH_LOOKBACK_BLOCKS", "10"))
    if lookback < 1:
        lookback = 1
    reorg_margin = int(os.getenv("BRIDGE_ETH_REORG_MARGIN", "2"))
    if reorg_margin < 0:
        reorg_margin = 0
    # #2862: only scan blocks buried BRIDGE_CONFIRMATIONS deep — the same
    # head-minus-confirmations gate the dedicated bridge-monitor applies.
    # A deposit in a reorged-out tip block must never mint unbacked AIT.
    confirmations = int(os.getenv("BRIDGE_CONFIRMATIONS", "3"))
    if confirmations < 0:
        confirmations = 0

    try:
        latest_hex = await _rpc("eth_blockNumber", [], req_id=0)
        latest = int(latest_hex, 16)
        confirmed_head = max(0, latest - confirmations)

        start = _scan_window_start(confirmed_head, lookback, reorg_margin)
        # #4235: remember the owed window start — a cursor rollback on a
        # fresh watcher (no prior cursor anywhere) holds THIS block minus
        # one, not None, so the errored range is rescanned next poll.
        _LAST_WINDOW_START = start

        # #3311: NO lookback clamp — after an outage or restart every block
        # newer than the cursor is owed; clamping used to skip them
        # permanently. Per-poll work is bounded instead: scan at most
        # BRIDGE_ETH_MAX_BLOCKS_PER_POLL blocks oldest-first and let the
        # cursor advance only over fully-scanned blocks, so a backlog
        # drains over subsequent polls instead of dropping deposits.
        max_blocks = int(os.getenv("BRIDGE_ETH_MAX_BLOCKS_PER_POLL", "500"))
        if max_blocks < 1:
            max_blocks = 1
        scan_end = min(confirmed_head, start + max_blocks - 1)

        block_numbers = list(range(start, scan_end + 1))
        if not block_numbers:
            _advance_scan_cursor(confirmed_head)
            return []

        relevant_txs, any_error = await _scan_block_window(block_numbers, address.lower())
        if not any_error:
            _advance_scan_cursor(scan_end)
        return relevant_txs
    except _ops_error_types() as e:
        logger.error("Error fetching ETH transactions: %s", e)
        return []


def _collect_block_txs(item: Any, bn: int, target: str, relevant_txs: list[dict[str, Any]]) -> bool:
    """Append the target-address txs from one ``eth_getBlockByNumber`` batch
    item to ``relevant_txs``; returns True when the item itself errored."""
    if not isinstance(item, dict):
        logger.warning("Missing block response for block %s", bn)
        return True
    if "error" in item:
        logger.error("eth_getBlockByNumber(%s) error: %s", bn, item["error"])
        return True

    block_data = item.get("result")
    if not isinstance(block_data, dict) or not block_data:
        # #3311: result:null/absent is NOT an empty block — the node failed
        # to produce it. Count as an error so the cursor holds and the
        # block is retried next poll instead of being skipped forever.
        logger.error("eth_getBlockByNumber(%s) returned no usable block result: %r", bn, block_data)
        return True

    transactions = block_data.get("transactions") or []
    for tx in transactions:
        if not isinstance(tx, dict):
            continue
        to_address = tx.get("to") or ""
        if str(to_address).lower() == target:
            relevant_txs.append(_normalize_eth_tx(tx))
    return False


async def process_transaction(tx: dict[str, Any]) -> str:
    """Process a single ETH transaction and record it as a deposit.

    Returns the outcome (#3311):

    - ``'recorded'`` — a new 'pending' deposit row was written.
    - ``'duplicate'`` — a ledger row already exists; nothing owed.
    - ``'skipped'`` — not a deposit (below the dust floor, malformed).
    - ``'failed'`` — a terminal 'failed' ledger row was written for a
      permanently unprocessable deposit; the tx is owed no more.
    - ``'error'`` — NOTHING durable was written (price outage, DB fault);
      the caller holds the scan cursor so the tx is retried next poll
      instead of vanishing past it.
    """
    tx_hash = tx.get("hash", "")
    from_address = tx.get("from") or ""

    if not tx_hash:
        logger.error("ALERT: ETH tx with no hash cannot be ledgered: %s", tx)
        return "skipped"

    # Parse ETH amount (hex wei to ETH)
    value_hex = tx.get("value") or "0x0"
    try:
        value_wei = int(value_hex, 16)
    except ValueError:
        logger.warning("Skipping tx %s with non-hex value: %s", tx_hash, value_hex)
        return "skipped"
    amount_eth = Decimal(value_wei) / Decimal(10**18)  # Convert wei to ETH

    # #3312: operator funding sources are float top-ups, not deposits —
    # ledger them terminal so no poll can mint them. Mirrors
    # aitbc-bridge-monitor's FUNDING lane; the wallet vocabulary cannot
    # write 'funding' (monitor-only, #1919) so the row lands 'failed'
    # with the reason in error_message. Checked before the dust floor and
    # the exchange tag: a top-up is owed nothing at any size.
    funding_outcome = _funding_source_outcome(tx_hash, from_address, amount_eth)
    if funding_outcome is not None:
        return funding_outcome

    # Exchange-prepay lane (ETH-8 phase 3): an EXCHANGE_DEPOSIT tag routes
    # the ETH to the buyer's prepaid exchange balance via the settlement
    # monitor — it must never take the AIT mint path. Recorded atomically
    # as 'exchange_prepay' so no poll can pick it up as a payout. The tag
    # is explicit user intent and owes no payout, so it bypasses the dust
    # floor. Flag-off leaves the old path untouched: the tag fails
    # recipient parsing and the deposit lands FAILED as before.
    tx_input = tx.get("input") or tx.get("data") or "0x"
    exchange_tag = (
        _parse_exchange_deposit_tag(tx_input) if os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() == "true" else None
    )

    if amount_eth < MIN_ETH_DEPOSIT and exchange_tag is None:
        logger.info("Skipping tx %s: %s ETH below minimum %s", tx_hash, amount_eth, MIN_ETH_DEPOSIT)
        return "skipped"

    # Check if already recorded
    existing = get_deposit_by_tx_hash(tx_hash)
    if existing:
        return "duplicate"

    if exchange_tag is not None:
        return _record_exchange_prepay(tx_hash, from_address, amount_eth, exchange_tag)

    # Calculate AIT amount
    amount_ait = await calculate_ait_amount(amount_eth)
    if amount_ait is None:
        # #3311: a price outage is transient — record nothing and report
        # 'error' so the caller holds the scan cursor; the tx is retried
        # next poll instead of dropped with no row.
        logger.error("Failed to calculate AIT amount for tx %s — holding scan cursor", tx_hash)
        return "error"

    # Resolve recipient: tx data only — #3312 removed the WALLET_ADDRESS
    # fallback; an absent or unparseable recipient ledgers 'failed' with
    # an ALERT rather than crediting the operator wallet.
    recipient = _resolve_deposit_recipient(tx_input, tx_hash)
    if recipient is None:
        return _record_failed_deposit(
            tx_hash,
            from_address,
            amount_eth,
            amount_ait,
            "no parseable AIT recipient in tx data",
        )

    # Record deposit
    return await _insert_and_mint_deposit(tx_hash, from_address, amount_eth, amount_ait, recipient)


async def _insert_and_mint_deposit(
    tx_hash: str, from_address: str, amount_eth: Decimal, amount_ait: Decimal, recipient: str
) -> str:
    """Insert the 'pending' deposit row and run auto-mint; returns the
    process_transaction outcome ('recorded'/'duplicate'/'error')."""
    try:
        deposit_id = insert_deposit(
            tx_hash, from_address, amount_eth, amount_ait, recipient=recipient, deposit_address=ETH_WALLET_ADDRESS or None
        )
        logger.info(
            "Recorded deposit %s: %s ETH → %s AIT for %s (tx: %s)",
            deposit_id,
            amount_eth,
            amount_ait,
            recipient,
            tx_hash,
        )
    except ValueError:
        logger.warning("Deposit already exists for tx %s", tx_hash)
        return "duplicate"
    except _ops_error_types() as e:
        # #3311: a DB fault must not drop the tx — 'error' holds the cursor.
        logger.error("Error recording deposit: %s", e)
        return "error"

    await _maybe_auto_mint(deposit_id, recipient, amount_ait)
    return "recorded"


def _funding_source_outcome(tx_hash: str, from_address: str, amount_eth: Decimal) -> str | None:
    """#3312: 'failed'-row outcome for a BRIDGE_FUNDING_SOURCES sender's
    inflow (a float top-up, owed nothing), else None to continue."""
    if not from_address or from_address.lower() not in _FUNDING_SOURCES:
        return None
    return _record_failed_deposit(
        tx_hash,
        from_address,
        amount_eth,
        Decimal("0"),
        "operator funding source (BRIDGE_FUNDING_SOURCES) — float top-up, no payout owed",
    )


def _record_failed_deposit(tx_hash: str, from_address: str, amount_eth: Decimal, amount_ait: Decimal, reason: str) -> str:
    """#3311: ledger a seen-but-unprocessable deposit as 'failed' so the
    scan cursor can advance — the row preserves tx_hash/amounts/recipient
    context for operator reconcile instead of the tx vanishing. Returns
    'failed', 'duplicate' (row appeared concurrently), or 'error' (the
    failure record itself could not be written — caller holds cursor)."""
    try:
        deposit_id = insert_deposit(
            tx_hash,
            from_address,
            amount_eth,
            amount_ait,
            recipient=None,
            deposit_address=ETH_WALLET_ADDRESS or None,
            status="failed",
            error_message=reason,
        )
        logger.error("Recorded FAILED deposit %s for tx %s: %s", deposit_id, tx_hash, reason)
        return "failed"
    except ValueError:
        logger.warning("Deposit already exists for tx %s", tx_hash)
        return "duplicate"
    except _ops_error_types() as e:
        logger.error("Error recording failed deposit for tx %s: %s", tx_hash, e)
        return "error"


def _record_exchange_prepay(tx_hash: str, from_address: str, amount_eth: Decimal, exchange_tag: Any) -> str:
    """Record an EXCHANGE_DEPOSIT-tagged tx as 'exchange_prepay' so no poll
    can pick it up as a payout; returns the process_transaction outcome."""
    try:
        deposit_id = insert_exchange_prepay_deposit(tx_hash, from_address, amount_eth, exchange_tag)
        logger.info(
            "Recorded exchange-prepay deposit %s: %s ETH tagged '%s' (tx: %s)",
            deposit_id,
            amount_eth,
            exchange_tag,
            tx_hash,
        )
        return "recorded"
    except ValueError:
        logger.warning("Deposit already exists for tx %s", tx_hash)
        return "duplicate"
    # record containment — a bad deposit row logs and holds the cursor
    except Exception as e:  # noqa: BLE001
        logger.error("Error recording exchange-prepay deposit %s: %s", tx_hash, e)
        return "error"


def _resolve_deposit_recipient(tx_input: str, tx_hash: str) -> str | None:
    """Recipient for a deposit: parsed from tx input only.

    #3312: the WALLET_ADDRESS fallback is gone — recipient data that is
    absent or not understood (EXCHANGE_DEPOSIT tag with the flag off,
    32-byte ABI-padded address, NUL padding, legacy ait1…) must never
    credit the operator wallet; the caller ledgers the deposit 'failed'
    with an ALERT instead — the same fail-closed rule aitbc-bridge-monitor
    and CLI #2547 apply. None is already logged."""
    recipient = _parse_recipient_from_input(tx_input)
    if recipient:
        return recipient
    logger.error(
        "ALERT: no parseable AIT recipient in tx %s input — deposit will be ledgered FAILED, not credited to WALLET_ADDRESS",
        tx_hash,
    )
    return None


async def _maybe_auto_mint(deposit_id: str, recipient: str, amount_ait: Decimal) -> None:
    """Auto-mint a recorded deposit when genesis wallet credentials exist."""
    if _canonical_address(GENESIS_WALLET_ADDRESS) and GENESIS_WALLET_PRIVATE_KEY:
        try:
            await _mint_deposit(deposit_id, recipient, amount_ait)
        except _ops_error_types() as e:
            logger.error("Auto-mint failed for deposit %s: %s", deposit_id, e)
    else:
        logger.info("Auto-mint skipped: GENESIS_WALLET_ADDRESS/PRIVATE_KEY not configured")


async def _submit_transfer(tx_payload: dict[str, Any]) -> str:
    """POST the signed TRANSFER and return the chain's tx hash.

    Every failure here is post-attempt ambiguity except the pre-connect
    httpx errors (ConnectError/ConnectTimeout/PoolTimeout — the request
    never left the pool), which callers may safely treat as retryable.
    """
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(f"{BLOCKCHAIN_RPC_URL}/rpc/transaction", json=tx_payload)
        response.raise_for_status()
        result = response.json()
    tx_hash = result.get("transaction_hash") or result.get("tx_hash") or ""
    if not tx_hash:
        raise ValueError(f"No tx hash returned: {result}")
    return tx_hash


def _shared_payout_account(genesis_address: str) -> bool | None:
    """True/False when the monitor's published payout account is or isn't
    this mint account; None when the state cannot be read (#4398).

    The two services draw nonces from one account with no cross-service
    serialization when they share it (#2831) — so an unreadable state
    table must fail CLOSED: the caller cannot prove the accounts differ
    and must not mint.
    """
    try:
        payout_account = get_monitor_state("payout_account")
    except sqlite3.Error as e:
        logger.warning("payout_account state read failed: %s", e)
        return None
    return bool(payout_account) and payout_account.lower().removeprefix("0x") == genesis_address.lower().removeprefix("0x")


def _mint_preflight_ok(deposit_id: str, genesis_address: str | None) -> bool:
    """Pre-submit guards for _mint_deposit: a usable genesis address that
    is not the bridge-monitor payout account (#2831 — shared nonce space
    with no cross-service serialization; two signers can collide in the
    mempool and burn each other's envelopes). The monitor publishes its
    payout account in bridge_monitor_state; on a match the row stays
    'pending' — visible to the stranded-row alert — until the operator
    splits the accounts or disables one watcher."""
    if not genesis_address:
        logger.error("GENESIS_WALLET_ADDRESS is not a valid 0x address: %s", GENESIS_WALLET_ADDRESS)
        update_deposit_status(deposit_id, "pending", expected_statuses={"pending"})
        return False
    shared = _shared_payout_account(genesis_address)
    if shared is None:
        # #4398: the monitor state is unreadable — the accounts cannot be
        # proven distinct, so minting could sign from the payout account's
        # nonce space. Skip; the row stays 'pending' for the stranded-row
        # alert until the state DB is readable.
        logger.error(
            "Auto-mint skipped for deposit %s: bridge-monitor payout account unreadable — "
            "cannot prove GENESIS_WALLET_ADDRESS %s is not the shared payout account; "
            "the row stays 'pending'",
            deposit_id,
            genesis_address,
        )
        return False
    if shared:
        logger.error(
            "Auto-mint refused for deposit %s: GENESIS_WALLET_ADDRESS %s is the "
            "bridge-monitor payout account — shared nonce space with no cross-service "
            "serialization. Set a distinct BRIDGE_PAYOUT_ADDRESS or disable one deposit "
            "watcher; the row stays 'pending'",
            deposit_id,
            genesis_address,
        )
        return False
    return True


def _persist_mint_tx_hash(deposit_id: str, tx_hash: str, expected_statuses: set[str]) -> None:
    """#3310: best-effort ``ait_tx_hash`` write for the auto-mint lane.

    A failed write must never abort the caller's state machine — the
    completed-path write retries, and the payload ``deposit_id`` tag
    still binds the transfer on-chain for the CLI resume guard.
    """
    try:
        if not update_deposit_tx_hash(deposit_id, tx_hash, expected_statuses=expected_statuses):
            logger.error(
                "Auto-mint tx hash %s not recorded on deposit %s (statuses %s) — "
                "a later write will retry; deposit_id tag still binds the transfer",
                tx_hash,
                deposit_id,
                sorted(expected_statuses),
            )
    except _ops_error_types() as e:
        logger.error(
            "Auto-mint tx-hash persist failed for deposit %s (%s: %s) — "
            "a later write will retry; deposit_id tag still binds the transfer",
            deposit_id,
            type(e).__name__,
            e,
        )


async def _mint_account_view(address: str) -> tuple[int, int | None]:
    """``(sealed_nonce, balance_units|None)`` for the mint account (#3314).

    The nonce parse stays strict (#3044 — a malformed 200 has no nonce to
    sign at); the balance is best-effort: absent or malformed degrades to
    None so the fraction cap is unevaluated while an absolute
    BRIDGE_MAX_PAYOUT_AIT still binds — the dedicated monitor's
    fail-open-on-balance rule (#2828).
    """
    account_resp = await SharedHttpClient.get(f"{BLOCKCHAIN_RPC_URL}/rpc/account/{address}", timeout=10.0)
    account_data = account_resp.json()
    nonce = require_account_nonce(account_data, context=address)
    return nonce, parse_account_balance(account_data)


def _exceeds_mint_cap(amount_ait: Decimal, balance_units: int | None, *, exclude_deposit_id: str) -> tuple[bool, str]:
    """True when a mint exceeds the #3314 payout caps — the wallet-side
    mirror of the dedicated monitor's ``_exceeds_payout_cap`` (#2828).

    The fraction cap binds ``BRIDGE_MAX_PAYOUT_FRACTION`` of the *available*
    float: balance minus AIT committed to other non-terminal wallet mint
    rows (``exclude_deposit_id`` drops the row being evaluated) minus one
    fee headroom. Without the committed term two ~fraction-sized mints
    both pass while the first TRANSFER is still unsealed. An unreadable
    balance fails open on the fraction only — the absolute
    BRIDGE_MAX_PAYOUT_AIT needs no balance.
    """
    amount_units = Decimal(ait_to_units(amount_ait))
    abs_cap = (
        Decimal(ait_to_units(_MINT_MAX_PAYOUT_AIT))
        if _MINT_MAX_PAYOUT_AIT is not None and _MINT_MAX_PAYOUT_AIT.is_finite()
        else None
    )
    if balance_units is None:
        if abs_cap is not None and amount_units > abs_cap:
            return True, f"{amount_ait} AIT > mint cap {units_to_ait(abs_cap)} AIT (BRIDGE_MAX_PAYOUT_AIT; balance unknown)"
        return False, "balance unknown — fraction cap unevaluated"
    committed_units = Decimal(ait_to_units(sum_pending_mint_ait(exclude_deposit_id)))
    available = Decimal(balance_units) - committed_units - Decimal(ait_to_units(_MINT_FEE_AIT))
    available = max(Decimal(0), available)
    cap = available * _MINT_MAX_PAYOUT_FRACTION
    origin = f"{_MINT_MAX_PAYOUT_FRACTION} of available float"
    if abs_cap is not None and abs_cap < cap:
        cap, origin = abs_cap, "BRIDGE_MAX_PAYOUT_AIT"
    if amount_units > cap:
        return True, (
            f"{amount_ait} AIT > mint cap {units_to_ait(cap)} AIT "
            f"({origin}; float {units_to_ait(balance_units)} AIT, "
            f"{units_to_ait(committed_units)} AIT committed)"
        )
    return False, ""


async def _pending_mint_nonce(sealed_nonce: int, sender: str) -> int:
    """Lowest signable nonce at or above ``sealed_nonce`` that no pending
    mempool transaction from ``sender`` occupies (#3314, the #2395/#2745
    floor semantics the CLI mint uses).

    The sealed account nonce ignores the sender's own in-flight
    TRANSFERs, so back-to-back deposits signed the same slot and the
    second stranded. The floor fills the *lowest* gap rather than jumping
    past the highest pending nonce: apply seals nonces sequentially, so a
    dead entry ahead of a hole must not push the next signature into
    future-nonce territory. A probe miss degrades to the sealed nonce —
    the node's nonce refusal is the backstop and the outcome is a safe
    'failed' park, never a double pay.
    """
    from .bridge_withdraw_shared import pending_mempool_txs

    try:
        pending_txs, probe_error = await pending_mempool_txs(
            SharedHttpClient.get,
            base_url=BLOCKCHAIN_RPC_URL,
            chain_id=resolve_chain_id(),
            limit=_MINT_MEMPOOL_LIMIT,
            sender=sender,
        )
    except _ops_error_types() as e:
        probe_error = e
        pending_txs = None
    if pending_txs is None:
        logger.warning("Mint nonce mempool probe failed for %s: %s — signing at sealed nonce", sender, probe_error)
        return sealed_nonce
    occupied = set()
    for tx in pending_txs:
        if not isinstance(tx, dict):
            continue
        if str(tx.get("from") or tx.get("sender") or "").lower() != sender.lower():
            continue
        nonce = tx.get("nonce")
        if isinstance(nonce, int) and not isinstance(nonce, bool):
            occupied.add(nonce)
    nonce = sealed_nonce
    while nonce in occupied:
        nonce += 1
    return nonce


async def _sealed_mint_tx_hash(deposit_id: str) -> str | None:
    """Sealed TRANSFER carrying ``payload.deposit_id == deposit_id``, or
    None — the wallet-side mirror of the CLI resume guard's sealed half
    (#2545). Used to recover the mint hash for 'verified' rows whose
    best-effort ``ait_tx_hash`` write never landed."""
    try:
        resp = await SharedHttpClient.get(
            f"{BLOCKCHAIN_RPC_URL}/rpc/transactions",
            params={
                "transaction_type": "TRANSFER",
                "sender": GENESIS_WALLET_ADDRESS,
                "limit": 100,
                "chain_id": resolve_chain_id(),
            },
            timeout=10.0,
        )
        txs = resp.json()
    except _ops_error_types() as e:
        logger.warning("Mint tx lookup failed for deposit %s: %s", deposit_id, e)
        return None
    for tx in txs if isinstance(txs, list) else []:
        if not isinstance(tx, dict):
            continue
        payload = tx.get("payload") or {}
        if payload.get("deposit_id") == deposit_id and tx.get("tx_hash"):
            return str(tx["tx_hash"])
    return None


async def _resolve_mint_tx_hash(row: dict[str, Any]) -> str | None:
    """The mint tx_hash for a 'verified' row: the recorded ``ait_tx_hash``
    wins; otherwise find the sealed mint by its on-chain ``deposit_id``
    tag (pre-#3310 rows and lost best-effort hash writes). None means no
    sealed match is provable — the row stays 'verified' rather than risk
    re-minting on an unproven absence."""
    tx_hash = row.get("ait_tx_hash")
    if tx_hash:
        return str(tx_hash)
    deposit_id = str(row["id"])
    found = await _sealed_mint_tx_hash(deposit_id)
    if not found:
        return None
    _persist_mint_tx_hash(deposit_id, found, {"verified", "minting"})
    return found


def _mint_seal_verdict(body: Any) -> str:
    """'confirmed' only on a sealed receipt (status confirmed + a block
    height), 'rejected' on a chain refusal, else 'pending'."""
    if not isinstance(body, dict):
        return "pending"
    if body.get("status") == "confirmed" and body.get("block_height") is not None:
        return "confirmed"
    if body.get("status") == "rejected":
        return "rejected"
    return "pending"


async def _settle_verified_mint(row: dict[str, Any]) -> str:
    """One seal check for a 'verified' auto-mint row (#3314).

    Returns 'completed' only when ``/rpc/transaction/{hash}`` reports a
    confirmed seal — mempool admission is not payment (the CLI's
    ``_wait_tx_sealed`` #2546 contract). 'rejected' parks 'failed'
    (nothing was paid). Pending, 404, and probe failures leave the row
    'verified' — not re-mintable, not adoptable, visible to the stranded
    alert — and the next poll retries.
    """
    deposit_id = str(row["id"])
    tx_hash = await _resolve_mint_tx_hash(row)
    if not tx_hash:
        return "pending"
    try:
        resp = await SharedHttpClient.get(
            f"{BLOCKCHAIN_RPC_URL}/rpc/transaction/{tx_hash}",
            params={"chain_id": resolve_chain_id()},
            timeout=10.0,
        )
    except _ops_error_types() as e:
        logger.debug("Mint seal probe failed for %s: %s", tx_hash, e)
        return "error"
    if resp.status_code == 404:
        return "pending"
    if resp.status_code != 200:
        logger.debug("Mint seal probe %s returned HTTP %s", tx_hash, resp.status_code)
        return "error"
    try:
        verdict = _mint_seal_verdict(resp.json())
    except _ops_error_types():
        return "error"
    if verdict == "confirmed":
        if update_deposit_status(deposit_id, "completed", expected_statuses={"verified", "minting"}):
            logger.info("Auto-mint %s sealed — deposit %s completed", tx_hash, deposit_id)
            return "completed"
        logger.error("Auto-mint completed CAS lost for deposit %s (tx: %s) — row moved on", deposit_id, tx_hash)
        return "error"
    if verdict == "rejected":
        if update_deposit_status(deposit_id, "failed", expected_statuses={"verified", "minting"}):
            logger.error(
                "Auto-mint %s REJECTED on-chain — deposit %s failed; nothing was paid, reconcile manually",
                tx_hash,
                deposit_id,
            )
            return "failed"
        logger.error("Auto-mint rejected 'failed' CAS lost for deposit %s", deposit_id)
        return "error"
    return "pending"


async def _drain_verified_mints() -> dict[str, int]:
    """Settle 'verified' auto-mint rows against chain seal state (#3314) —
    the drain that owns the pending→verified→completed walk's last hop."""
    counts = {"completed": 0, "failed": 0, "pending": 0, "error": 0}
    try:
        rows = get_verified_mint_rows(limit=_VERIFIED_MINT_DRAIN_LIMIT)
    except _ops_error_types() as e:
        logger.error("Verified-mint drain read failed: %s", e)
        return counts
    for row in rows:
        try:
            outcome = await _settle_verified_mint(row)
        except _ops_error_types() as e:
            logger.error("Verified-mint settle failed for %s: %s", row.get("id"), e)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _claim_mint_ownership(deposit_id: str) -> bool:
    """pending→verified CAS (#1839) then the verified→'minting' claim
    (#4407) — both must land before the nonce fetch and TRANSFER submit,
    or a second writer's envelope double-mints.

    'verified' is mintable vocabulary: without the claim a CLI mint-ait
    (or a second auto-mint caller) could take the row between this
    verify and the submit and both lanes would pass their dedup scans
    and pay twice. The claim is strict verified-only — this lane has no
    chain dedup scan, so it must never re-claim a 'minting' row that
    could hold its own in-flight TRANSFER.
    """
    if not update_deposit_status(deposit_id, "verified", expected_statuses={"pending"}):
        logger.warning(
            "Deposit %s left 'pending' before the verify CAS — another writer owns it; aborting mint",
            deposit_id,
        )
        return False
    if not claim_deposit_mint(deposit_id):
        logger.warning(
            "Deposit %s mint claim lost right after verify — another lane owns the mint; aborting",
            deposit_id,
        )
        return False
    return True


def _deposit_ref_carrier(tx: Any, tx_ref: str, sender: str) -> bool:
    """True when ``tx`` is a TRANSFER carrying ``payload.deposit_ref ==
    tx_ref`` signed by ``sender``. The sender equality is re-checked
    client-side — a node that drifts on the server filter must never widen
    the match set, and a foreign sender's crafted reference can neither
    suppress a real mint nor be adopted as payment."""
    if not isinstance(tx, dict):
        return False
    payload = tx.get("payload") or {}
    tx_sender = str(tx.get("from") or tx.get("sender") or "")
    return bool(payload.get("deposit_ref") == tx_ref and tx_sender.lower() == sender.lower() and tx.get("tx_hash"))


_PRIOR_MINT_SCAN_LIMIT = 200  # page size for the sealed-history walk
# The walk's fail-closed horizon: 200 rows/page → 10k mint-account transfers.
# A cap-hit is inconclusive, never a clean absence — but the ceiling sits far
# beyond any plausible single-account history (the pre-#5201 scan mistook the
# first full page for that horizon, which is the auditor's "from 200 transfers
# on, nothing is minted any more").
_PRIOR_MINT_SCAN_MAX_PAGES = 50


async def _scan_prior_mint_page(
    chain_id: str | None, sender: str, before_id: int | None
) -> tuple[list[Any] | None, str | None]:
    """One newest-first page of the mint account's sealed TRANSFERs strictly
    below ``before_id`` — (rows, error)."""
    params: dict[str, Any] = {
        "transaction_type": "TRANSFER",
        "sender": sender,
        "limit": _PRIOR_MINT_SCAN_LIMIT,
        "chain_id": chain_id,
    }
    if before_id is not None:
        params["before_id"] = before_id
    try:
        resp = await SharedHttpClient.get(f"{BLOCKCHAIN_RPC_URL}/rpc/transactions", params=params, timeout=10.0)
        txs = resp.json()
    except _ops_error_types() as e:
        return None, f"sealed scan probe failed: {e}"
    if not isinstance(txs, list):
        return None, "sealed scan returned a malformed body"
    return txs, None


async def _scan_sealed_history_carriers(
    chain_id: str | None, tx_ref: str, sender: str
) -> tuple[str | None, list[Any], str | None]:
    """(confirmed_hash, non_confirmed_carriers, error) — the paged walk of
    the mint account's sealed TRANSFER history (#5201).

    Newest-first ``before_id`` cursor paging; only an EMPTY page proves the
    bottom — the server clamp may sit below the requested size, so a short
    page proves nothing. A confirmed carrier ends the walk immediately:
    the adoption verdict is chain truth whatever else history holds. The
    paging budget is the fail-closed horizon — a cap-hit, an id-less page
    or a probe failure are all inconclusive, never a clean absence.
    """
    from .bridge_withdraw_shared import tx_sealed_confirmed  # deferred — mirrors the mempool import shape

    non_confirmed: list[dict[str, Any]] = []
    before_id: int | None = None
    for _ in range(_PRIOR_MINT_SCAN_MAX_PAGES):
        txs, page_error = await _scan_prior_mint_page(chain_id, sender, before_id)
        if page_error is not None:
            return None, [], page_error
        if txs is None:  # the page helper's contract: no error means rows in hand — unreached, typed narrow
            return None, [], "sealed scan page helper returned neither rows nor error"
        if not txs:
            return None, non_confirmed, None
        for tx in txs:
            if not _deposit_ref_carrier(tx, tx_ref, sender):
                continue
            if tx_sealed_confirmed(tx):
                return str(tx["tx_hash"]), [], None
            non_confirmed.append(tx)
        ids = [i for i in (t.get("transaction_id") for t in txs) if isinstance(i, int) and not isinstance(i, bool)]
        if len(ids) != len(txs):
            return None, [], "sealed scan page is missing transaction_id — cannot page backwards; absence unproven"
        before_id = min(ids)
    return None, [], f"sealed scan exceeds {_PRIOR_MINT_SCAN_MAX_PAGES} pages — absence unproven"


async def _scan_prior_mint(tx_ref: str, sender: str) -> tuple[str | None, str | None, str | None, str | None]:
    """(sealed_tx_hash, pending_tx_hash, blocking_reason, error) — the
    case-6 restore scan (#5092): is there already a TRANSFER from the mint
    account carrying ``payload.deposit_ref == tx_ref`` — the deposit's
    chain-anchored ETH-side identity?

    ``deposit_id`` cannot serve here: it is the local ledger rowid, so a
    restored ledger re-inserts the deposit under a NEW id and the original
    mint's tag matches nothing — the auditor's exact defect. The ETH tx
    hash survives any restore boundary unchanged.

    Sealed table first — PAGED to the bottom (#5201: the one-page scan
    read a full page as "cannot tell" forever once the mint account
    outgrew 200 transfers) — then the sender-scoped mempool (an in-flight
    mint pays the deposit when it seals — re-minting on top is the double
    payment). Only an EMPTY page proves the bottom — the server's clamp
    may sit below the requested size, so a short page proves nothing.

    Carrier classification (#5201 — pre-fix the match looked at sender
    and reference only, so a refused earlier mint closed the deposit
    'completed' and the customer got nothing):

    * ``confirmed``+sealed — chain truth, the deposit WAS paid: adopt.
    * anything else (rejected/failed) — no value moved. Dead when the
      account nonce has passed the carrier's nonce slot (the identical
      tx can never seal — stale nonce at admission); LIVE evidence
      otherwise (#2745/#3326: sealing beats rejection), and live
      evidence blocks — the caller re-pends, nothing signed. A carrier
      whose nonce is missing or unreadable reads live — unproven inputs
      fail closed, because a wrong absence verdict here is a double mint.
    """
    chain_id = resolve_chain_id()
    confirmed_hash, non_confirmed, walk_error = await _scan_sealed_history_carriers(chain_id, tx_ref, sender)
    if walk_error is not None:
        return None, None, None, walk_error
    if confirmed_hash is not None:
        return confirmed_hash, None, None, None

    blocking_error, scan_error = await _non_confirmed_carrier_verdict(non_confirmed, sender)
    if blocking_error is not None or scan_error is not None:
        return None, None, blocking_error, scan_error

    from .bridge_withdraw_shared import pending_mempool_txs

    pending_txs, probe_error = await pending_mempool_txs(
        SharedHttpClient.get,
        base_url=BLOCKCHAIN_RPC_URL,
        chain_id=chain_id,
        limit=_PRIOR_MINT_SCAN_LIMIT,
        sender=sender,
    )
    if probe_error is not None or pending_txs is None:
        return None, None, None, f"mempool probe failed: {probe_error}"
    for tx in pending_txs:
        if _deposit_ref_carrier(tx, tx_ref, sender):
            return None, str(tx["tx_hash"]), None, None
    return None, None, None, None


async def _non_confirmed_carrier_verdict(carriers: list[Any], sender: str) -> tuple[str | None, str | None]:
    """(blocking_reason, error) for the refused-carrier population (#5201).

    A non-confirmed carrier moved no value — but it is only DEAD evidence
    when the account nonce has passed its nonce slot (the identical tx can
    never seal — stale nonce at admission). A live slot means the identical
    tx can still seal (#2745/#3326 — sealing beats rejection), and that is
    blocking evidence: the caller re-pends, nothing signed. Missing or
    unreadable nonces read live — unproven inputs fail closed, because a
    wrong absence verdict here is a double mint.
    """
    if not carriers:
        return None, None
    try:
        account_nonce, _balance = await _mint_account_view(sender)
    except _ops_error_types() as e:
        return None, f"account view probe failed: {e}"
    live: list[dict[str, Any]] = []
    for tx in carriers:
        carrier_nonce = tx.get("nonce")
        if not isinstance(carrier_nonce, int) or isinstance(carrier_nonce, bool) or account_nonce <= carrier_nonce:
            live.append(tx)
    if not live:
        return None, None
    hashes = ", ".join(str(t.get("tx_hash")) for t in live[:3])
    return (
        f"non-confirmed mint carrier(s) with live nonce slot(s) ({hashes}) — the identical tx can "
        "still seal; absence unproven",
        None,
    )


def _refuse_over_cap_mint(deposit_id: str, amount_ait: Decimal, balance_units: int | None) -> bool:
    """The #3314 payout-cap refusal (#2828 policy): True = the mint is
    over cap and the row parks 'failed' — terminal in both vocabularies —
    BEFORE any signing. A bad price pin or a drained float must never
    reach the treasury; reconcile is deliberate (top up, then operator
    mint)."""
    over_cap, cap_reason = _exceeds_mint_cap(amount_ait, balance_units, exclude_deposit_id=deposit_id)
    if not over_cap:
        return False
    logger.critical("Auto-mint cap refused deposit %s: %s", deposit_id, cap_reason)
    if not update_deposit_status(deposit_id, "failed", expected_statuses={"verified", "minting"}):
        logger.error(
            "Auto-mint cap 'failed' write lost CAS for deposit %s — row moved on; reconcile needed",
            deposit_id,
        )
    return True


async def _restore_scan_gate(deposit_id: str, tx_ref: str, sender: str) -> bool:
    """The case-6 restore gate (#5092): True = the mint must NOT proceed
    (a prior mint was adopted, or the scan could not prove absence and the
    row was failed closed); False = chain-clean, mint away.

    Adoption is chain truth, never a re-payment: a sealed carrier completes
    the row with the original mint's hash; a mempool-pending carrier leaves
    the claimed row in the seal drain's input shape with the hash recorded.
    Every inconclusive scan re-pends — nothing was signed, so re-pending is
    honest — and the stranded-row alert owns visibility.
    """
    if not tx_ref:
        logger.error(
            "Auto-mint restore scan impossible for deposit %s — row unreadable or tx_hash missing; "
            "failing closed, nothing signed",
            deposit_id,
        )
        update_deposit_status(deposit_id, "pending", expected_statuses={"pending", "verified", "minting"})
        return True
    prior_sealed, prior_pending, scan_blocking, scan_error = await _scan_prior_mint(tx_ref, sender)
    if scan_error or scan_blocking:
        logger.error(
            "Auto-mint restore scan inconclusive for deposit %s (%s) — failing closed, nothing signed",
            deposit_id,
            scan_error or scan_blocking,
        )
        update_deposit_status(deposit_id, "pending", expected_statuses={"pending", "verified", "minting"})
        return True
    if prior_sealed:
        logger.critical(
            "RESTORE-SUSPECT: deposit %s already minted in a sealed TRANSFER %s carrying its deposit_ref — "
            "adopting chain truth as completed; the ledger was likely restored from a backup",
            deposit_id,
            prior_sealed,
        )
        _persist_mint_tx_hash(deposit_id, prior_sealed, {"verified", "minting"})
        if not update_deposit_status(deposit_id, "completed", expected_statuses={"verified", "minting"}):
            logger.error("Auto-mint adoption 'completed' CAS lost for deposit %s — row moved on", deposit_id)
        return True
    if prior_pending:
        logger.critical(
            "RESTORE-SUSPECT: deposit %s has a mempool-pending mint %s carrying its deposit_ref — "
            "adopting as 'verified' for the seal drain; the ledger was likely restored from a backup",
            deposit_id,
            prior_pending,
        )
        _persist_mint_tx_hash(deposit_id, prior_pending, {"verified", "minting"})
        # the row is already 'verified'+'minting'-claimed by the ownership
        # walk — exactly the drain's input shape; no status write needed.
        return True
    return False


async def _mint_deposit(deposit_id: str, recipient: str, amount_ait: Decimal) -> None:
    """Verify, cap-check, sign, submit AIT transfer; seal settlement is
    the verified-mint drain's job (#3314)."""
    genesis_address = _canonical_address(GENESIS_WALLET_ADDRESS)
    if not _mint_preflight_ok(deposit_id, genesis_address):
        return

    # 1. Verify + mint claim (#4407) — see _claim_mint_ownership.
    if not _claim_mint_ownership(deposit_id):
        return

    # 1b. Restore scan gate (#5092 case 6): before anything is signed, the
    # chain answers whether this deposit was ALREADY minted in the original
    # timeline. A restored ledger re-inserts the deposit under a new rowid
    # and the mint fires again on top of the first one — the auditor's
    # read-only case. Evidence is the chain-anchored ``deposit_ref`` (the
    # ETH tx hash), never the local rowid. A sealed match is ADOPTED as
    # completed — chain truth, the deposit was paid; a mempool-pending
    # match is adopted as 'verified' with its hash recorded so the
    # verified-mint drain settles it like one of this lane's own submits.
    # Scan failure or an unprovable absence fails closed — re-pended,
    # nothing signed — because a wrong absence verdict is a double mint.
    row = get_deposit_by_id(deposit_id)
    tx_ref = str((row or {}).get("tx_hash") or "")
    if await _restore_scan_gate(deposit_id, tx_ref, genesis_address or GENESIS_WALLET_ADDRESS):
        return

    # 2. Account view — sealed nonce + balance in one read (#3314). The
    # nonce signs the TRANSFER; the balance feeds the payout cap. A
    # failed/malformed read re-pends — nothing was signed or sent.
    try:
        sealed_nonce, balance_units = await _mint_account_view(genesis_address or GENESIS_WALLET_ADDRESS)
    except _ops_error_types() as e:
        logger.error("Failed to fetch genesis account for auto-mint: %s", e)
        update_deposit_status(deposit_id, "pending", expected_statuses={"pending", "verified", "minting"})
        return

    # 3. Payout cap (#3314, the monitor's #2828 policy): an over-cap mint
    # parks 'failed' — terminal for both deposit vocabularies — BEFORE any
    # signing. A bad price pin or a drained float must never reach the
    # treasury; reconcile is deliberate (top up, then operator mint).
    if _refuse_over_cap_mint(deposit_id, amount_ait, balance_units):
        return

    # 4. Pending-aware nonce floor (#3314): the sealed nonce ignores this
    # account's own in-flight TRANSFERs — back-to-back deposits signed the
    # same slot and stranded the second as 'failed'.
    nonce = await _pending_mint_nonce(sealed_nonce, genesis_address or GENESIS_WALLET_ADDRESS)

    # Set the moment _submit_transfer returns a chain hash: from here
    # on the TRANSFER may be in flight or already landed, so NO failure
    # below may re-pend the row — 'pending' is re-mintable vocabulary
    # and, since #3040 made ownership explicit, also the state another
    # deposit watcher could adopt. Post-broadcast failures park the
    # row at 'failed' for operator reconcile instead. Declared before
    # the try so pre-submit exceptions see it bound.
    submitted_tx_hash: str | None = None

    # 3. Build and sign transaction
    try:
        from eth_keys import keys as eth_keys
        from eth_utils import keccak

        amount_seconds = ait_to_units(amount_ait)
        fee_seconds = ait_to_units(_MINT_FEE_AIT)

        tx_payload = {
            "type": "TRANSFER",
            "chain_id": resolve_chain_id(),
            "from": genesis_address,
            "to": recipient,
            "amount": amount_seconds,
            "fee": fee_seconds,
            "nonce": nonce,
            # #3310: deposit_id binds the transfer to its deposit on-chain —
            # the CLI mint-ait resume guard (_mint_tx_queries) finds sealed
            # AND mempool-pending matches by this tag, so a row left
            # 'verified' by a stop between submit and the completed write
            # is adopted, never paid twice.
            "payload": {"amount": amount_seconds, "deposit_id": deposit_id, "deposit_ref": tx_ref},
        }

        unsigned = {k: v for k, v in tx_payload.items() if k != "signature"}
        message = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        private_key_hex = (
            GENESIS_WALLET_PRIVATE_KEY[2:] if GENESIS_WALLET_PRIVATE_KEY.startswith("0x") else GENESIS_WALLET_PRIVATE_KEY
        )
        private_key = eth_keys.PrivateKey(bytes.fromhex(private_key_hex))
        signature = private_key.sign_msg_hash(keccak(message))
        tx_payload["signature"] = signature.to_bytes().hex()

        # 4. Submit — once the POST is attempted the outcome is ambiguous:
        # ReadTimeout/5xx/"no tx hash" can all fire AFTER the chain accepted
        # the TRANSFER. Re-pending would file an ambiguous send as retryable
        # — nothing re-drives 'pending' rows (the rescan dedupes on
        # tx_hash), so the row would sit there misreporting state while the
        # TRANSFER may already have landed. Only pre-connect failures
        # (nothing was sent) may re-pend; everything else parks the row at
        # 'failed' for operator reconcile.
        try:
            tx_hash = await _submit_transfer(tx_payload)
        except _ops_error_types() as e:
            if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise
            logger.error(
                "Auto-mint submit for deposit %s is AMBIGUOUS (%s: %s) — the TRANSFER "
                "may have been accepted; row parked at 'failed' for manual reconcile, "
                "NOT re-queued",
                deposit_id,
                type(e).__name__,
                e,
            )
            if not update_deposit_status(deposit_id, "failed", expected_statuses={"pending", "verified", "minting"}):
                logger.error(
                    "Auto-mint ambiguous-submit 'failed' write lost CAS for deposit %s — "
                    "row moved on; manual reconcile needed",
                    deposit_id,
                )
            return
        submitted_tx_hash = tx_hash

        # #3310: record the mint hash while the row is still 'verified',
        # BEFORE the completed CAS — a stop in that window must not leave
        # a paid deposit with no recorded hash. The CLI resume guard reads
        # deposit.ait_tx_hash first, so this alone closes the double-pay;
        # the deposit_id payload tag covers the chain-side lookup too.
        _persist_mint_tx_hash(deposit_id, tx_hash, {"verified", "minting"})

        # 6. No 'completed' write here (#3314): mempool admission is not
        # payment — an evicted TRANSFER would read as paid. The row stays
        # 'verified' with its hash recorded and _drain_verified_mints
        # completes it only after /rpc/transaction reports a confirmed
        # seal (the CLI's _wait_tx_sealed #2546 contract, drain-shaped so
        # a restart mid-wait loses nothing).
        logger.info(
            "Auto-mint submitted %s AIT to %s for deposit %s (tx: %s) — awaiting seal",
            amount_ait,
            recipient,
            deposit_id,
            tx_hash,
        )
    except _ops_error_types() as e:
        logger.error("Error during auto-mint: %s", e)
        _resolve_mint_failure(deposit_id, submitted_tx_hash, e)


def _resolve_mint_failure(deposit_id: str, submitted_tx_hash: str | None, exc: BaseException) -> None:
    """Disposition a failed ``_mint_deposit`` attempt (#3040).

    Before ``_submit_transfer`` returns a chain hash nothing was sent —
    re-pending is safe and honest (the row was never paid). After it, the
    TRANSFER may be in flight or already landed: the row's true state is
    unknowable here, so it parks at 'failed' — terminal in both the
    wallet and bridge-monitor vocabularies — for operator reconcile,
    rather than sitting 'pending' under a vocabulary nothing re-drives.
    If even that write loses, the row stays 'verified': still not
    re-mintable, still not adoptable, and the stranded-row alert owns
    visibility.
    """
    if submitted_tx_hash is None:
        # Pre-broadcast failure — nothing was sent, re-pending is safe.
        update_deposit_status(deposit_id, "pending", expected_statuses={"pending", "verified", "minting"})
        return
    logger.error(
        "Auto-mint for deposit %s failed AFTER broadcast of tx %s "
        "(%s: %s) — the TRANSFER may have landed; parking at 'failed' "
        "for manual reconcile, NOT re-pending",
        deposit_id,
        submitted_tx_hash,
        type(exc).__name__,
        exc,
    )
    try:
        failed_parked = update_deposit_status(deposit_id, "failed", expected_statuses={"pending", "verified", "minting"})
        if not failed_parked:
            logger.error(
                "Auto-mint post-submit 'failed' write lost CAS for deposit %s — "
                "row moved on (possibly 'completed' with the tx hash recorded); "
                "manual reconcile needed",
                deposit_id,
            )
    except _ops_error_types() as inner:
        logger.error(
            "Auto-mint post-submit 'failed' write failed for deposit %s (%s: %s) — "
            "row stays 'verified' for the stranded alert; manual reconcile needed",
            deposit_id,
            type(inner).__name__,
            inner,
        )
        return
    # #3310: keep the submitted hash on the row whatever state it landed
    # in — reconcile and any resume guard can adopt it.
    _persist_mint_tx_hash(deposit_id, submitted_tx_hash, {"failed", "verified", "minting", "completed"})


async def poll_once() -> dict[str, Any]:
    """
    Run a single bridge poll cycle.

    Returns a summary of the poll, including how many transactions were
    scanned and how many new deposits were recorded.
    """
    global _LAST_SCANNED_BLOCK
    if not BRIDGE_ENABLED or not DEPOSIT_MONITOR_ENABLED:
        return {
            "scanned": 0,
            "recorded": 0,
            "skipped": True,
            "reason": "deposit monitor disabled",
        }

    if not ETH_WALLET_ADDRESS:
        return {
            "scanned": 0,
            "recorded": 0,
            "skipped": True,
            "reason": "ETH_WALLET_ADDRESS not set",
        }

    _ensure_db()

    # #3311: snapshot the pre-scan cursor (memory + persisted) so a tx that
    # ends in 'error' — nothing durable written — can hold the cursor:
    # the range is rescanned next poll instead of the deposit vanishing
    # past it. 'failed' rows are durable, so they never hold the cursor.
    prev_global_cursor = _LAST_SCANNED_BLOCK
    try:
        prev_persisted_cursor = get_deposit_scan_cursor()
    except _ops_error_types():
        prev_persisted_cursor = None

    transactions = await get_eth_transactions(ETH_WALLET_ADDRESS)
    recorded = 0
    error_count = 0
    for tx in transactions:
        try:
            outcome = await process_transaction(tx)
        except _ops_error_types() as e:
            outcome = "error"
            logger.error("Error processing tx %s: %s", tx.get("hash", ""), e)
        if outcome == "recorded":
            recorded += 1
        elif outcome == "error":
            error_count += 1

    cursor_held = False
    if error_count:
        cursor_held = True
        logger.error(
            "Deposit scan cursor HELD — %d tx(s) could not be ledgered this poll; "
            "the range rescans next poll (pre-scan cursor %s)",
            error_count,
            prev_global_cursor if prev_global_cursor is not None else prev_persisted_cursor,
        )
        memory_hold, persisted_hold = _cursor_rollback_holds(prev_global_cursor, prev_persisted_cursor)
        _LAST_SCANNED_BLOCK = memory_hold
        try:
            set_deposit_scan_cursor(persisted_hold)
        except _ops_error_types() as e:
            logger.error("Deposit scan cursor rollback persist failed: %s", e)

    # #3314: settle 'verified' auto-mint rows against chain seal state —
    # 'completed' only on a confirmed seal, never on mempool admission.
    mint_settlements = await _drain_verified_mints()

    return {
        "scanned": len(transactions),
        "recorded": recorded,
        "cursor_held": cursor_held,
        "verified_mints": mint_settlements,
        "skipped": False,
        "address": ETH_WALLET_ADDRESS,
    }


async def monitor_loop() -> None:
    """
    Main monitoring loop that polls for new transactions.
    """
    if not BRIDGE_ENABLED or not DEPOSIT_MONITOR_ENABLED:
        logger.info("Bridge deposit monitoring disabled (BRIDGE_ENABLED/BRIDGE_DEPOSIT_MONITOR_ENABLED)")
        return

    if not ETH_WALLET_ADDRESS:
        logger.info("Bridge monitoring disabled (ETH_WALLET_ADDRESS not set)")
        return

    logger.info("Starting bridge monitor for address %s", ETH_WALLET_ADDRESS)
    logger.info("Polling interval: %ss", POLL_INTERVAL)

    _load_polling_pref()
    _ensure_db()

    while True:
        if not is_bridge_polling_enabled():
            # Disabled: sleep the full poll interval between flag checks —
            # no per-second INFO spam (#3321). Re-enabling lands within one
            # interval; the inner loop exits the moment the flag flips.
            # (Accessor call, not the bare global — mypy would narrow the
            # global to False and call the exit path unreachable.)
            logger.info("Bridge auto-poll disabled; re-checking in %ss", POLL_INTERVAL)
            while not is_bridge_polling_enabled():
                await asyncio.sleep(POLL_INTERVAL)
            logger.info("Bridge auto-poll re-enabled")
            continue

        try:
            summary = await poll_once()
            if not summary.get("skipped"):
                # Empty polls are routine — ~99% of volume per B6's count.
                # Deposits/releases still surface at INFO; the rest demote
                # to DEBUG so journal stays a signal channel.
                log = logger.info if summary.get("recorded", 0) > 0 else logger.debug
                log("Bridge poll completed: %s", summary)
        except _ops_error_types() as e:
            logger.error("Error in monitor loop: %s", e)

        for _ in range(POLL_INTERVAL):
            if not _bridge_polling_enabled:
                break
            await asyncio.sleep(1)


def start_monitoring() -> asyncio.Task[None] | None:
    """
    Start the bridge monitoring as an asyncio task.

    Returns the task if bridge monitoring is enabled, None otherwise.
    The caller is responsible for running an event loop.
    """
    global _bridge_monitor_task, _bridge_monitor_thread
    if not BRIDGE_ENABLED or not DEPOSIT_MONITOR_ENABLED:
        return None

    try:
        task = create_task_with_logging(monitor_loop(), name="bridge_deposit_monitor")
        _bridge_monitor_task = task
        return task
    except RuntimeError:
        # No event loop running — fall back to running in a thread
        logger.debug("No event loop running; starting bridge monitor in a thread", exc_info=True)

        def _run_sync() -> None:
            asyncio.run(monitor_loop())

        monitor_thread = threading.Thread(target=_run_sync, daemon=True)
        _bridge_monitor_thread = monitor_thread
        monitor_thread.start()
        return None
