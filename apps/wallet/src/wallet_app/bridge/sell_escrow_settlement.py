"""Sell-escrow settlement decisions — split out of ``sell_escrow_monitor.py`` (#1860).

This module holds the escrow sweep legs (settle → treasury, refund → shop),
the ETH-release path that reuses the ETH-9/9b machinery, and the per-status
lock handlers. ``sell_escrow_monitor`` re-exports every name here, so
``sell_escrow_monitor.<name>`` keeps resolving for callers and tests.

Cross-module seam: the handful of helpers this lane shares with the
monitor's lifecycle side (the RPC readers ``_fetch_transfers_scan`` /
``_fetch_escrow_below`` /
``_account_view`` / ``_broadcast_ait_tx`` / ``_chain_height``, the patched
DB write ``update_sell_lock_status``, the price feed ``get_eth_prices_fresh``,
``_lock_age_seconds`` and the key-slot loader ``_load_escrow_key``) stay
defined on ``sell_escrow_monitor`` and are reached through the deferred
delegates below — resolving them at call time keeps
``patch("...sell_escrow_monitor.<name>")`` working exactly as before the
split.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from wallet_app.utc_time import parse_block_time, parse_stored, utc_now

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import ait_to_units
from aitbc.utils.units import DEFAULT_TX_FEE_AIT

from . import bridge_withdraw_monitor as wdm
from .bridge_release_gate import ReserveHeldError, _first_release_exclusion_set
from .bridge_withdraw_shared import (
    ref_carrier_provably_dead,
    refund_scan_operator_clearance,
    evaluate_refund_scan_verdict,
    refund_scan_structural_gate,
    resolve_refund_clearance_evidence,
    try_refund_payment_scan,
)
from .bridge_db import (
    get_sell_eth_committed_since,
    get_sell_inflight_sweep,
    get_sell_lock_by_ait_tx_hash,
    get_sell_lock_bound_to_quote,
    get_sell_quote,
    update_sell_lock_block,
    update_sell_lock_status_inflight_guarded,
    update_sell_quote_status,
)
from .price_api import apply_bridge_fee, calculate_eth_amount

if TYPE_CHECKING:
    from .sell_escrow_monitor import SellConfig

# Same logger name as the monitor module so journal lines keep their tag.
logger = get_logger("wallet_app.bridge.sell_escrow_monitor")


def update_sell_lock_status(ait_tx_hash: str, status: str, **fields: Any) -> bool:
    """Deferred delegate to ``sell_escrow_monitor.update_sell_lock_status`` —
    the tests' flaky-write stub is patched onto that module, so the delegate
    must read the attribute at call time."""
    from . import sell_escrow_monitor as _sem

    return _sem.update_sell_lock_status(ait_tx_hash, status, **fields)


async def get_eth_prices_fresh() -> dict[str, Any] | None:
    """Deferred delegate to ``sell_escrow_monitor.get_eth_prices_fresh``."""
    from . import sell_escrow_monitor as _sem

    return await _sem.get_eth_prices_fresh()


async def _fetch_transfers_scan(address: str) -> list[dict[str, Any]]:
    """Deferred delegate to ``sell_escrow_monitor._fetch_transfers_scan``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._fetch_transfers_scan(address)


async def _fetch_escrow_below(address: str, before_id: int) -> list[dict[str, Any]]:
    """Deferred delegate to ``sell_escrow_monitor._fetch_escrow_below``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._fetch_escrow_below(address, before_id)


async def _node_tip_block_age_s() -> float | None:
    """Deferred delegate to ``sell_escrow_monitor._node_tip_block_age_s``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._node_tip_block_age_s()


def _node_tip_max_block_age_s() -> float:
    from . import sell_escrow_monitor as _sem

    return float(_sem._NODE_TIP_MAX_BLOCK_AGE_S)


async def _fetch_tx_by_hash(tx_hash: str) -> dict[str, Any] | None:
    """Deferred delegate to ``sell_escrow_monitor._fetch_tx_by_hash``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._fetch_tx_by_hash(tx_hash)


async def _account_view(address: str) -> tuple[int, Decimal]:
    """Deferred delegate to ``sell_escrow_monitor._account_view``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._account_view(address)


async def _broadcast_ait_tx(signed_tx: dict[str, Any]) -> str:
    """Deferred delegate to ``sell_escrow_monitor._broadcast_ait_tx``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._broadcast_ait_tx(signed_tx)


async def _chain_height() -> int:
    """Deferred delegate to ``sell_escrow_monitor._chain_height``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._chain_height()


async def _fetch_block_by_height(height: int) -> dict[str, Any] | None:
    """Deferred delegate to ``sell_escrow_monitor._fetch_block_by_height``."""
    from . import sell_escrow_monitor as _sem

    return await _sem._fetch_block_by_height(height)


def _lock_age_seconds(row: dict[str, Any]) -> float:
    """Deferred delegate to ``sell_escrow_monitor._lock_age_seconds``."""
    from . import sell_escrow_monitor as _sem

    return _sem._lock_age_seconds(row)


def _load_escrow_key(cfg: SellConfig) -> Any:
    """Deferred delegate to ``sell_escrow_monitor._load_escrow_key`` — the
    key-slot custody code stays on the monitor module."""
    from . import sell_escrow_monitor as _sem

    return _sem._load_escrow_key(cfg)


# AIT escrow nonce serialization across BOTH sweep lanes (sell locks and
# exchange settlements): they share the escrow account's nonce space, and
# the union inflight-check → nonce read → sign → intent-write → broadcast
# sequence is not atomic on its own — two lanes interleaving can read the
# same nonce, sign colliding envelopes, and the loser parks in
# needs_review_sweep. One shared lock (the AIT-side twin of
# ETH_RELEASE_NONCE_LOCK in bridge_withdraw_monitor) keeps a lane's whole
# check→sign→intent→broadcast section atomic; the second lane's union
# check then sees the first's persisted intent and defers. Both monitors
# are asyncio tasks on the wallet service's single event loop, so an
# asyncio.Lock suffices (same caveat as the ETH lock: the sell_admin CLI
# runs in its own process and is covered only by the DB-level union
# check, which still applies).
AIT_ESCROW_SWEEP_LOCK = asyncio.Lock()

# #2893: the only ledger statuses an ETH release may CAS-predicate on —
# the statuses _handle_locked serves. Anything else the ledger holds
# (written_off, released, settling, …) means the release already resolved
# or was deliberately abandoned; the release must refuse, not override.
_ETH_RELEASE_ADMITTING_STATUSES = frozenset({"locked", "queued_reserve"})


# Sibling-lock statuses that consume a quote — everything still live or
# ambiguous. 'orphaned'/'refunded'/'failed'/'settled' siblings do not block.
_SELL_BINDING_STATUSES = (
    "locked",
    "releasing",
    "released",
    "settling",
    "refunding",
    "refund_pending",
    "stale_price",
    "queued_reserve",
    "queued_fee_settle",
    "queued_fee_refund",
    "needs_review",
    "needs_review_sweep",
)


# Marker tail on a fee-parked row's ``error`` — the write in ``_escrow_sweep``
# and the reason split in ``_parked_refund_reason`` share this exact string so
# a re-parked row recovers its original reason instead of accumulating
# deficit text.
_FEE_FLOAT_DEFICIT_MARK = "; escrow fee float deficit"

# #3354: ``payload.reason`` is signed into the escrow outflow — public,
# permanent chain data readable by anyone. Only this fixed vocabulary may
# go on the wire; free-form detail (exception strings, operator notes,
# float-deficit balances) stays in the private ledger ``error`` column.
# ``sell_admin._sweep_lane`` only tests ``reason == "sell_settle"`` vs
# truthy, so tokens keep the settle/refund split intact for old and new
# blobs alike.
_SIGNED_SWEEP_REASONS = {
    "sell_settle": "sell_settle",
    "release deadline passed": "release_deadline",
    "release deadline passed while feed stale": "release_deadline",
    "orphan lock — no matching quote": "orphan_lock",
    "release never reached the chain": "release_unsettled",
    "release transaction dropped or reverted": "release_unsettled",
}
_SIGNED_SWEEP_REASON_FALLBACK = "refund"


def _signed_sweep_reason(reason: str) -> str:
    """Coarse on-chain reason token for an escrow sweep outflow (#3354)."""
    r = str(reason).strip()
    if r in _SIGNED_SWEEP_REASONS:
        return _SIGNED_SWEEP_REASONS[r]
    if r.lower().startswith("release failed"):
        return "release_unsettled"
    return _SIGNED_SWEEP_REASON_FALLBACK


# Warned-once fee-float deficits: (ait_tx_hash, deficit, park_status). A
# parked row retries every poll — the WARNING must fire once per deficit
# state, not per cycle (journal noise feeds JournalErrors). A deficit that
# changes is a new state and warns again.
_fee_float_warned: set[tuple[str, str, str]] = set()


def _sweep_fee_ait() -> Decimal:
    """Each escrow sweep spends the standard transfer fee on top of the
    moved amount — the escrow needs a seed balance for exactly this."""
    return Decimal(str(DEFAULT_TX_FEE_AIT))


async def compute_sell_quote(ait_amount: Decimal) -> dict[str, Any] | None:
    """Compute the quote payload for an AIT sell amount.

    Returns None when the feed is unavailable or stale — callers must not
    price off a dead feed (route 503s, monitor parks the lock).
    """
    meta = await get_eth_prices_fresh()
    if meta is None:
        return None
    estimate = await calculate_eth_amount(
        ait_amount,
        eth_price_usd=meta["usd"],
        eth_price_eur=meta["eur"],
        ait_usd=meta.get("ait_usd"),
    )
    if not estimate:
        return None
    return {
        "eth_amount": estimate["amount_eth"],
        "fee_ait": estimate["fee_ait"],
        "net_ait": estimate["net_ait"],
        "rate_eth_usd": meta["usd"],
        "ait_usd": estimate["ait_usd"],
        "feed_age_seconds": Decimal(str(meta["feed_age_seconds"])),
    }


def _eth_for_lock_at_quote(amount_ait: Decimal, quote: dict[str, Any]) -> Decimal:
    """ETH owed for a lock at the rates frozen on its quote row."""
    if Decimal(str(amount_ait)) == Decimal(str(quote["ait_amount"])):
        return Decimal(str(quote["eth_amount"]))
    fee_ait, net_ait = apply_bridge_fee(Decimal(str(amount_ait)))
    eth_usd = Decimal(str(quote["rate_eth_usd"]))
    ait_usd = Decimal(str(quote["ait_usd"]))
    return (Decimal(str(net_ait)) * ait_usd / eth_usd).quantize(Decimal("0.00000001"))


def _exchange_inflight_sweep() -> bool:
    """An exchange settlement row holds the escrow's one in-flight sweep —
    shared nonce space, so this lane defers while it resolves."""
    if os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() != "true":
        return False
    try:
        from .bridge_db import get_exchange_inflight_sweep

        return get_exchange_inflight_sweep() is not None
    # probe failure fails CLOSED (#3043): defer, never void nonce-collision protection
    except Exception:  # noqa: BLE001
        logger.warning("exchange inflight-sweep probe failed — deferring sell sweep")
        return True


def _sweep_max_rebroadcasts() -> int:
    """Re-broadcast budget for one persisted escrow sweep intent (#3043).

    Same idiom as the bridge monitor's payout rebroadcast bound: a blob the
    mempool never admits must not re-broadcast every poll forever — after
    the budget the row escalates to needs_review_sweep and the lane
    unblocks. ``ESCROW_SWEEP_MAX_REBROADCASTS`` overrides the default.
    """
    try:
        return max(1, int(os.getenv("ESCROW_SWEEP_MAX_REBROADCASTS", "20")))
    except (TypeError, ValueError):
        return 20


def _sweep_rebroadcasts_exhausted(row: dict[str, Any]) -> bool:
    """True when the row's current escrow intent already spent its
    re-broadcast budget — the stored blob is unlandable, so the row must
    escalate to needs_review_sweep instead of looping."""
    return int(row.get("sweep_rebroadcasts") or 0) >= _sweep_max_rebroadcasts()


# ---------------------------------------------------------------------------
# Escrow-leg signing (AIT side) — settle to treasury / refund to shop
# ---------------------------------------------------------------------------


async def _sign_escrow_transfer(
    cfg: SellConfig, to_address: str, amount_ait: Decimal, payload_extra: dict[str, Any], nonce: int
) -> dict[str, Any]:
    """Build and sign an escrow-account TRANSFER at the given nonce."""
    from eth_utils import keccak

    value = ait_to_units(amount_ait)
    tx_payload = {
        "type": "TRANSFER",
        "chain_id": cfg.chain_id,
        "from": cfg.escrow_address,
        "to": canonical_address(to_address),
        "amount": value,
        "fee": ait_to_units(_sweep_fee_ait()),
        "nonce": nonce,
        "payload": {"amount": value, **payload_extra},
    }
    unsigned = {k: v for k, v in tx_payload.items() if k != "signature"}
    message = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    private_key = _load_escrow_key(cfg)
    signature = private_key.sign_msg_hash(keccak(message))
    tx_payload["signature"] = signature.to_bytes().hex()
    return tx_payload


async def _write_sell_intent_guarded(ait_tx_hash: str, status: str, **fields: Any) -> tuple[str, dict[str, Any] | None]:
    """``update_sell_lock_status_inflight_guarded`` with the ETH-9 retry
    discipline on STORE FAILURE — verdicts are terminal, only exceptions
    retry; a write that errors ambiguously must never fall through to a
    second send."""
    last_exc: Exception | None = None
    for attempt in range(wdm._STATUS_PERSIST_ATTEMPTS):
        try:
            return update_sell_lock_status_inflight_guarded(ait_tx_hash, status, **fields)
        # persist retry — any store failure alike
        except Exception as e:  # noqa: BLE001
            last_exc = e
            logger.error(
                "Failed to persist sell lock %s guarded intent %s (attempt %d/%d): %s",
                ait_tx_hash,
                status,
                attempt + 1,
                wdm._STATUS_PERSIST_ATTEMPTS,
                e,
            )
            if attempt < wdm._STATUS_PERSIST_ATTEMPTS - 1:
                await asyncio.sleep(wdm._STATUS_PERSIST_DELAYS[attempt])
    raise RuntimeError(f"could not persist sell lock {ait_tx_hash} guarded intent {status}: {last_exc}")


async def _update_lock_status_with_retry(ait_tx_hash: str, status: str, **fields: Any) -> bool:
    """Persist a sell-lock status with the ETH-9 retry discipline: a write
    that fails after a broadcast must never fall through to a second send."""
    last_exc: Exception | None = None
    for attempt in range(wdm._STATUS_PERSIST_ATTEMPTS):
        try:
            return update_sell_lock_status(ait_tx_hash, status, **fields)
        # persist retry — any store failure alike
        except Exception as e:  # noqa: BLE001
            last_exc = e
            logger.error(
                "Failed to persist sell lock %s status %s (attempt %d/%d): %s",
                ait_tx_hash,
                status,
                attempt + 1,
                wdm._STATUS_PERSIST_ATTEMPTS,
                e,
            )
            if attempt < wdm._STATUS_PERSIST_ATTEMPTS - 1:
                await asyncio.sleep(wdm._STATUS_PERSIST_DELAYS[attempt])
    raise RuntimeError(f"could not persist sell lock {ait_tx_hash} status {status}: {last_exc}")


def _expected_sweep(cfg: SellConfig, row: dict[str, Any], lane: str | None = None) -> tuple[str, int, str]:
    """(recipient, amount_units, sell_ref) the row's escrow outflow must
    match — derived from the row, the same values the stored blob carries.

    ``lane`` is "settle" or "refund"; when omitted it is read from the
    row's current status (the monitor's resolver sees only
    'settling'/'refunding' rows). sell_admin passes the lane it recovered
    from the persisted intent, since a 'needs_review_sweep' status no
    longer says which lane the sweep was in."""
    if lane is None:
        lane = "settle" if row["status"] in ("settling", "queued_fee_settle") else "refund"
    to_address = cfg.treasury_address if lane == "settle" else str(row["shop_ait_address"])
    return canonical_address(to_address), ait_to_units(Decimal(str(row["amount_ait"]))), str(row["ait_tx_hash"])


async def _find_escrow_outflow(
    cfg: SellConfig, nonce: int, to_address: str, amount_units: int, sell_ref: str
) -> dict[str, Any] | None:
    """Find the escrow's SEALED outbound TRANSFER that this row's recorded
    intent produced — matched on nonce AND recipient AND amount AND
    ``payload.sell_ref``, so a different transaction at the same nonce (a
    manual send, another row's sweep) can never be credited to this row.
    Mempool-pending txs (no ``block_height``) and failed-sealed txs
    (``status != 'confirmed'``) do not count as sealed (#1916).

    #3349: the search is cursor-bounded — the shared scan window first,
    then a bounded deep continuation below its floor for an outflow the
    window has aged out (a sustained escrow-tx flood). A match older than
    the deep bound falls through to the nonce logic, which resolves or
    escalates on chain state — never a blind re-send."""
    txs = await _fetch_transfers_scan(cfg.escrow_address)
    outflow = _match_escrow_outflow(txs, cfg.escrow_address, nonce, to_address, amount_units, sell_ref)
    if outflow is not None:
        return outflow
    floor = _escrow_window_floor(txs)
    if floor is None:
        return None
    deep = await _fetch_escrow_below(cfg.escrow_address, floor)
    return _match_escrow_outflow(deep, cfg.escrow_address, nonce, to_address, amount_units, sell_ref)


def _escrow_window_floor(txs: list[dict[str, Any]]) -> int | None:
    """Deferred delegate to ``sell_escrow_monitor._escrow_window_floor`` —
    lowest ``transaction_id`` in a fetched window, the ``before_id`` a deep
    continuation resumes from."""
    from . import sell_escrow_monitor as _sem

    return _sem._escrow_window_floor(txs)


def _outflow_ref_verdict(tx: dict[str, Any], escrow_address: str, sell_ref: str) -> str:
    """What one escrow-chain row means for the reference scan (#5092):
    'match' (sealed-confirmed outflow carrying this lock's reference),
    'inconclusive' (reference-carrying but not sealed — may still land),
    'skip' otherwise. Sealed-failed carriers moved no value — skip.
    """
    payload = tx.get("payload") or {}
    if payload.get("sell_ref") != sell_ref:
        return "skip"
    sender = (tx.get("sender") or tx.get("from") or "").lower()
    if sender != escrow_address.lower():
        return "skip"  # a foreign reference carrier is never this lock's sweep
    if tx.get("block_height") is None or str(tx.get("status") or "").lower() in ("pending", ""):
        return "inconclusive"
    if str(tx.get("status") or "").lower() == "confirmed":
        return "match"
    return "skip"  # sealed-failed — no value moved


async def _scan_outflow_by_ref(cfg: SellConfig, sell_ref: str) -> dict[str, Any] | None:
    """Reference-primary scan for ANY sealed escrow outflow carrying this
    lock's ``sell_ref`` (#5092). ``_find_escrow_outflow`` answers "did THIS
    intent land" for rows that still have one; a restored row has none —
    the reference alone is the evidence. Returns the matched outflow (its
    recipient says which way the value moved: treasury = settled, shop =
    refunded). RAISES when the scan cannot prove absence — transport
    failure, an unsealed reference-carrier, or window machinery that
    cannot complete — the caller must fail closed, never sign.
    """
    # #5217: the counter snapshot comes FIRST — before the first list page —
    # a carrier sealing mid-scan either shows confirmed in the list or
    # postdates the snapshot, and neither reads as dead.
    from .bridge_withdraw_shared import scan_counter_snapshot

    counter = await scan_counter_snapshot(cfg.escrow_address)
    try:
        txs = await _fetch_transfers_scan(cfg.escrow_address)
    # any fetch failure is inconclusive — broad catch deliberate
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"outflow reference scan window failed: {e}") from e
    matched = await _scan_rows_for_ref(cfg, txs, sell_ref, counter)
    if matched is not None:
        return matched
    floor = _escrow_window_floor(txs)
    if floor is None:
        return None
    try:
        deep = await _fetch_escrow_below(cfg.escrow_address, floor)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"outflow reference scan deep walk failed: {e}") from e
    return await _scan_rows_for_ref(cfg, deep, sell_ref, counter)


async def _scan_rows_for_ref(
    cfg: SellConfig, rows: list[dict[str, Any]], sell_ref: str, counter: int | None = None
) -> dict[str, Any] | None:
    """Scan-row classification shared by the windowed page and the deep
    walk: the matched outflow, or None when every row is provably not a
    match. #5199: a reference-carrier whose nonce slot is consumed can
    never seal — the redrive dead proof generalised to scan rows — so it
    is not evidence; everything unproven keeps failing closed."""
    for tx in rows:
        verdict = _outflow_ref_verdict(tx, cfg.escrow_address, sell_ref)
        if verdict == "match":
            return tx
        if verdict == "inconclusive":
            if await ref_carrier_provably_dead(tx, counter):
                continue
            raise RuntimeError(f"reference-carrying tx {tx.get('tx_hash')} unsealed — scan inconclusive")
    return None


def _match_escrow_outflow(
    txs: list[dict[str, Any]],
    escrow_address: str,
    nonce: int,
    to_address: str,
    amount_units: int,
    sell_ref: str,
) -> dict[str, Any] | None:
    for tx in txs:
        if not wdm.tx_sealed_confirmed(tx):
            continue
        sender = (tx.get("sender") or tx.get("from") or "").lower()
        if sender != escrow_address.lower():
            continue
        tx_nonce = tx.get("nonce")
        if tx_nonce is None or int(tx_nonce) != nonce:
            continue
        recipient = (tx.get("recipient") or tx.get("to") or "").lower()
        payload = tx.get("payload") or {}
        if (
            recipient == to_address.lower()
            and int(tx.get("value") or 0) == amount_units
            and payload.get("sell_ref") == sell_ref
        ):
            return tx
    return None


# #3347: a single 404 from /rpc/transaction is not proof of a reorg — the
# canonical view can lag a re-seal or the node can be mid-sync. 'reorged'
# is terminal (no worklist revisits it), so absence must repeat across
# polls before it is trusted. A failed-sealed canonical tx stays
# immediately terminal — that is chain data, not absence.
_INBOUND_ABSENT_POLLS = 3
_inbound_absent_counts: dict[str, int] = {}


async def _check_inbound_lock(row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Canonical recheck of the inbound lock tx before any spend (#2889).

    The seal-depth gate is arithmetic only — it cannot see a reorg that
    removed the lock tx after the row was recorded. Before ETH is released
    or escrowed AIT is swept out, the tx must still be canonically sealed
    ``confirmed``. Returns ``("ok", tx)`` when it is, ``("wait", tx|None)``
    for a transient view (RPC error, the tx back in the mempool after a
    reorg, or a not-yet-repeated 404 — #3347), and ``("reorged", tx|None)``
    when the chain no longer seals it confirmed — the AIT never arrived,
    so nothing may be paid out against it.
    """
    try:
        tx = await _fetch_tx_by_hash(str(row["ait_tx_hash"]))
    # RPC containment: fail closed, retry next poll
    except Exception as e:  # noqa: BLE001
        logger.error("Canonical recheck of sell lock %s failed: %s", row["ait_tx_hash"], e)
        return "wait", None
    if tx is None:
        lock_hash = str(row["ait_tx_hash"])
        # #5151: absence is only evidence when the witness is synced — a
        # node still catching up 404s locks that exist. A stale/unreadable
        # tip neither counts nor resets: the stale poll is simply not data.
        tip_age = await _node_tip_block_age_s()
        if tip_age is None or tip_age > _node_tip_max_block_age_s():
            logger.warning(
                "Sell lock %s: canonical tx absent but the node tip is %s — no absence evidence while the node cannot see the lock's block",
                lock_hash,
                "unreadable" if tip_age is None else f"{tip_age:.0f}s stale",
            )
            return "wait", None
        seen = _inbound_absent_counts.get(lock_hash, 0) + 1
        _inbound_absent_counts[lock_hash] = seen
        if seen < _INBOUND_ABSENT_POLLS:
            logger.warning(
                "Sell lock %s: canonical tx absent (%s/%s polls) — waiting before the reorg verdict",
                lock_hash,
                seen,
                _INBOUND_ABSENT_POLLS,
            )
            return "wait", None
        _inbound_absent_counts.pop(lock_hash, None)
        return "reorged", None
    _inbound_absent_counts.pop(str(row["ait_tx_hash"]), None)
    if wdm.tx_sealed_confirmed(tx):
        return "ok", tx
    # Present but not sealed-confirmed: mempool-pending means a reorg
    # un-sealed it and it may re-seal — wait; a failed-sealed canonical tx
    # means the AIT leg never applied — terminal.
    return ("wait", tx) if tx.get("block_height") is None else ("reorged", tx)


def _park_on_float_shortfall(
    row: dict[str, Any], amount_ait: Decimal, balance: Decimal, fee_park_status: str, reason: str
) -> bool:
    """Park the row when the escrow cannot cover amount + sweep fee —
    never an exception, never a failed sign. True when parked."""
    required = amount_ait + _sweep_fee_ait()
    if balance >= required:
        return False
    deficit = required - balance
    update_sell_lock_status(
        row["ait_tx_hash"],
        fee_park_status,
        error=f"{reason}{_FEE_FLOAT_DEFICIT_MARK} {deficit} AIT (need {required} AIT, have {balance})",
        expected_statuses={row["status"]},
    )
    warn_key = (str(row["ait_tx_hash"]), str(deficit), fee_park_status)
    if warn_key not in _fee_float_warned:
        _fee_float_warned.add(warn_key)
        logger.warning(
            "Sell lock %s: escrow fee float short %s AIT (balance %s, need %s) — parked %s",
            row["ait_tx_hash"],
            deficit,
            balance,
            required,
            fee_park_status,
        )
    return True


async def _prior_outflow_gate(
    cfg: SellConfig, row: dict[str, Any], to_address: str, intent_status: str, reason: str
) -> str | None:
    """#5092: chain truth before any sweep signature. Returns the sweep's
    outcome when the gate decides ('deferred'/'adopted'/'held'), None when
    no prior outflow exists and signing may proceed.

    An intent-less row is not proof this lock's value never moved — a
    restored ledger is exactly that shape with the sweep already sealed on
    chain. The reference is exact (payload.sell_ref is the lock's own tx
    hash): same-direction match → adopt, never pay again;
    opposite-direction match → hold for review — the other lane's payment
    state is operator territory; scan inconclusive → defer (fail closed).
    """
    try:
        prior = await _scan_outflow_by_ref(cfg, str(row["ait_tx_hash"]))
    except RuntimeError as e:
        logger.error("Sell lock %s: outflow reference scan inconclusive — sweep deferred: %s", row["ait_tx_hash"], e)
        return "deferred"
    if prior is None:
        return None
    return _adopt_or_hold_prior_outflow(cfg, row, prior, to_address, intent_status, reason)


def _adopt_or_hold_prior_outflow(
    cfg: SellConfig, row: dict[str, Any], prior: dict[str, Any], to_address: str, intent_status: str, reason: str
) -> str:
    """#5092: the lock's value already moved on chain — never move it again.

    Same direction as this sweep's intent: adopt chain truth as the
    terminal status and alert critically — the adoption is the restore
    detector. Opposite direction (we meant to refund but the lock was
    settled, or vice versa): hold needs_review_sweep — the cross-lane
    money state (was the ETH side paid?) is operator reconciliation, never
    a machine guess.
    """
    prior_recipient = (prior.get("recipient") or prior.get("to") or "").lower()
    prior_hash = str(prior.get("tx_hash") or prior.get("hash") or "")
    settled_status = "settled" if intent_status == "settling" else "refunded"
    if prior_recipient == str(to_address).lower():
        update_sell_lock_status(
            row["ait_tx_hash"],
            settled_status,
            error=f"{reason} — adopted chain-sealed outflow {prior_hash}",
            expected_statuses={row["status"]},
        )
        logger.critical(
            "ALERT: sell lock %s already has a sealed escrow outflow %s to %s — adopted as %s instead of "
            "sweeping again; the ledger was restored from before the sweep. Hold and reconcile per the "
            "restore runbook",
            row["ait_tx_hash"],
            prior_hash,
            prior_recipient,
            settled_status,
        )
        return "adopted"
    update_sell_lock_status(
        row["ait_tx_hash"],
        "needs_review_sweep",
        error=(
            f"{reason} — conflicting sealed outflow {prior_hash} to {prior_recipient} exists for this lock "
            f"(this sweep intended {to_address.lower()}); held for operator reconciliation"
        ),
        expected_statuses={row["status"]},
    )
    logger.critical(
        "ALERT: sell lock %s sweep refused — a sealed outflow %s to %s already moved this lock's value the "
        "OTHER way; held needs_review_sweep. Restore suspected — reconcile per the restore runbook",
        row["ait_tx_hash"],
        prior_hash,
        prior_recipient,
    )
    return "held"


async def _escrow_sweep(
    cfg: SellConfig,
    row: dict[str, Any],
    to_address: str,
    reason: str,
    intent_status: str,
    fee_park_status: str,
) -> str:
    """Start an escrow → ``to_address`` sweep, serialized and float-checked.

    Serialization: at most one sweep (``settling``/``refunding``) is in
    flight at a time — while one is, this returns ``"deferred"`` and the row
    keeps its caller status to retry on a later poll.

    Fee float: the escrow pays ``amount + 0.01 AIT`` (the transfer fee). A
    short balance parks the row in ``fee_park_status`` with the deficit —
    never an exception, never a failed sign.

    On send, the nonce AND signed blob are persisted *before* broadcast and
    the row goes to ``intent_status`` — and stays there until the outflow is
    found *sealed* (see ``_resolve_escrow_sweep``). A broadcast returning a
    hash is not proof of seal, so terminal status is never written here.

    The whole check→nonce→sign→intent→broadcast section runs under
    ``AIT_ESCROW_SWEEP_LOCK`` so the exchange settlement lane cannot
    interleave a colliding nonce (ESCROW-SWEEP-NONCE-RACE-1, #1920).
    """
    async with AIT_ESCROW_SWEEP_LOCK:
        if get_sell_inflight_sweep() or _exchange_inflight_sweep():
            logger.info(
                "Sell lock %s: escrow sweep %s deferred — another sweep is in flight",
                row["ait_tx_hash"],
                reason,
            )
            return "deferred"

        # #5014: a refund sweep is only honest when the recorded ETH
        # release is proven never sent. Operator verbs gate on this too,
        # but the machine's own paths (release-failure resolver, inflight
        # resume, revived/reswept rows) reach the sweep directly — the
        # re-check must live where value actually moves. Rows without a
        # recorded release intent never paid ETH and pass trivially.
        # 'sent' AND 'unknown' both refuse: unknown is not evidence the
        # value never moved. The park target is the release-verification
        # lane — needs_review re-verifies every poll and resolves the row
        # honestly (sent → released → the SETTLE lane pays treasury;
        # proven not-sent → refund).
        if intent_status == "refunding" and _sell_release_intent_recorded(row["ait_tx_hash"]):
            outcome, eth_reason = await _verify_sell_release_outcome(row)
            if outcome != "not_sent":
                update_sell_lock_status(
                    row["ait_tx_hash"],
                    "needs_review",
                    error=(
                        f"refund sweep refused — recorded ETH release outcome is {outcome!r} ({eth_reason}), "
                        "not proven never sent; the release-verification lane owns this row"
                    ),
                    expected_statuses={row["status"]},
                )
                logger.error(
                    "Sell lock %s: refund sweep blocked — ETH release outcome %s (%s); parked needs_review",
                    row["ait_tx_hash"],
                    outcome,
                    eth_reason,
                )
                return "release_outcome_blocked"

        # #2889: never build an escrow outflow on an inbound lock the
        # canonical chain no longer seals — that pays out AIT that never
        # arrived (settle) or "refunds" AIT that was never escrowed.
        state, _canonical_tx = await _check_inbound_lock(row)
        if state == "reorged":
            update_sell_lock_status(
                row["ait_tx_hash"],
                "reorged",
                error=f"{reason}: inbound lock tx no longer canonically sealed — refusing unbacked escrow outflow",
                expected_statuses={row["status"]},
            )
            logger.error(
                "Sell lock %s: inbound lock vanished from the canonical chain — %s sweep refused",
                row["ait_tx_hash"],
                reason,
            )
            return "reorged"
        if state == "wait":
            return "deferred"

        amount_ait = Decimal(str(row["amount_ait"]))
        nonce, balance = await _account_view(cfg.escrow_address)
        if _park_on_float_shortfall(row, amount_ait, balance, fee_park_status, reason):
            return "fee_parked"

        gate = await _prior_outflow_gate(cfg, row, to_address, intent_status, reason)
        if gate is not None:
            return gate

        payload_extra = {"sell_ref": row["ait_tx_hash"], "reason": _signed_sweep_reason(reason)}
        signed_tx = await _sign_escrow_transfer(cfg, to_address, amount_ait, payload_extra, nonce)
        verdict, blocker = await _write_sell_intent_guarded(
            row["ait_tx_hash"],
            intent_status,
            escrow_out_nonce=nonce,
            escrow_out_tx=json.dumps(signed_tx),
            # A fresh intent starts a fresh re-broadcast budget (#3043)
            # and a fresh height baseline (#3355).
            sweep_rebroadcasts=0,
            sweep_last_height=0,
            expected_statuses={row["status"]},
        )
        if blocker is not None:  # verdict "inflight" — the only blocker-carrying outcome
            # #5017: a sweep on EITHER lane entered flight between the
            # read-side check and this write — the atomic guard inside the
            # write is what closes the cross-process race (sweep-now signs
            # in its own process; the asyncio lock means nothing there).
            logger.info(
                "Sell lock %s: sweep intent write refused — %s sweep %s in flight (%s); not broadcasting",
                row["ait_tx_hash"],
                blocker["lane"],
                blocker["id"],
                blocker["status"],
            )
            return "deferred"
        if verdict != "ok":
            # CAS lost (#1918): the row moved on since the snapshot — broadcasting
            # now would send an outflow no ledger state owns.
            logger.warning(
                "Sell lock %s: sweep intent write lost CAS (was %s) — row moved on; not broadcasting",
                row["ait_tx_hash"],
                row["status"],
            )
            return "deferred"
        tx_hash = await _broadcast_ait_tx(signed_tx)
        logger.info(
            "Sell lock %s: escrow sweep %s broadcast (%s AIT -> %s, nonce %d, tx %s) — awaiting seal",
            row["ait_tx_hash"],
            reason,
            amount_ait,
            to_address,
            nonce,
            tx_hash,
        )
        return "sent"


async def _outflow_terminal_gate(seal_depth: int, outflow: dict[str, Any]) -> str:
    """#2891: ``"sealed"`` | ``"wait"`` | ``"gone"`` for a ``_find_escrow_outflow`` match.

    The transfers listing is a depth-0 view — a tx 'confirmed' there can
    still reorg out, and writing settled/refunded on it records a payment
    that never happened (ETH may already be released against it). A
    terminal write requires the outflow to be canonically sealed via
    ``/rpc/transaction`` AND buried ``seal_depth`` blocks. ``"gone"`` means
    the canonical chain no longer seals it confirmed — the caller falls
    through to the nonce logic (re-broadcast the stored blob, or
    needs_review_sweep when a foreign tx took the nonce). ``"wait"`` is
    transient: shallow depth, mempool view, or an RPC failure — retry next
    poll, fail closed.
    """
    tx_hash = outflow.get("tx_hash") or outflow.get("hash")
    if not tx_hash:
        # A match with no hash cannot be canonical-checked — fail closed.
        return "wait"
    try:
        canonical = await _fetch_tx_by_hash(str(tx_hash))
    # RPC containment: fail closed, retry next poll
    except Exception as e:  # noqa: BLE001
        logger.error("Canonical recheck of escrow outflow %s failed: %s", tx_hash, e)
        return "wait"
    if canonical is None or not wdm.tx_sealed_confirmed(canonical):
        logger.warning(
            "Escrow outflow %s matched the depth-0 view but is not canonically sealed — treating as absent",
            tx_hash,
        )
        return "gone"
    height = canonical.get("block_height")
    if height is None:
        return "wait"  # unreachable: tx_sealed_confirmed requires a height; fail closed
    try:
        head = await _chain_height()
    # height probe containment — terminal write skipped
    except Exception as e:  # noqa: BLE001
        logger.error("Could not read chain height for outflow seal-depth check on %s: %s", tx_hash, e)
        return "wait"
    if head - int(height) < seal_depth:
        return "wait"
    return "sealed"


async def _resolve_escrow_sweep(cfg: SellConfig, row: dict[str, Any]) -> None:
    """Resolve an in-flight 'settling'/'refunding' row.

    Terminal status comes only from the chain: the sealed outflow matching
    nonce+recipient+amount+``sell_ref`` writes 'settled'/'refunded' with its
    real hash. If the recorded nonce is still unconsumed, the stored signed
    blob is re-broadcast — identical signature at the same nonce, which the
    chain dedups, so a resume can never produce a second payment. If the
    nonce was consumed by a *different* transaction (a manual send), the row
    goes to 'needs_review_sweep' — the ETH-9b rule, never a blind re-send.
    """
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        # Intent persisted but nonce missing — undecidable, needs a human.
        update_sell_lock_status(
            row["ait_tx_hash"],
            "needs_review_sweep",
            error="escrow sweep nonce missing",
            expected_statuses={row["status"]},
        )
        return
    final_status = "settled" if row["status"] == "settling" else "refunded"
    hash_field = "settle_tx_hash" if final_status == "settled" else "refund_tx_hash"
    to_address, amount_units, sell_ref = _expected_sweep(cfg, row)
    outflow = await _find_escrow_outflow(cfg, int(nonce), to_address, amount_units, sell_ref)
    if outflow is not None:
        # #2891: a depth-0 'sealed' match is not proof — the block can still
        # reorg out. Terminal status waits for canonical seal + seal_depth;
        # a phantom match falls through to the nonce logic below.
        gate = await _outflow_terminal_gate(cfg.sell_seal_depth, outflow)
        if gate == "wait":
            return
        if gate == "sealed":
            await _update_lock_status_with_retry(
                row["ait_tx_hash"],
                final_status,
                **{hash_field: outflow.get("tx_hash") or outflow.get("hash")},
                expected_statuses={row["status"]},
            )
            logger.info("Sell lock %s: %s sealed at escrow nonce %d", row["ait_tx_hash"], final_status, nonce)
            return
    account_nonce, _balance = await _account_view(cfg.escrow_address)
    if account_nonce > int(nonce):
        # The nonce was consumed by a transaction that does NOT match this
        # row's intent — a manual send or foreign sweep. Never auto-resolve.
        update_sell_lock_status(
            row["ait_tx_hash"],
            "needs_review_sweep",
            error=f"escrow nonce {nonce} consumed by an unmatched transaction",
            expected_statuses={row["status"]},
        )
        logger.error(
            "Sell lock %s: escrow nonce %d sealed to an unmatched tx — needs review",
            row["ait_tx_hash"],
            nonce,
        )
        return
    # The nonce is still free — the original broadcast never sealed.
    # Re-broadcast the stored signed blob: identical signature at the same
    # nonce — a fresh signature could double-pay, this cannot. Bounded
    # (#3043): an unlandable blob escalates to needs_review_sweep after
    # ESCROW_SWEEP_MAX_REBROADCASTS re-broadcasts instead of looping every
    # poll forever and head-of-line blocking every escrow settlement.
    stored = row.get("escrow_out_tx")
    if not stored:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "needs_review_sweep",
            error="escrow sweep blob missing",
            expected_statuses={row["status"]},
        )
        return
    if _sweep_rebroadcasts_exhausted(row):
        update_sell_lock_status(
            row["ait_tx_hash"],
            "needs_review_sweep",
            error=(
                f"escrow sweep blob unlandable after {int(row.get('sweep_rebroadcasts') or 0)} "
                "re-broadcasts — nonce still free, blob never sealed; needs operator review"
            ),
            expected_statuses={row["status"]},
        )
        logger.critical(
            "ALERT: sell lock %s escrow sweep blob unlandable after %s re-broadcasts — "
            "needs_review_sweep; the lane is unblocked for operator review",
            row["ait_tx_hash"],
            int(row.get("sweep_rebroadcasts") or 0),
        )
        return
    # #3355: the budget counts chain advancements the blob failed to seal
    # at — not polls. ``sweep_last_height`` is the high-water head already
    # observed against this intent; a stalled chain leaves it untouched,
    # so an outage cannot burn the budget. A missing mark (fresh intent,
    # pre-#3355 row, operator requeue) only records the baseline — the
    # count starts at the NEXT observed advancement. A reorg (head <
    # mark) counts nothing and never lowers the mark, so re-mined heights
    # cannot double-count.
    head = await _chain_height()
    last_height = int(row.get("sweep_last_height") or 0)
    rebroadcasts = int(row.get("sweep_rebroadcasts") or 0)
    if last_height and head > last_height:
        rebroadcasts += 1
    # Persist the consumed re-broadcast BEFORE broadcasting — the same
    # intent-before-send discipline as the sweep itself: a crash between
    # broadcast and count-write must not lose budget and loop unbounded.
    # The write lands every poll (counted or not) so it doubles as the
    # CAS guard: a row that moved on is never re-broadcast for.
    if not update_sell_lock_status(
        row["ait_tx_hash"],
        row["status"],
        sweep_rebroadcasts=rebroadcasts,
        sweep_last_height=max(last_height, head),
        expected_statuses={row["status"]},
    ):
        logger.warning(
            "Sell lock %s: re-broadcast count write lost CAS — row moved on; not re-broadcasting",
            row["ait_tx_hash"],
        )
        return
    signed_tx = json.loads(stored)
    tx_hash = await _broadcast_ait_tx(signed_tx)
    logger.info(
        "Sell lock %s: re-broadcast stored %s blob (tx %s, attempt %s) — still in flight until sealed",
        row["ait_tx_hash"],
        row["status"],
        tx_hash,
        rebroadcasts,
    )


async def _settle_lock(cfg: SellConfig, row: dict[str, Any]) -> None:
    """Settle escrowed AIT to the hub treasury (the sell's AIT leg)."""
    await _escrow_sweep(cfg, row, cfg.treasury_address, "sell_settle", "settling", "queued_fee_settle")


async def _evaluate_operator_clearance(row: dict[str, Any], cfg: SellConfig | None) -> str | None:
    """#5242: the operator-approval verdict over resolved evidence — probes
    wired once here so the scan gate stays linear. A missing config means
    no envelope probe is possible and the helper fails closed."""

    async def _outcome_probe(r: dict[str, Any]) -> tuple[str, str]:
        return await _verify_sell_release_outcome(r)

    async def _escrow_nonce() -> int | None:
        if cfg is None:
            return None
        account_nonce, _balance = await _account_view(cfg.escrow_address)
        return int(account_nonce)

    find_outflow = None if cfg is None else (lambda n, t, a, s: _find_escrow_outflow(cfg, n, t, a, s))
    payment_may_have_arrived, intent_live = await resolve_refund_clearance_evidence(
        row,
        outcome_probe=_outcome_probe,
        find_outflow=find_outflow,
        account_nonce_view=_escrow_nonce,
    )
    return refund_scan_operator_clearance(
        row, payment_may_have_arrived=payment_may_have_arrived, refund_intent_live=intent_live
    )


async def _refund_eth_payment_gate(row: dict[str, Any], cfg: SellConfig | None = None) -> bool:
    """#5197: whether an automatic AIT refund may proceed — the ETH-chain
    scan for the payment, mirroring the first-release restore scan.

    The deadline (or the orphan window) alone is never proof that no ETH
    was paid: post-restore the original timeline may have priced, paid and
    died before sealing the AIT treasury transfer. Before the refund sweep
    signs anything, scan the ETH chain for the payment with the same
    primitive the release uses:

    - exact recipient+amount match or an unprovable absence (inconclusive
      scan, cap hit, no horizon, unknowable amount) — HOLD
      machine-terminal at needs_review_sweep for operator reconciliation;
    - RPC failure reaching the scan — not-yet (#5267): the row keeps its
      retriable status and the next healthy poll retries, never a park;
    - a clean scan — proceed;
    - no valid payout address on the row — no timeline could ever have
      paid it (release admission requires one), proceed by construction.
    """
    ait_tx_hash = str(row["ait_tx_hash"])

    def _hold(detail: str) -> bool:
        update_sell_lock_status(
            ait_tx_hash,
            "needs_review_sweep",
            error=(detail + "; held for operator reconciliation per the restore runbook"),
            expected_statuses={str(row["status"])},
        )
        logger.critical(
            "ALERT: sell lock %s held — automatic refund blocked: %s",
            ait_tx_hash,
            detail,
        )
        return False

    # #5228: the operator's stored approval replaces the scan verdict and
    # nothing else — without honoring it the same scan re-holds an approved
    # refund forever. It never overrides chain truth: a payment recorded on
    # this row, or evidence the AIT already left, still blocks. #5242:
    # presence is not truth — the payment hash is written before the send,
    # so only an outcome that may have arrived contradicts (a proven
    # not_sent moved no value), and the persisted refund envelope
    # contradicts only while it may still seal.
    clearance = await _evaluate_operator_clearance(row, cfg)
    if clearance == "contradiction":
        return _hold(
            "operator clearance contradicts the row's own recorded chain evidence "
            f"(eth_tx_hash {row.get('eth_tx_hash')}, escrow_out_tx {row.get('escrow_out_tx')}) — "
            "the approval covers the scan verdict only"
        )
    approved = clearance == "approved"

    eth_address = str(row.get("shop_eth_address") or "")
    if not wdm._is_valid_eth_address(eth_address):
        # no timeline could have paid this sale — the release validates the
        # payout address before signing, so absence is proven by construction
        return True
    eth_amount_raw = row.get("eth_amount")
    # #5243: the structural no-scan decision lives in the shared gate —
    # a row the scan can never evaluate keeps the approval exit.
    action, structural_detail = refund_scan_structural_gate(row, approved=approved)
    if action == "proceed":
        return True
    if action == "hold":
        return _hold(structural_detail or "refund-time ETH payment scan cannot run")
    created = parse_stored(str(row.get("created_at") or ""))
    amount_wei = int(Decimal(str(eth_amount_raw)) * Decimal(10**18))
    # #5228: payments the books already attribute to another row are explained,
    # never evidence against this one — the empty exclude counted them as hits.
    scan, scan_error = await try_refund_payment_scan(
        wdm._eth_rpc,
        wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
        dest=eth_address,
        amount_wei=amount_wei,
        since_ts=int(created.timestamp()) - 3600,
        exclude=frozenset(h.lower() for h in _first_release_exclusion_set(ait_tx_hash)),
    )
    if scan is None:
        # #5267: an unreachable scan is not-yet, never a park — same shape
        # the withdraw lane's restore-scan read now takes. The hold this
        # replaced made one dropped read machine-terminal: an approved
        # refund parked needs_review_sweep over a single RPC outage and the
        # operator had to act a second time although nothing was wrong with
        # the row. The protection is identical either way — nothing signs
        # until the scan succeeds, so a restored payment can never slip
        # through an outage; the outage simply means no refund this pass.
        # The row keeps its retriable status (the sweep's own failure path
        # already works exactly so — "the next healthy poll retries it"),
        # and the refund completes by itself when reads recover. Scan
        # VERDICTS (match / cap_hit — the structural uncertainty the
        # attestation covers) still park exactly as before.
        logger.warning(
            "Sell lock %s refund-time ETH payment scan failed (%s) — not signing this pass; retried next pass",
            ait_tx_hash,
            scan_error or "absence unprovable",
        )
        return False
    # #5243: the approval no longer replaces the scan — it covers what the
    # operator could have seen; the shared evaluator owns the contract.
    hold_detail = evaluate_refund_scan_verdict(
        row, scan, approved=approved, eth_amount_raw=eth_amount_raw, eth_address=eth_address
    )
    if hold_detail is None:
        return True
    return _hold(hold_detail)


async def _refund_lock(cfg: SellConfig, row: dict[str, Any], reason: str) -> None:
    """Refund escrowed AIT to the shop.

    Deferred/parked outcomes leave the row in a retriable status. A failure
    before the 'refunding' intent persisted leaves the row untouched — the
    next healthy poll retries it, so an outage can never burn a refundable
    row. Once the intent + signed blob are persisted, the row is in flight
    and ``_resolve_escrow_sweep`` owns it: sealed → 'refunded'; nonce spent
    by a foreign tx → 'needs_review_sweep'; never a second blind refund.
    """
    amount_ait = Decimal(str(row["amount_ait"]))
    if amount_ait <= _sweep_fee_ait():
        # #2890/AUDIT-MONEY-60: a refund sweep spends _sweep_fee_ait on top
        # of the returned amount — at/below the fee it can only drain the
        # escrow's fee float (zero-value spam locks made this a free burn).
        # Same bound the exchange lane's below_fee mark applies: terminal,
        # logged once, the escrowed AIT left for operator review.
        update_sell_lock_status(
            row["ait_tx_hash"],
            "below_fee",
            error=(
                f"{reason} — lock {amount_ait} AIT at/below {_sweep_fee_ait()} AIT refund sweep fee; "
                "escrowed AIT left for operator review"
            ),
            expected_statuses={row["status"]},
        )
        logger.warning(
            "Sell lock %s: %s AIT at/below the %s AIT refund sweep fee — no refund sweep; operator review",
            row["ait_tx_hash"],
            amount_ait,
            _sweep_fee_ait(),
        )
        return
    if not await _refund_eth_payment_gate(row, cfg):
        return
    try:
        await _escrow_sweep(cfg, row, row["shop_ait_address"], reason, "refunding", "queued_fee_refund")
        return
    # refund sweep failure resolved by the resolver
    except Exception as e:  # noqa: BLE001
        logger.error("Refund sweep errored for sell lock %s: %s", row["ait_tx_hash"], e)
    fresh = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"]) or {}
    if fresh.get("status") == "refunding":
        logger.error(
            "Sell lock %s: refund broadcast threw post-intent — the resolver will prove the outcome by nonce",
            row["ait_tx_hash"],
        )
    # else: pre-intent failure — the row keeps its status and retries next poll


# ---------------------------------------------------------------------------
# ETH release — ETH-9/9b machinery reused, no second "is the ETH out?"
# ---------------------------------------------------------------------------


async def _verify_sell_release_outcome(row: dict[str, Any]) -> tuple[str, str]:
    """(outcome, reason) for a sell lock's ETH release — the shared
    ETH-9b compose (deep receipt wins; nonce alone is never proof). The
    reason distinguishes an in-grace absence from a genuine verification
    problem so callers can pick the log level (ETH-15)."""
    fresh = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])
    if not fresh:
        return "unknown", "verify_error"
    return await wdm._compose_release_outcome_detail(fresh)


async def _release_eth_for_lock(cfg: SellConfig, row: dict[str, Any], amount_eth: Decimal) -> None:
    """Send the ETH release for a sell lock (intent persisted pre-broadcast).

    ``amount_eth`` is the admission-priced amount — the caller's freshly
    computed value, since ``row`` may be a pre-update snapshot.
    """
    eth_address = row.get("shop_eth_address") or ""
    if amount_eth <= 0:
        raise RuntimeError(f"Sell lock {row['ait_tx_hash']} has no ETH amount to release")
    if not wdm._is_valid_eth_address(eth_address):
        raise RuntimeError(f"Sell lock {row['ait_tx_hash']} has no valid shop ETH address")

    # CAS predicate (#1918): the caller's snapshot may be stale (a sibling
    # write in this pass, or a fabricated status-patched row) — predicate
    # on the status the ledger holds right now.
    fresh = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])
    prior_status = str(fresh["status"]) if fresh else str(row["status"])
    # #2893: the fresh status must be release-admissible, not merely
    # *a* status — a concurrent write-off ('written_off') or any terminal
    # state would otherwise be CAS-flipped back to 'releasing' with a real
    # broadcast behind it. 'released'/'settling'/etc. also mean the ETH leg
    # already resolved; re-releasing would double-pay.
    if prior_status not in _ETH_RELEASE_ADMITTING_STATUSES:
        logger.error(
            "Sell lock %s: ledger status %s is not release-admissible — refusing ETH release",
            row["ait_tx_hash"],
            prior_status,
        )
        return

    gas_price = await wdm._eth_gas_price()
    gas_limit = await wdm._release_gas_limit(eth_address, amount_eth)
    gas_cost = Decimal(gas_price * gas_limit) / Decimal(10**18)
    required = amount_eth + gas_cost

    from eth_account import Account as EthAccount

    key, error = wdm._validate_release_key()
    if not key:
        raise RuntimeError(error)
    account = EthAccount.from_key(key)
    async with wdm.ETH_RELEASE_NONCE_LOCK:
        # #1921: cross-process flock — an admin release-retry signs from the
        # same ETH_WALLET_ADDRESS nonce space; wait for it, never collide.
        async with wdm._eth_release_file_lock():
            # #3353: the float gates are the admission decision — they must
            # run inside the nonce lock. Read outside it, two lanes (or an
            # admin release-retry in another process) could pass on one
            # balance/reserve snapshot and together breach the min reserve.
            balance = await wdm._eth_balance(wdm.ETH_WALLET_ADDRESS)
            # #2894: exclude this lock's own eth_amount — it is already
            # inside `required` below; counting it in the reserve
            # double-charges the row and a max-size release queues forever
            # on a small float.
            available = balance - wdm._pending_eth_reserve(exclude_sell_lock=str(row["ait_tx_hash"]))
            # The stricter of SELL_MAX_ETH_PER_TX and BRIDGE_MAX_PAYOUT_FRACTION binds
            # (the fraction shrinks as the float drains — operator decision (c)).
            # #3353: the fraction binds on AVAILABLE float (balance minus the
            # pending reserve), not the gross balance — sizing against the
            # gross lets a release claim float already committed to other
            # lanes.
            fraction_cap = available * cfg.max_payout_fraction
            if amount_eth > fraction_cap:
                update_sell_lock_status(
                    row["ait_tx_hash"],
                    "queued_reserve",
                    error=f"{amount_eth} ETH exceeds BRIDGE_MAX_PAYOUT_FRACTION={cfg.max_payout_fraction} of available float {available}",
                    expected_statuses={prior_status},
                )
                return
            if available - required < cfg.min_reserve_eth:
                deficit = required + cfg.min_reserve_eth - available
                update_sell_lock_status(
                    row["ait_tx_hash"],
                    "queued_reserve",
                    error=f"deficit {deficit} ETH — need {required} + {cfg.min_reserve_eth} reserve, have {available}",
                    expected_statuses={prior_status},
                )
                return
            # #5092 case 2: chain truth before any automatic first release.
            # A restored ledger re-creates the lock row without an intent —
            # nothing local proves the original timeline's payment. The scan
            # is recipient+amount since the lock, hold-only. Runs inside the
            # flock with the float gates: it is part of the admission
            # decision, and an admission scan outside the lock could pass
            # two lanes on one chain snapshot. The sell lane has no operator
            # re-release path — every release here is a first release.
            from .bridge_release_gate import _sell_first_release_restore_gate

            await _sell_first_release_restore_gate(row, amount_eth)
            nonce = await wdm._eth_nonce(wdm.ETH_WALLET_ADDRESS)
            raw, eth_tx_hash = wdm._sign_release_tx(account, eth_address, amount_eth, nonce, gas_price, gas_limit)

            persisted = await _update_lock_status_with_retry(
                row["ait_tx_hash"],
                "releasing",
                eth_tx_hash=eth_tx_hash,
                release_nonce=nonce,
                expected_statuses={prior_status},
            )
            if not persisted:
                # CAS lost (#1918): the row moved on since the snapshot — the
                # signed release must not broadcast for a state nobody owns.
                logger.warning(
                    "Sell lock %s: 'releasing' intent lost CAS (was %s) — row moved on; not broadcasting",
                    row["ait_tx_hash"],
                    prior_status,
                )
                return
            sent = await wdm._broadcast_release_tx(raw)
    if sent.lower() != eth_tx_hash.lower():
        logger.warning("Broadcast reported %s; keeping signed hash %s", sent, eth_tx_hash)
    # ETH-14: 'released' is written only on a verified receipt — the
    # inflight handler proves the outcome next poll; a reverted or dropped
    # release can never again be recorded as sent here.
    logger.info(
        "Sell lock %s: broadcast %s ETH to %s (tx %s, gas %d) — awaiting receipt proof",
        row["ait_tx_hash"],
        amount_eth,
        eth_address,
        eth_tx_hash,
        gas_limit,
    )


async def _resolve_release_failure_guarded(cfg: SellConfig, row: dict[str, Any], exc: Exception) -> None:
    """#3328: route a release failure to the not-sent resolver only when a
    persisted intent exists. A pre-intent failure — gas/estimate RPC,
    balance read, release key, flock — left nothing on chain; the row
    keeps its release-admissible status and the next poll retries."""
    if not _sell_release_intent_recorded(row["ait_tx_hash"]):
        logger.warning(
            "Sell lock %s: pre-intent release failure — row stays %s for retry",
            row["ait_tx_hash"],
            row["status"],
        )
        return
    await _resolve_lock_release_failure(cfg, row, exc)


async def _resolve_lock_release_failure(cfg: SellConfig, row: dict[str, Any], exc: Exception) -> None:
    """Same rule as withdrawals: refund only on positive proof of no send."""
    # The snapshot status is stale by now: the 'releasing' intent write
    # landed before the broadcast that raised. Re-read so the CAS
    # predicates on the status the ledger actually holds (#1918).
    fresh = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])
    expected = {fresh["status"]} if fresh else {row["status"]}
    outcome, _reason = await _verify_sell_release_outcome(row)
    if outcome == "sent":
        logger.warning("Sell lock %s: ETH release confirmed despite error (%s)", row["ait_tx_hash"], exc)
        try:
            await _update_lock_status_with_retry(row["ait_tx_hash"], "released", expected_statuses=expected)
        # persist best-effort inside the confirmed-error path
        except Exception as persist_err:  # noqa: BLE001
            logger.error("Could not persist released for %s: %s", row["ait_tx_hash"], persist_err)
    elif outcome == "not_sent":
        # Release provably never landed — the row owes a refund but stays
        # open in 'refund_pending' so a deferred/failed sweep retries.
        update_sell_lock_status(
            row["ait_tx_hash"],
            "refund_pending",
            error=f"release failed: {exc}",
            expected_statuses=expected,
        )
        # The row just moved to refund_pending — hand the sweep the status
        # the ledger now holds or its own CAS would read the stale snapshot.
        await _refund_lock(cfg, {**row, "status": "refund_pending"}, f"release failed: {exc}")
    else:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "needs_review",
            error=f"release outcome unverifiable: {exc}",
            expected_statuses=expected,
        )
        logger.error("Sell lock %s marked needs_review — release outcome unverifiable: %s", row["ait_tx_hash"], exc)


def _quote_admits_lock(row: dict[str, Any], quote: dict[str, Any]) -> bool:
    """Whether this row's quote admits it: 'expired' quotes still admit their
    lock — at the re-quoted live rate. A 'locked' quote is already bound:
    admission only when the bound lock IS this row (a queued_reserve/
    stale_price re-entry). Otherwise the earliest bound sibling wins; a
    later 'locked' sibling never blocks.

    #3351: "bound" means *ever* bound — a sibling that was admitted
    (``eth_amount`` persisted) consumes the quote even after it settles or
    is refunded, so a terminal first lock can never free the quote for a
    second lock at the frozen rate. Siblings that never reached admission
    (orphaned, reorged pre-pricing) carry no ``eth_amount`` and no binding
    status, so they still do not consume it."""
    quote_id = str(quote["id"])
    bound_lock = get_sell_lock_bound_to_quote(quote_id, _SELL_BINDING_STATUSES)
    bound_is_self = bool(bound_lock and bound_lock["ait_tx_hash"] == row["ait_tx_hash"])
    quote_ok = quote.get("status") in ("quoted", "expired") or (quote.get("status") == "locked" and bound_is_self)
    if quote_ok and quote.get("status") != "locked":
        live_sibling = get_sell_lock_bound_to_quote(
            quote_id,
            _SELL_BINDING_STATUSES,
            exclude_ait_tx_hash=row["ait_tx_hash"],
            before_created_at=str(row.get("created_at") or ""),
        )
        quote_ok = not live_sibling
    return quote_ok


async def _lock_seal_time(row: dict[str, Any]) -> Any | None:
    """Timestamp of the block that sealed the inbound lock — the
    quote-expiry reference (#3360). Quote expiry is judged at *seal* time,
    not processing time: a lock sealed before ``expires_at`` honors the
    quoted rate even when seal-depth waits, poll lag, or prechecks delay
    processing past it.

    Returns None when the height is unrecorded, the block read fails, the
    recorded ``lock_block_hash`` no longer matches the canonical block at
    that height (re-seal in flight — the re-anchor path owns it), or the
    timestamp is unparseable. Callers keep the processing-time judgment
    on None — the pre-#3360 behavior, never a fabricated seal time."""
    height = row.get("locked_height")
    if height is None:
        return None
    try:
        block = await _fetch_block_by_height(int(height))
    # unproven seal time -> processing-time fallback
    except Exception:  # noqa: BLE001
        return None
    if not block:
        return None
    recorded_hash = row.get("lock_block_hash")
    if recorded_hash and block.get("hash") and block["hash"] != recorded_hash:
        return None
    try:
        return parse_block_time(block.get("timestamp"))
    except (TypeError, ValueError):
        return None


async def _price_lock_eth_amount(cfg: SellConfig, row: dict[str, Any], quote: dict[str, Any], quote_id: str) -> Decimal | None:
    """Persist the lock's ETH amount — quote rate or live re-quote for an
    expired quote. Returns ``None`` when the row was parked (stale feed)."""
    eth_amount = row.get("eth_amount")
    if eth_amount is not None:
        return Decimal(str(eth_amount))
    expired = True
    expires_at = None
    try:
        expires_at = parse_stored(quote.get("expires_at") or "")
    except (TypeError, ValueError):
        pass
    if expires_at is not None:
        # #3360: expiry is judged at the lock's seal time, not processing
        # time — a lock sealed while the quote was live keeps the quoted
        # rate however long seal-depth/poll lag delayed the hub. Seal time
        # unprovable -> the processing clock stands (pre-#3360 behavior).
        reference = await _lock_seal_time(row) or utc_now()
        expired = reference > expires_at
    if expired:
        # Late lock on an expired quote: re-quote at the live feed.
        recomputed = await compute_sell_quote(Decimal(str(row["amount_ait"])))
        if recomputed is None:
            update_sell_lock_status(
                row["ait_tx_hash"],
                "stale_price",
                error="expired quote and feed unavailable",
                expected_statuses={row["status"]},
            )
            return None
        eth_amount = recomputed["eth_amount"]
        update_sell_quote_status(quote_id, "expired")
        update_sell_lock_status(
            row["ait_tx_hash"],
            "locked",
            eth_amount=eth_amount,
            requoted=1,
            error="requoted after expiry",
            expected_statuses={row["status"]},
        )
    else:
        eth_amount = _eth_for_lock_at_quote(Decimal(str(row["amount_ait"])), quote)
        update_sell_lock_status(
            row["ait_tx_hash"],
            "locked",
            eth_amount=eth_amount,
            expected_statuses={row["status"]},
        )
        update_sell_quote_status(quote_id, "locked")
    return Decimal(str(eth_amount))


async def _release_canonical_gate(row: dict[str, Any]) -> bool:
    """#2889: canonical recheck gating the ETH-release path. Returns True only
    when the inbound lock is still canonically sealed 'confirmed' at its
    recorded position. A vanished/failed-sealed lock marks the row terminal
    'reorged' (the reorg un-burned the AIT — nothing is owed either way); a
    transient view or a re-seal at a new position re-anchors and waits."""
    state, canonical_tx = await _check_inbound_lock(row)
    if state == "reorged":
        update_sell_lock_status(
            row["ait_tx_hash"],
            "reorged",
            error="inbound lock tx no longer canonically sealed — the reorg un-burned the AIT; no ETH release, no refund",
            expected_statuses={row["status"]},
        )
        logger.error(
            "Sell lock %s: inbound lock tx vanished from the canonical chain — marked reorged, nothing paid out",
            row["ait_tx_hash"],
        )
        return False
    if state == "wait":
        return False
    # Re-sealed at a different position: restart the depth wait on the new
    # height/hash rather than releasing against the stale anchor.
    recorded_height = row.get("locked_height")
    new_height = (canonical_tx or {}).get("block_height")
    new_hash = (canonical_tx or {}).get("block_hash")
    position_moved = (
        recorded_height is not None and new_height is not None and int(new_height) != int(recorded_height)
    ) or bool(row.get("lock_block_hash") and new_hash and new_hash != row.get("lock_block_hash"))
    if not position_moved:
        return True
    moved_height = new_height if new_height is not None else recorded_height
    if moved_height is None:
        return False  # a sealed-confirmed canonical tx always has a height; fail closed
    update_sell_lock_block(
        str(row["ait_tx_hash"]),
        int(moved_height),
        new_hash if isinstance(new_hash, str) else None,
    )
    logger.warning(
        "Sell lock %s: inbound tx re-sealed at height %s (was %s) — depth wait restarts",
        row["ait_tx_hash"],
        new_height,
        recorded_height,
    )
    return False


async def _admission_precheck(cfg: SellConfig, row: dict[str, Any]) -> bool:
    """#1269 seal-depth gate + #2889 canonical recheck — nothing is spent
    (ETH release or AIT refund) until the inbound lock is buried
    ``SELL_SEAL_DEPTH`` blocks deep AND still canonically sealed. A
    depth-0 lock can still reorg out; the row stays put and is rechecked
    next poll. Head/recheck-fetch failure fails closed (skip this poll)."""
    locked_height = row.get("locked_height")
    try:
        head = await _chain_height()
    # height probe containment — release skipped
    except Exception as e:  # noqa: BLE001
        logger.error("Could not read chain height for seal-depth check on %s: %s", row["ait_tx_hash"], e)
        return False
    if locked_height is None or head - int(locked_height) < cfg.sell_seal_depth:
        return False
    return await _release_canonical_gate(row)


def _sell_release_intent_recorded(ait_tx_hash: str) -> bool:
    """#3328: True when the lock carries a persisted release intent.

    The 'releasing' intent write (``eth_tx_hash`` + ``release_nonce``)
    lands before broadcast; only a failure AFTER it may reach the
    not-sent resolver. A pre-intent failure left nothing on chain, so
    the row must stay open for retry, never be refunded as 'not_sent'.
    An unreadable row answers False — leaving it is always the safe side.
    """
    try:
        fresh = get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    # unreadable row: do not resolve blind
    except Exception:  # noqa: BLE001
        return False
    if not fresh:
        return False
    return bool(fresh.get("eth_tx_hash") or fresh.get("release_nonce") is not None)


async def _drive_lock_release(cfg: SellConfig, row: dict[str, Any], amount_eth: Decimal) -> None:
    """The release invocation plus its exception surface — extracted from
    ``_handle_locked`` for the complexity ratchet. The surface ordering is
    load-bearing: the restore-scan hold is pre-flight and already parked;
    the reserve fault is transient and retried; anything else resolves
    in-place."""
    try:
        await _release_eth_for_lock(cfg, row, amount_eth)
    except ReserveHeldError:
        # #5092: the restore scan parked the row needs_review with its own
        # critical alert — pre-flight, nothing signed. Never resolve as a
        # release failure: the resolver would read 'not_sent' and refund
        # the AIT for a payment the chain may already carry.
        return
    except wdm.ReserveUnknownError:
        # #3072: pre-flight reserve fault — nothing was signed or
        # broadcast. The refund resolver would verify 'not_sent' and pay
        # out an AIT refund for what is really a temporary store fault;
        # let the row stay open so the next poll retries the release.
        raise
    # release failure resolved in-place, never raised into the poll
    except Exception as e:  # noqa: BLE001
        logger.error("ETH release failed for sell lock %s: %s", row["ait_tx_hash"], e)
        await _resolve_release_failure_guarded(cfg, row, e)


async def _handle_locked(cfg: SellConfig, row: dict[str, Any]) -> None:
    """Admission path for a recorded lock: quote match → deadline →
    expiry/requote → feed freshness → caps → release."""
    if not await _admission_precheck(cfg, row):
        return
    quote = get_sell_quote(str(row["quote_id"])) if row.get("quote_id") else None
    if quote is None or not _quote_admits_lock(row, quote):
        # No live quote — unmatched locks are orphan-refunded after the
        # window, never held. A second lock reusing an already-bound quote
        # lands here too.
        update_sell_lock_status(
            row["ait_tx_hash"],
            "orphaned",
            error="no live quote for lock",
            expected_statuses={row["status"]},
        )
        return
    quote_id = str(quote["id"])

    if _lock_age_seconds(row) > cfg.release_deadline_seconds:
        await _refund_lock(cfg, row, "release deadline passed")
        return

    eth_amount = await _price_lock_eth_amount(cfg, row, quote, quote_id)
    if eth_amount is None:
        return

    # Re-check feed freshness immediately before spending ETH.
    if await get_eth_prices_fresh() is None:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "stale_price",
            error="price feed stale at release check",
            expected_statuses={row["status"]},
        )
        return

    amount_eth = Decimal(str(eth_amount))
    if amount_eth > cfg.max_eth_per_tx:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "queued_reserve",
            error=f"{amount_eth} ETH exceeds SELL_MAX_ETH_PER_TX={cfg.max_eth_per_tx}",
            expected_statuses={row["status"]},
        )
        return
    since = (utc_now() - timedelta(hours=24)).isoformat()
    if get_sell_eth_committed_since(since) + amount_eth > cfg.max_eth_per_day:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "queued_reserve",
            error="daily sell release cap reached",
            expected_statuses={row["status"]},
        )
        return

    await _drive_lock_release(cfg, row, amount_eth)


async def _handle_orphaned(cfg: SellConfig, row: dict[str, Any]) -> None:
    """Orphan lock (no live quote): refund once the chain has moved past the
    configured orphan window."""
    locked_height = row.get("locked_height")
    if locked_height is None:
        return
    try:
        height = await _chain_height()
    # height probe containment — orphan check skipped
    except Exception as e:  # noqa: BLE001
        logger.error("Could not read chain height for orphan check on %s: %s", row["ait_tx_hash"], e)
        return
    if height - int(locked_height) >= cfg.orphan_blocks:
        await _refund_lock(cfg, row, "orphan lock — no matching quote")


async def _handle_inflight(cfg: SellConfig, row: dict[str, Any]) -> None:
    """'releasing'/'needs_review': the ETH-9b resume check — sent → released,
    proven unsent → refund_pending + refund sweep, unknown → stays."""
    outcome, reason = await _verify_sell_release_outcome(row)
    if outcome == "sent":
        await _update_lock_status_with_retry(row["ait_tx_hash"], "released", expected_statuses={row["status"]})
        logger.info("Sell lock %s: ETH release confirmed on chain", row["ait_tx_hash"])
    elif outcome == "not_sent":
        update_sell_lock_status(
            row["ait_tx_hash"],
            "refund_pending",
            error="release never reached the chain",
            expected_statuses={row["status"]},
        )
        await _refund_lock(cfg, {**row, "status": "refund_pending"}, "release never reached the chain")
    else:
        if row["status"] != "needs_review":
            update_sell_lock_status(
                row["ait_tx_hash"],
                "needs_review",
                error="release outcome unverifiable",
                expected_statuses={row["status"]},
            )
        age = wdm._release_intent_age_seconds(row)
        age_txt = f"{int(age)}s" if age != float("inf") else "unknown"
        if reason == "absent_in_grace":
            # Invisible-but-young is routine propagation lag, not an
            # incident — the parked row still surfaces at WARNING (ETH-15).
            logger.warning(
                "Sell lock %s (%s) not yet visible on-chain — inside absence grace; parked needs_review (age=%s)",
                row["ait_tx_hash"],
                row["status"],
                age_txt,
            )
        elif reason in ("chain_view", "nonce_pending") and age < wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS:
            # Pending/below-depth view on a just-broadcast release — a
            # normal delay (ETH-18). The row did change status, so it
            # still surfaces at WARNING; verify_error and a consumed
            # nonce keep ERROR regardless of age.
            logger.warning(
                "Sell lock %s (%s) not yet confirmed on-chain — reason=%s, age=%s (grace %ds); parked needs_review",
                row["ait_tx_hash"],
                row["status"],
                reason,
                age_txt,
                wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS,
            )
        else:
            logger.error(
                "Sell lock %s (%s) still unverifiable — needs review (reason=%s, age=%s)",
                row["ait_tx_hash"],
                row["status"],
                reason,
                age_txt,
            )


async def _handle_released(cfg: SellConfig, row: dict[str, Any]) -> None:
    """'released': re-verify the receipt each poll; on 'sent' settle the
    escrowed AIT to treasury; on 'not_sent' (reorg/dropped tx) refund."""
    outcome, _reason = await _verify_sell_release_outcome(row)
    if outcome == "sent":
        await _settle_lock(cfg, row)
    elif outcome == "not_sent":
        update_sell_lock_status(
            row["ait_tx_hash"],
            "refund_pending",
            error="release transaction dropped or reverted",
            expected_statuses={row["status"]},
        )
        await _refund_lock(cfg, {**row, "status": "refund_pending"}, "release transaction dropped or reverted")
    # 'unknown' keeps the row 'released' — re-checked next poll.


def _parked_refund_reason(row: dict[str, Any]) -> str:
    """The refund reason stored ahead of the parked fee-deficit marker."""
    error = str(row.get("error") or "")
    reason = error.split(_FEE_FLOAT_DEFICIT_MARK)[0].strip()
    return reason or "refund"


async def _handle_stale_price(cfg: SellConfig, row: dict[str, Any]) -> None:
    """Feed-stale park: re-admit at the live rate once the feed recovers;
    deadline still refunds while parked."""
    if await get_eth_prices_fresh() is not None:
        update_sell_lock_status(
            row["ait_tx_hash"],
            "locked",
            error="feed recovered",
            expected_statuses={row["status"]},
        )
        await _handle_locked(cfg, {**row, "status": "locked"})
    elif _lock_age_seconds(row) > cfg.release_deadline_seconds:
        await _refund_lock(cfg, row, "release deadline passed while feed stale")


async def _refund_pending_lock(cfg: SellConfig, row: dict[str, Any]) -> None:
    await _refund_lock(cfg, row, str(row.get("error") or "refund"))


async def _refund_queued_fee_lock(cfg: SellConfig, row: dict[str, Any]) -> None:
    await _refund_lock(cfg, row, _parked_refund_reason(row))


# Binding the function objects at import time is safe here: every handler is a
# module-level function defined above this line, nothing ever rebinds the
# module names (tests stub the DB/RPC seams, not the handlers), and the table
# is read-only after construction. _SELL_STATUS_HANDLERS must cover every
# _SELL_OPEN_STATUSES member except needs_review_sweep (deliberately terminal
# for the machine) — a test pins that.
_SELL_STATUS_HANDLERS: dict[str, Callable[[SellConfig, dict[str, Any]], Awaitable[None]]] = {
    "locked": _handle_locked,
    "queued_reserve": _handle_locked,
    "stale_price": _handle_stale_price,
    "orphaned": _handle_orphaned,
    "refund_pending": _refund_pending_lock,
    "queued_fee_settle": _settle_lock,
    "queued_fee_refund": _refund_queued_fee_lock,
    "releasing": _handle_inflight,
    "needs_review": _handle_inflight,
    "released": _handle_released,
    "settling": _resolve_escrow_sweep,
    "refunding": _resolve_escrow_sweep,
}


async def _process_sell_lock(cfg: SellConfig, row: dict[str, Any]) -> None:
    status = str(row.get("status"))
    if status == "needs_review_sweep":
        # Sweep-path review rows are terminal for the machine: the recorded
        # intent is undecidable (nonce consumed by a foreign tx, nonce or
        # signed blob missing), so only an explicit operator action may move
        # the row — routing it into the ETH-release check could re-release
        # or re-refund funds. See docs/ops/sell-escrow-runbook.md.
        return
    handler = _SELL_STATUS_HANDLERS.get(status)
    if handler is not None:
        await handler(cfg, row)
