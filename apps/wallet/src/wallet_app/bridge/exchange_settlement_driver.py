"""Exchange settlement monitor — lane 4, the trade settlement driver.

Split out of ``exchange_settlement_monitor.py`` (#1860): the ledger-row
driver that walks each exchange trade locked→releasing→released→settling→
settled (or the refund spine), the escrow-sweep legs, the mirror replay and
their shared constants. The monitor module re-exports every name here, so
``exchange_settlement_monitor.<name>`` keeps resolving for callers and
tests.

Cross-module seam: the handful of helpers this lane shares with the
monitor's other lanes (``_post_event``, the ``_ro_*`` readers and
``_connect_bridge_db``) stay defined on ``exchange_settlement_monitor``
and are reached through the deferred delegates below — resolving them at
call time keeps ``patch("...exchange_settlement_monitor._post_event")``
and friends working exactly as before the split.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from wallet_app.utc_time import parse_stored, utc_now

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import ait_to_units, units_to_ait
from aitbc.utils.units import DEFAULT_TX_FEE_AIT

from . import bridge_withdraw_monitor as wdm
from .bridge_release_gate import ReserveHeldError
from .bridge_withdraw_shared import _OPS_ERRORS, scan_first_release_evidence
from . import sell_escrow_monitor as sellmon
from .bridge_withdraw_shared import ref_carrier_provably_dead
from .bridge_db import (
    get_exchange_eth_committed_since,
    get_exchange_inflight_sweep,
    get_exchange_settlement,
    get_sell_inflight_sweep,
    insert_exchange_settlement,
    insert_monitor_mark,
    monitor_mark,
    update_exchange_settlement,
    update_exchange_settlement_inflight_guarded,
    upsert_monitor_mark,
)

if TYPE_CHECKING:
    from .exchange_settlement_monitor import ExchangeCfg

# Same logger name as the monitor module so journal lines keep their tag.
logger = get_logger("wallet_app.bridge.exchange_settlement_monitor")


def _ro_one(cfg: ExchangeCfg, sql: str, params: tuple = ()) -> sqlite3.Row | None:
    """Deferred delegate to ``exchange_settlement_monitor._ro_one`` — see
    the module docstring for why the seam resolves at call time."""
    from . import exchange_settlement_monitor as _esm

    return _esm._ro_one(cfg, sql, params)


def _ro_all(cfg: ExchangeCfg, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Deferred delegate to ``exchange_settlement_monitor._ro_all``."""
    from . import exchange_settlement_monitor as _esm

    return _esm._ro_all(cfg, sql, params)


def _connect_bridge_db() -> sqlite3.Connection:
    """Deferred delegate to ``exchange_settlement_monitor._connect_bridge_db``."""
    from . import exchange_settlement_monitor as _esm

    return _esm._connect_bridge_db()


async def _post_event(cfg: ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Deferred delegate to ``exchange_settlement_monitor._post_event`` —
    the tests' loopback stub is patched onto that module, so the delegate
    must read the attribute at call time."""
    from . import exchange_settlement_monitor as _esm

    return await _esm._post_event(cfg, payload)


_FEE_AIT = Decimal(str(DEFAULT_TX_FEE_AIT))

# #3379/#2888: the lock_tx_hash anchor column shipped with #2888
# (commit 7f63a4be67, 2026-11-24). Rows created before it existed cannot
# carry the anchor and keep the legacy pass; anything newer without it
# fails closed — new rows CAN be born anchor-less (sell order pruned or
# NULL backing_tx_hash at first sight) and must never skip the
# canonical/seal-depth lock checks.
_LOCK_ANCHOR_COLUMN_SINCE = "2026-11-24"


def _legacy_anchorless(row: dict[str, Any]) -> bool:
    """True only for rows created before the lock_tx_hash column existed —
    the sole class allowed to skip the canonical/seal-depth lock checks.
    A missing/unparseable created_at fails CLOSED (non-legacy)."""
    created = str(row.get("created_at") or "")
    return bool(created) and created < _LOCK_ANCHOR_COLUMN_SINCE


# The mirror's forward map — the wallet-side copy. A drift test pins it to
# the exchange handler's _TRADE_STATE_FORWARD; the ledger's own transitions
# are driven by the monitor, the map exists only for mirror replay.
_MIRROR_FORWARD: dict[str, frozenset[str]] = {
    # #3366 parity with the endpoint's _TRADE_STATE_FORWARD: 'failed' is
    # the operator write-off terminal, reachable only from the
    # pre-release states write-off may hit.
    "locked": frozenset({"releasing", "queued_reserve", "needs_review", "failed"}),
    "queued_reserve": frozenset({"releasing", "needs_review", "failed"}),
    # #3372: needs_review_release was dead vocabulary and stays removed.
    "releasing": frozenset({"released", "needs_review", "refund_pending"}),
    "released": frozenset({"settling", "queued_fee_settle", "needs_review_sweep", "refund_pending"}),
    "queued_fee_settle": frozenset({"settling", "needs_review_sweep"}),
    "settling": frozenset({"settled", "needs_review_sweep"}),
    "refund_pending": frozenset({"refunding", "queued_fee_refund", "needs_review_sweep"}),
    "queued_fee_refund": frozenset({"refunding", "needs_review_sweep"}),
    "refunding": frozenset({"refunded", "needs_review_sweep"}),
    "needs_review": frozenset({"releasing", "refund_pending"}),
    # #3048 parity with the endpoint's _TRADE_STATE_FORWARD: the sweep
    # state resumes along the sweep lanes only — terminal states are
    # reached through settling/refunding, never jumped to directly.
    "needs_review_sweep": frozenset({"settling", "refunding"}),
    "settled": frozenset(),
    "refunded": frozenset(),
    "failed": frozenset(),
}

# The no-payout-address skip retries forever — a later registry entry
# self-heals — so the ERROR is rate-limited to one line per trade per hour
# and the rest of the polls drop to DEBUG (visible without flooding).
_NO_PAYOUT_LOG_SECONDS = 3600
_no_payout_last_log: dict[int, int] = {}


def _log_no_payout(trade_id: int, seller_address: str) -> None:
    now = int(time.monotonic())
    last = _no_payout_last_log.get(trade_id)
    if last is not None and now - last < _NO_PAYOUT_LOG_SECONDS:
        logger.debug("Trade %s still has no resolvable seller payout address — skipped", trade_id)
        return
    _no_payout_last_log[trade_id] = now
    logger.error(
        "Trade %s seller %s has no resolvable payout address (order snapshot and registry empty) "
        "— no settlement row; retried until one exists",
        trade_id,
        seller_address,
    )


def _settlement_identity_mismatch(
    existing: dict[str, Any],
    *,
    lock_tx_hash: str | None,
    seller_address: str,
    buyer_address: str,
    amount_ait: Decimal,
    eth_amount: Decimal,
) -> list[str]:
    """#5093: the identity fields where a pre-existing settlement row and the
    trade carrying its number disagree. Empty means same trade — the normal
    replay case, skipped silently. The lock hash is decisive only when both
    sides carry one (legacy rows predate the column); the weaker fields are
    compared regardless — in uncorrupted operation the row was built from
    this very trade, so any diff there is itself corruption evidence."""
    diffs: list[str] = []
    ex_lock = str(existing.get("lock_tx_hash") or "").lower()
    new_lock = (lock_tx_hash or "").lower()
    if ex_lock and new_lock and ex_lock != new_lock:
        diffs.append("lock_tx_hash")
    if str(existing.get("seller_address") or "").lower() != seller_address.lower():
        diffs.append("seller_address")
    if str(existing.get("buyer_address") or "").lower() != buyer_address.lower():
        diffs.append("buyer_address")
    if Decimal(str(existing.get("amount_ait") or "0")) != amount_ait:
        diffs.append("amount_ait")
    if Decimal(str(existing.get("eth_amount") or "0")) != eth_amount:
        diffs.append("eth_amount")
    return diffs


def _ensure_trade_rows(cfg: ExchangeCfg) -> dict[str, int]:
    """Create kind='trade' ledger rows for exchange trades the mirror says
    are not finished. Denormalizes the fields the driver needs so the
    ledger survives exchange.db pruning."""
    created = 0
    no_payout_skipped = 0
    rows = _ro_all(
        cfg,
        "SELECT id, amount, total, fee_ait, buyer_address, seller_address, buy_order_id, sell_order_id, "
        "settlement_state FROM trades WHERE settlement_state IS NOT NULL AND "
        "settlement_state NOT IN ('settled', 'refunded', 'failed')",
    )
    for row in rows:
        trade_id = int(row["id"])
        if row["buy_order_id"] is None or row["sell_order_id"] is None:
            mark = f"unlinked-trade:{trade_id}"
            if monitor_mark(mark) is not None:
                continue
            # No row can ever be derived from a NULL link — mark terminal
            # once so the trade stops logging an ERROR every poll while it
            # waits for operator reconciliation.
            insert_monitor_mark(
                mark,
                detail=f"buy_order_id={row['buy_order_id']} sell_order_id={row['sell_order_id']}",
                outcome="no_order_links",
            )
            logger.error("Trade %s has no order links — no settlement row can be derived; marked terminal", trade_id)
            continue
        sell_order = (
            _ro_one(
                cfg,
                "SELECT user_address, seller_eth_address, backing_tx_hash FROM orders WHERE id = ?",
                (row["sell_order_id"],),
            )
            if row["sell_order_id"] is not None
            else None
        )
        buy_order = (
            _ro_one(
                cfg,
                "SELECT user_address FROM orders WHERE id = ?",
                (row["buy_order_id"],),
            )
            if row["buy_order_id"] is not None
            else None
        )
        seller_address = str((sell_order["user_address"] if sell_order else None) or row["seller_address"] or "")
        buyer_address = str((buy_order["user_address"] if buy_order else None) or row["buyer_address"] or "")
        trade_lock = (sell_order["backing_tx_hash"] if sell_order else None) or None
        existing = get_exchange_settlement("trade", trade_id)
        if existing is not None:
            # #5093: an existing row is only proof of prior work when it IS
            # this trade. exchange.db restored older than the wallet ledger
            # re-issues trade numbers the ledger already settled — skipping
            # on the bare number strands the new trade locked forever. The
            # (kind, ref_id) UNIQUE constraint makes a second row impossible,
            # so a mismatch raises the durable alert instead.
            diffs = _settlement_identity_mismatch(
                existing,
                lock_tx_hash=trade_lock,
                seller_address=seller_address,
                buyer_address=buyer_address,
                amount_ait=Decimal(str(row["amount"])),
                eth_amount=Decimal(str(row["total"])),
            )
            if diffs:
                mark = f"trade-id-mismatch:{trade_id}"
                if monitor_mark(mark) is None:
                    insert_monitor_mark(
                        mark,
                        detail=(
                            f"fields={','.join(diffs)} "
                            f"existing_lock={existing.get('lock_tx_hash') or '-'} trade_lock={trade_lock or '-'}"
                        ),
                        outcome="identity_mismatch",
                    )
                    logger.critical(
                        "ALERT: trade %s collides with an existing settlement row it is not "
                        "(mismatched: %s) — exchange.db/ledger divergence (#5093); "
                        "the trade stays locked until operator reconciliation",
                        trade_id,
                        ",".join(diffs),
                    )
            continue
        seller_eth = (sell_order["seller_eth_address"] if sell_order else None) or None
        if not seller_eth:
            reg = _ro_one(cfg, "SELECT eth_address FROM node_registry WHERE address = ?", (seller_address,))
            seller_eth = reg["eth_address"] if reg else None
        if not seller_eth:
            # No payout address yet — skip without a row or a mark: a seller
            # who registers one later settles on the next poll.
            no_payout_skipped += 1
            _log_no_payout(trade_id, seller_address)
            continue
        row_id = insert_exchange_settlement(
            "trade",
            trade_id,
            buy_order_id=row["buy_order_id"],
            sell_order_id=row["sell_order_id"],
            buyer_address=buyer_address,
            seller_address=seller_address,
            seller_eth_address=seller_eth,
            amount_ait=Decimal(str(row["amount"])),
            eth_amount=Decimal(str(row["total"])),
            fee_ait=Decimal(str(row["fee_ait"] or "0")),
            lock_tx_hash=trade_lock,
        )
        if row_id is not None:
            created += 1
            logger.info("Recorded exchange settlement %s for trade %s", row_id, trade_id)
    return {"created": created, "no_payout_skipped": no_payout_skipped}


async def _persist_fresh_intent(
    row_id: str, intent_status: str, prior_status: str, nonce: int, signed_tx: dict[str, Any]
) -> str | None:
    """Store a fresh sweep intent through the inflight-guarded write (#5017)
    — None on persist, the refusal verdict otherwise. The atomic guard
    inside the write closes the cross-process race the asyncio lock cannot
    (manual sweep acceleration signs in its own process); a CAS loss means
    the row moved on since the snapshot and broadcasting would send an
    outflow no ledger state owns."""
    verdict, blocker = await _write_intent_guarded(
        row_id,
        intent_status,
        escrow_out_nonce=nonce,
        escrow_out_tx=json.dumps(signed_tx),
        # A fresh intent starts a fresh re-broadcast budget (#3043)
        # and a fresh height baseline (#3355).
        sweep_rebroadcasts=0,
        sweep_last_height=0,
        expected_statuses={prior_status},
    )
    if blocker is not None:  # verdict "inflight" — the only blocker-carrying outcome
        logger.info(
            "Settlement %s: sweep intent write refused — %s sweep %s in flight (%s); not broadcasting",
            row_id,
            blocker["lane"],
            blocker["id"],
            blocker["status"],
        )
        return verdict
    if verdict != "ok":
        logger.warning(
            "Settlement %s: sweep intent write lost CAS (was %s) — row moved on; not broadcasting",
            row_id,
            prior_status,
        )
        return verdict
    return None


async def _write_intent_guarded(row_id: str, status: str, **fields: Any) -> tuple[str, dict[str, Any] | None]:
    """``update_exchange_settlement_inflight_guarded`` with the ETH-9 retry
    discipline on store failure — verdicts are terminal, only exceptions
    retry (#5017)."""
    last_exc: Exception | None = None
    for attempt in range(wdm._STATUS_PERSIST_ATTEMPTS):
        try:
            return update_exchange_settlement_inflight_guarded(row_id, status, **fields)
        # persist retry — any store failure alike
        except Exception as e:  # noqa: BLE001
            last_exc = e
            logger.error(
                "Failed to persist settlement %s guarded intent %s (attempt %d/%d): %s",
                row_id,
                status,
                attempt + 1,
                wdm._STATUS_PERSIST_ATTEMPTS,
                e,
            )
            if attempt < wdm._STATUS_PERSIST_ATTEMPTS - 1:
                await asyncio.sleep(wdm._STATUS_PERSIST_DELAYS[attempt])
    raise RuntimeError(f"could not persist settlement {row_id} guarded intent {status}: {last_exc}")


async def _update_with_retry(row_id: str, status: str, **fields: Any) -> bool:
    """Persist a settlement status with the ETH-9 retry discipline."""
    last_exc: Exception | None = None
    for attempt in range(wdm._STATUS_PERSIST_ATTEMPTS):
        try:
            return update_exchange_settlement(row_id, status, **fields)
        # persist retry: any store failure alike
        except Exception as e:  # noqa: BLE001
            last_exc = e
            logger.error(
                "Failed to persist settlement %s status %s (attempt %d/%d): %s",
                row_id,
                status,
                attempt + 1,
                wdm._STATUS_PERSIST_ATTEMPTS,
                e,
            )
            if attempt < wdm._STATUS_PERSIST_ATTEMPTS - 1:
                await asyncio.sleep(wdm._STATUS_PERSIST_DELAYS[attempt])
    raise RuntimeError(f"could not persist settlement {row_id} status {status}: {last_exc}")


async def _set_status_and_mirror(cfg: ExchangeCfg, row: dict[str, Any], status: str, **fields: Any) -> bool:
    """Ledger transition + best-effort mirror — the ledger is truth and the
    mirror only ever follows it, so a mirror failure is logged, never
    raised. order_refund rows have no tape row (ref_id shares the
    order/trade int space) — mirroring one could post trade_state onto an
    unrelated trade, so they never mirror. Returns the ledger write's CAS
    result so a caller can skip follow-on work (refund sweep, next leg)
    when the row moved on (#1918)."""
    # #3380: a row that reaches a clean terminal state ('settled' /
    # 'refunded') has no error — clear the stale one (sweep verdict,
    # operator note, transient failure) so list/inspect stop showing it.
    # 'failed' keeps its reason; every other status keeps COALESCE semantics.
    if status in ("settled", "refunded") and "error" not in fields:
        fields = {**fields, "clear_error": True}
    persisted = await _update_with_retry(str(row["id"]), status, **fields)
    if not persisted:
        # CAS lost (#1918): the row moved on since the snapshot — the mirror
        # must not be told a state the ledger never reached.
        logger.warning(
            "Settlement %s: write to %s lost CAS — row moved on; mirror skipped",
            row["id"],
            status,
        )
        return False
    if str(row.get("kind")) == "trade":
        await _mirror_trade_state(cfg, str(row["ref_id"]), status, {**row, **fields})
    return True


# Canonical replay lanes — the happy-path states the ledger actually walks.
# Hop-count minimisation (BFS) is *wrong* here: it happily replays
# locked→needs_review→refund_pending→…, painting a review state the tape
# never saw. Each lane walks only its canonical states; queue/review states
# are "positions" that resume onto the spine.
_NEXT_SETTLE = {
    "locked": "releasing",
    "queued_reserve": "releasing",
    "needs_review": "releasing",
    "releasing": "released",
    "released": "settling",
    "queued_fee_settle": "settling",
    "needs_review_sweep": "settling",
    "settling": "settled",
}
_NEXT_REFUND = {
    "locked": "releasing",
    "queued_reserve": "releasing",
    "needs_review": "releasing",
    "releasing": "refund_pending",
    "released": "refund_pending",
    "refund_pending": "refunding",
    "queued_fee_refund": "refunding",
    "needs_review_sweep": "refunding",
    "refunding": "refunded",
}
# Off-spine targets: the canonical spine state that can step onto them.
_REVIEW_PARENTS = {
    "needs_review": ("locked", "releasing"),
    "queued_reserve": ("locked",),
    "queued_fee_settle": ("released",),
    "queued_fee_refund": ("refund_pending",),
    "needs_review_sweep": ("released", "settling", "refunding", "queued_fee_settle", "queued_fee_refund"),
}
_REFUND_TARGETS = frozenset({"refund_pending", "queued_fee_refund", "refunding", "refunded"})
# payload.reason values the escrow-sweep blobs carry (#3372): the row's
# status at sign time — 'settling'/'queued_fee_settle' for settle legs,
# 'refunding'/'queued_fee_refund' for refund legs — plus the literal
# leg-2 marker 'settle_fee' (fee → treasury). The admin's sweep-lane
# classifier derives its reason sets from these; drift misroutes
# operator requeues.
_SWEEP_REASON_SETTLE = frozenset({"settling", "queued_fee_settle", "settle_fee"})
_SWEEP_REASON_REFUND = frozenset({"refunding", "queued_fee_refund"})
# #2893: the only ledger statuses an ETH release may CAS-predicate on —
# the statuses _handle_locked serves. Anything else (written_off,
# released, settling, …) means the release already resolved or was
# deliberately abandoned; the release must refuse, not override.
_ETH_RELEASE_ADMITTING_STATUSES = frozenset({"locked", "queued_reserve"})


def _mirror_path(current: str, target: str) -> list[str] | None:
    """The canonical lane path current→target, or None when the mirror is
    ahead of / off the ledger's lane (divergent — logged, never forced)."""
    if current == target:
        return []
    lane = _NEXT_REFUND if target in _REFUND_TARGETS else _NEXT_SETTLE

    def _walk(start: str, end: str) -> list[str] | None:
        path: list[str] = []
        state = start
        while state != end:
            nxt = lane.get(state)
            if nxt is None or nxt not in _MIRROR_FORWARD.get(state, frozenset()):
                return None
            path.append(nxt)
            state = nxt
            if len(path) > 8:
                return None
        return path

    if target in lane.values() or target in ("settled", "refunded"):
        return _walk(current, target)
    # Off-spine target (review/queue states): walk to a canonical parent,
    # then step on.
    for parent in _REVIEW_PARENTS.get(target, ()):
        sub = _mirror_path(current, parent)
        if sub is not None and target in _MIRROR_FORWARD.get(parent, frozenset()):
            return [*sub, target]
    # Direct-edge fallback (e.g. locked→needs_review).
    if target in _MIRROR_FORWARD.get(current, frozenset()):
        return [target]
    return None


async def _mirror_trade_state(cfg: ExchangeCfg, ref_id: str, target: str, row: dict[str, Any]) -> bool:
    """Replay the mirror to the ledger's current state.

    A 409 means the mirror missed intermediate states — replay the missing
    path in order. Any divergence (mirror ahead, off-lane) is logged; the
    ledger never blocks on the mirror (user's C5 rule). #3376: the mirror
    read itself is contained too — an exchange.db fault must not propagate
    into the release-failure resolver and park a healthy release.

    Returns True when the mirror is confirmed at ``target`` (already there
    or every replay post accepted); False when it could not be brought
    there this pass — ``_mirror_pass`` uses that to decide whether the
    row's sync mark may be written (#3373)."""
    trade_id = int(ref_id)
    try:
        mirror = _ro_one(cfg, "SELECT settlement_state FROM trades WHERE id = ?", (trade_id,))
    # mirror read failure is logged, never raised
    except Exception as e:  # noqa: BLE001
        logger.error(
            "Settlement mirror read for trade %s failed: %s — mirror stays behind; next poll retries",
            trade_id,
            e,
        )
        return False
    if mirror is None:
        # #3373: the trade is gone from exchange.db (written off or pruned)
        # — the settlement ledger is meant to outlive it. Replaying from
        # 'locked' would 404-post every poll forever; mark it absent once
        # (one ERROR line ever) and stay quiet.
        if insert_monitor_mark(f"mirror_absent:{trade_id}", detail=target):
            logger.error(
                "Settlement mirror: trade %s missing from exchange.db — treating as terminal-unknown; no replay",
                trade_id,
            )
        return False
    current = str(mirror["settlement_state"]) if mirror["settlement_state"] else "locked"
    if current == target:
        return True
    path = _mirror_path(current, target)
    if not path and _mirror_path(target, current) is not None:
        # #5013: the ledger regressed to a state the mirror already passed
        # through canonically — redrive returns rows to released/
        # refund_pending, and the mirror can only have reached
        # needs_review_sweep (or beyond) BY passing those states. The
        # mirror is a high-watermark of trade progress, not a positional
        # copy: re-painting a regression would rewrite history the tape
        # already truthfully advanced past, and the replay lanes are
        # single-valued forward walks that cannot express it. Treat the
        # regression as confirmed — when the machine re-advances the row,
        # the forward walk resumes from the watermark.
        return True
    if not path:
        logger.error(
            "Settlement mirror for trade %s diverged: mirror %s, ledger %s — cannot replay; operator check",
            trade_id,
            current,
            target,
        )
        return False
    hashes = _mirror_hash_fields(row)
    return await _replay_mirror_path(cfg, trade_id, path, hashes)


def _mirror_hash_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Ledger hash columns -> mirror event fields (last writer wins for
    the AIT slot: settle leg, then refund leg)."""
    hashes: dict[str, Any] = {}
    if row.get("eth_tx_hash"):
        hashes["eth_tx_hash"] = row["eth_tx_hash"]
    if row.get("settle_ait_tx_hash"):
        hashes["ait_tx_hash"] = row["settle_ait_tx_hash"]
    if row.get("settle_fee_tx_hash"):
        hashes["fee_tx_hash"] = row["settle_fee_tx_hash"]
    if row.get("refund_tx_hash"):
        hashes["ait_tx_hash"] = row["refund_tx_hash"]
    return hashes


async def _replay_mirror_path(cfg: ExchangeCfg, trade_id: int, path: list[str], hashes: dict[str, Any]) -> bool:
    """Post each missing mirror state in order; False stops the replay on
    the first transport failure or non-200 — the next pass re-derives the
    remaining path from the mirror's actual position."""
    for state in path:
        try:
            status_code, body = await _post_event(
                cfg,
                {"event": "trade_state", "trade_id": trade_id, "state": state, **hashes},
            )
        # mirror post failure stops this replay only
        except Exception as e:  # noqa: BLE001
            logger.error("Mirror post for trade %s -> %s failed: %s", trade_id, state, e)
            return False
        if status_code != 200:
            logger.error("Mirror post for trade %s -> %s refused %s: %s", trade_id, state, status_code, body)
            return False
    return True


# --- ETH release (buyer's owed ETH → seller payout) --------------------------


def _release_eth_terms(row: dict[str, Any]) -> tuple[str, Decimal]:
    """(seller payout address, ETH owed) for a settlement release.

    #2896: same non-positive guard the sell lane has — a corrupt
    trades.total signs an invalid/negative-value tx otherwise.
    """
    seller_eth = str(row.get("seller_eth_address") or "")
    amount_eth = Decimal(str(row["eth_amount"]))
    if amount_eth <= 0:
        raise RuntimeError(f"Settlement {row['id']} has no ETH amount to release")
    return seller_eth, amount_eth


async def _release_eth_for_settlement(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    """Send the trade's ETH cost to the seller's payout address — wdm
    machinery: estimated gas, shared-float reserve, deterministic hash +
    nonce persisted before broadcast."""
    seller_eth, amount_eth = _release_eth_terms(row)
    # CAS predicate (#1918): the caller's snapshot may be stale — predicate
    # on the status the ledger holds right now.
    fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"]))
    fresh_status = str(fresh["status"]) if fresh else str(row["status"])
    # #2893: the fresh status must be release-admissible — a concurrent
    # write-off or any already-resolved state must never be CAS-flipped
    # back to 'releasing' with a real broadcast behind it (and 'released'
    # would double-pay the seller).
    if fresh_status not in _ETH_RELEASE_ADMITTING_STATUSES:
        logger.error(
            "Settlement %s: ledger status %s is not release-admissible — refusing ETH release",
            row["id"],
            fresh_status,
        )
        return
    prior_status = {fresh_status}
    if not seller_eth or not wdm._is_valid_eth_address(seller_eth):
        await _update_with_retry(
            str(row["id"]),
            "needs_review",
            error="seller has no valid payout address on file",
            expected_statuses=prior_status,
        )
        return
    gas_price = await wdm._eth_gas_price()
    gas_limit = await wdm._release_gas_limit(seller_eth, amount_eth)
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
            # #2894: exclude this settlement's own eth_amount — same
            # double-count as the sell lane; it is already inside `required`.
            # #3367: the committed-trades term must skip the same trade or
            # the release would reserve against itself through the exchange
            # mirror.
            available = balance - wdm._pending_eth_reserve(
                exclude_settlement=str(row["id"]),
                exclude_trade_id=int(row["ref_id"]) if row["kind"] == "trade" else None,
            )
            # #3353: the fraction binds on AVAILABLE float (balance minus the
            # pending reserve), not the gross balance — sizing against the
            # gross lets a release claim float already committed to other
            # lanes.
            fraction_cap = available * cfg.max_payout_fraction
            if amount_eth > cfg.max_eth_per_tx:
                # #3368: this park never self-recovers (unlike the daily/
                # fraction/reserve queues) — say so once per transition
                # instead of leaving the row silent until the release
                # deadline refunds it.
                logger.warning(
                    "Settlement %s: %s ETH exceeds EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX=%s — parked queued_reserve until the release deadline",
                    row["id"],
                    amount_eth,
                    cfg.max_eth_per_tx,
                )
                await _update_with_retry(
                    str(row["id"]),
                    "queued_reserve",
                    error=f"{amount_eth} ETH exceeds EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX={cfg.max_eth_per_tx}",
                    expected_statuses=prior_status,
                )
                return
            # #2888: daily cap — the sell lane has capped daily releases since ETH-10;
            # the exchange duplicate omitted it, so a burst of shallow/reorged locks
            # could drain the shared float in one window.
            since = (utc_now() - timedelta(hours=24)).isoformat()
            committed = get_exchange_eth_committed_since(since)
            if committed + amount_eth > cfg.max_eth_per_day:
                await _update_with_retry(
                    str(row["id"]),
                    "queued_reserve",
                    error=(
                        f"{amount_eth} ETH exceeds EXCHANGE_SETTLEMENT_MAX_ETH_PER_DAY={cfg.max_eth_per_day} "
                        f"(committed {committed} ETH in 24h)"
                    ),
                    expected_statuses=prior_status,
                )
                return
            if amount_eth > fraction_cap:
                await _update_with_retry(
                    str(row["id"]),
                    "queued_reserve",
                    error=f"{amount_eth} ETH exceeds BRIDGE_MAX_PAYOUT_FRACTION={cfg.max_payout_fraction} of available float {available}",
                    expected_statuses=prior_status,
                )
                return
            if available - required < cfg.min_reserve_eth:
                await _update_with_retry(
                    str(row["id"]),
                    "queued_reserve",
                    error=f"deficit — need {required} + {cfg.min_reserve_eth} reserve, have {available}",
                    expected_statuses=prior_status,
                )
                return
            # #5092 case 4 (ETH half): chain truth before any automatic
            # first release. A restored ledger re-creates the settlement
            # row without an intent — nothing local proves the original
            # timeline's payment to the seller. The scan is recipient+
            # amount since the inbound lock's chain time, hold-only; it
            # runs inside the flock with the float gates because it is
            # part of the admission decision. The exchange lane has no
            # operator re-release path — every release here is a first
            # release.
            from .bridge_release_gate import _exchange_first_release_restore_gate

            await _exchange_first_release_restore_gate(row, seller_eth, amount_eth)
            nonce = await wdm._eth_nonce(wdm.ETH_WALLET_ADDRESS)
            raw, eth_tx_hash = wdm._sign_release_tx(account, seller_eth, amount_eth, nonce, gas_price, gas_limit)
            persisted = await _update_with_retry(
                str(row["id"]),
                "releasing",
                eth_tx_hash=eth_tx_hash,
                release_nonce=nonce,
                expected_statuses=prior_status,
            )
            if not persisted:
                # CAS lost (#1918): the row moved on since the snapshot — the
                # signed release must not broadcast for a state nobody owns.
                logger.warning(
                    "Settlement %s: 'releasing' intent lost CAS (was %s) — row moved on; not broadcasting",
                    row["id"],
                    prior_status,
                )
                return
            sent = await wdm._broadcast_release_tx(raw)
    if sent.lower() != eth_tx_hash.lower():
        logger.warning("Broadcast reported %s; keeping signed hash %s", sent, eth_tx_hash)
    await _mirror_trade_state(cfg, str(row["ref_id"]), "releasing", {**row, "eth_tx_hash": eth_tx_hash})
    logger.info(
        "Settlement %s: broadcast %s ETH to %s (tx %s, gas %d) — awaiting receipt proof",
        row["id"],
        amount_eth,
        seller_eth,
        eth_tx_hash,
        gas_limit,
    )


async def _verify_settlement_release_outcome(row: dict[str, Any]) -> tuple[str, str]:
    """(outcome, reason) for the trade's ETH release — the shared ETH-9b
    composer (receipt at depth wins; nonce alone is never proof)."""
    fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"]))
    if not fresh:
        return "unknown", "verify_error"
    # ait_tx_hash is only read for log context by the composer — give it a
    # readable label for this lane's rows.
    fresh.setdefault("ait_tx_hash", f"{row['kind']}:{row['ref_id']}")
    return await wdm._compose_release_outcome_detail(fresh)


# --- escrow sweeps (amount→buyer, fee→treasury; or lock→seller) --------------


def _sweep_fee_ait() -> Decimal:
    """Each escrow sweep spends the standard transfer fee on top."""
    return _FEE_AIT


def _inflight_sweep(exclude_id: str | None = None) -> bool:
    """Any unsealed escrow outflow — union of both tables sharing the
    escrow's nonce space. ``exclude_id`` lets a row continue to its next
    leg right after proving its own intent sealed; it is applied inside
    the query (#3371) so a second in-flight settlement can never hide
    behind the excluded row's ``LIMIT 1`` slot."""
    if get_exchange_inflight_sweep(exclude_id=exclude_id) is not None:
        return True
    return get_sell_inflight_sweep() is not None


def _expected_sweep(cfg: ExchangeCfg, row: dict[str, Any]) -> tuple[str, int, str]:
    """(recipient, amount_units, exs_ref) the row's in-flight escrow outflow
    must match — the current leg: settle leg1 amount→buyer while
    settle_ait_tx_hash is empty, leg2 fee→treasury after; refund legs send
    amount+fee (order_refund rows carry fee 0 = the whole lock)."""
    if row["status"] in ("settling", "queued_fee_settle"):
        if row.get("settle_ait_tx_hash"):
            return (
                canonical_address(cfg.escrow.treasury_address),
                ait_to_units(Decimal(str(row["fee_ait"] or 0))),
                str(row["id"]),
            )
        return canonical_address(str(row["buyer_address"])), ait_to_units(Decimal(str(row["amount_ait"]))), str(row["id"])
    return (
        canonical_address(str(row["seller_address"])),
        ait_to_units(Decimal(str(row["amount_ait"])) + Decimal(str(row["fee_ait"] or 0))),
        str(row["id"]),
    )


async def _find_escrow_outflow(cfg: ExchangeCfg, nonce: int, to_address: str, amount_units: int, exs_ref: str) -> dict | None:
    """The sealed escrow outflow this row's intent produced — nonce AND
    recipient AND amount AND ``payload.exs_ref`` must all match, so a
    foreign transaction at the same nonce can never be credited here."""
    # 3349: cursor-bounded scan window first, then a bounded deep
    # continuation below its floor — same contract as the sell lane's
    # resolver; a match older than the deep bound falls through to the
    # nonce logic, never a blind re-send.
    txs = await sellmon._fetch_transfers_scan(cfg.escrow.escrow_address)
    outflow = _match_exchange_outflow(txs, cfg.escrow.escrow_address, nonce, to_address, amount_units, exs_ref)
    if outflow is not None:
        return outflow
    floor = sellmon._escrow_window_floor(txs)
    if floor is None:
        return None
    deep = await sellmon._fetch_escrow_below(cfg.escrow.escrow_address, floor)
    return _match_exchange_outflow(deep, cfg.escrow.escrow_address, nonce, to_address, amount_units, exs_ref)


def _outflow_ref_verdict_exchange(tx: dict[str, Any], escrow_address: str, lock_tx_hash: str, row_id: str) -> str:
    """Reference verdict for one scan row (#5092): 'exact' when the payload
    carries this lock's ``exs_lock`` (hash-unique, adopt-capable), 'legacy'
    when it carries only this row's ``exs_ref`` (row ids can collide across
    a restore boundary — hold-only evidence), 'inconclusive' when a
    reference-carrying outflow is not yet sealed, else 'foreign'.
    """
    payload = tx.get("payload") or {}
    carries_ref = payload.get("exs_lock") == lock_tx_hash or payload.get("exs_ref") == row_id
    if not carries_ref:
        return "foreign"
    sender = (tx.get("sender") or tx.get("from") or "").lower()
    if sender != escrow_address.lower():
        return "foreign"
    if not wdm.tx_sealed_confirmed(tx):
        return "inconclusive"
    if payload.get("exs_lock") == lock_tx_hash:
        return "exact"
    return "legacy"


async def _scan_exchange_outflows_by_ref(cfg: ExchangeCfg, lock_tx_hash: str, row_id: str) -> dict[str, list[dict[str, Any]]]:
    """Reference-primary scan for ALL sealed escrow outflows tied to this
    settlement (#5092). ``_find_escrow_outflow`` answers "did THIS intent
    land" for rows that still have one; a restored row has none — the
    reference alone is the evidence. Returns {"exact": [...], "legacy":
    [...]} — exact = payload.exs_lock matches the lock hash (adopt-capable),
    legacy = only payload.exs_ref matches the row id (hold-only, ids can
    collide across a restore). RAISES when the scan cannot prove absence —
    transport failure or an unsealed reference-carrier — the caller must
    fail closed, never sign.
    """
    exact: list[dict[str, Any]] = []
    legacy: list[dict[str, Any]] = []

    # #5217: the counter snapshot comes FIRST — before the first list page —
    # a carrier sealing mid-scan either shows confirmed in the list or
    # postdates the snapshot, and neither reads as dead.
    from .bridge_withdraw_shared import scan_counter_snapshot

    counter = await scan_counter_snapshot(cfg.escrow.escrow_address)

    async def _classify_rows(rows: list[dict[str, Any]]) -> None:
        for tx in rows:
            verdict = _outflow_ref_verdict_exchange(tx, cfg.escrow.escrow_address, lock_tx_hash, row_id)
            if verdict == "exact":
                exact.append(tx)
            elif verdict == "legacy":
                legacy.append(tx)
            elif verdict == "inconclusive":
                # #5199: a carrier whose nonce slot is consumed can never
                # seal — the redrive dead proof generalised to scan rows;
                # everything unproven keeps failing closed.
                if await ref_carrier_provably_dead(tx, counter):
                    continue
                raise RuntimeError(f"reference-carrying tx {tx.get('tx_hash')} unsealed — scan inconclusive")

    try:
        txs = await sellmon._fetch_transfers_scan(cfg.escrow.escrow_address)
    # any fetch failure is inconclusive — broad catch deliberate
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"exchange outflow reference scan window failed: {e}") from e
    await _classify_rows(txs)
    floor = sellmon._escrow_window_floor(txs)
    if floor is None:
        return {"exact": exact, "legacy": legacy}
    try:
        deep = await sellmon._fetch_escrow_below(cfg.escrow.escrow_address, floor)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"exchange outflow reference scan deep walk failed: {e}") from e
    await _classify_rows(deep)
    return {"exact": exact, "legacy": legacy}


def _tx_recipient(tx: dict[str, Any]) -> str:
    return (tx.get("recipient") or tx.get("to") or "").lower()


def _leg_shapes(cfg: ExchangeCfg, row: dict[str, Any]) -> dict[str, tuple[str, int]]:
    """The (recipient, amount_units) each possible outflow leg of this row
    would take — leg1 amount→buyer, leg2 fee→treasury, refund amount+fee→
    seller. Leg-shape identity lets the prior-outflow classifier tell a
    conflict from the expected prerequisite (a leg-1 outflow is neutral
    context when the leg-2 sweep is due)."""
    leg1 = _expected_sweep(cfg, {**row, "settle_ait_tx_hash": None, "status": "settling"})
    leg2 = _expected_sweep(cfg, {**row, "settle_ait_tx_hash": "0xpad", "status": "settling"})
    refund = _expected_sweep(cfg, {**row, "status": "refunding"})
    return {
        "leg1": (str(leg1[0]).lower(), int(leg1[1])),
        "leg2": (str(leg2[0]).lower(), int(leg2[1])),
        "refund": (str(refund[0]).lower(), int(refund[1])),
    }


def _matches_leg(tx: dict[str, Any], shape: tuple[str, int]) -> bool:
    return _tx_recipient(tx) == shape[0] and int(tx.get("value") or 0) == shape[1]


def _classify_prior_outflows(
    exact: list[dict[str, Any]],
    legacy: list[dict[str, Any]],
    intent_leg: str,
    shapes: dict[str, tuple[str, int]],
) -> tuple[str, dict[str, Any] | None]:
    """#5092: what the sealed chain evidence means for this sweep intent.

    Returns ('proceed'|'adopt'|'hold', outflow?). Exact reference evidence:
    a current-leg match adopts (chain truth, never pay again); a neutral
    prerequisite leg-1 shape under a leg-2 intent neither adopts nor
    conflicts; anything else holds — the lock's value already moved some
    other way. Legacy row-id evidence never adopts — a fresh post-restore
    row can collide with a lost row's id — it only ever holds.
    """
    expected = shapes[intent_leg]
    for tx in exact:
        if _matches_leg(tx, expected):
            return "adopt", tx
    for tx in exact:
        if intent_leg == "leg2" and _matches_leg(tx, shapes["leg1"]):
            continue  # the expected prerequisite, not evidence against this leg
        return "hold", tx
    for tx in legacy:
        if intent_leg == "leg2" and _matches_leg(tx, shapes["leg1"]):
            # Same neutrality for legacy leg-1 evidence: the inline re-check
            # only asks whether leg 2 is already sealed — the leg-1 outflow
            # that brought the row here (already nonce-matched by the
            # resolver) is its prerequisite, never a conflict. Without this
            # every in-flight upgrade-transition settle would park forever.
            continue
        return "hold", tx
    return "proceed", None


def _match_exchange_outflow(
    txs: list[dict[str, Any]],
    escrow_address: str,
    nonce: int,
    to_address: str,
    amount_units: int,
    exs_ref: str,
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
        if recipient == to_address.lower() and int(tx.get("value") or 0) == amount_units and payload.get("exs_ref") == exs_ref:
            return tx
    return None


async def _refund_release_recheck(cfg: ExchangeCfg, row: dict[str, Any], intent_status: str, prior_status: str) -> bool:
    """#5014: True when a refund sweep must NOT sign because the recorded ETH
    release is not proven never sent.

    A refund sweep is only honest on positive proof of no send. Operator
    verbs gate on this too, but the machine's own paths (release-failure
    resolver, inflight resume, redriven rows) reach the sweep directly —
    the re-check must live where value actually moves. Rows without a
    recorded release intent never paid ETH (order_refund, pre-release
    parks) and pass trivially. 'sent' AND 'unknown' both refuse: unknown
    is not evidence the value never moved. The park target is the
    release-verification lane — needs_review re-verifies every poll and
    resolves the row honestly (sent → released → the SETTLE lane pays the
    seller its owed AIT; proven not-sent → refund)."""
    if intent_status != "refunding" or not _settlement_release_intent_recorded(row):
        return False
    outcome, eth_reason = await _verify_settlement_release_outcome(row)
    if outcome == "not_sent":
        return False
    await _set_status_and_mirror(
        cfg,
        row,
        "needs_review",
        error=(
            f"refund sweep refused — recorded ETH release outcome is {outcome!r} ({eth_reason}), "
            "not proven never sent; the release-verification lane owns this row"
        ),
        expected_statuses={prior_status},
    )
    logger.error(
        "Settlement %s: refund sweep blocked — ETH release outcome %s (%s); parked needs_review",
        row["id"],
        outcome,
        eth_reason,
    )
    return True


async def _inbound_lock_sweep_verdict(cfg: ExchangeCfg, row: dict[str, Any], prior_status: str) -> str | None:
    """#2888/#3379: the inbound-lock canonical verdict gating any escrow
    outflow — None when the sweep may proceed, the sweep's outcome
    otherwise. Never build an escrow outflow on an inbound lock the
    canonical chain no longer seals — that pays out AIT that never
    arrived (settle legs) or "refunds" AIT that was never escrowed.
    """
    lock_tx_hash = row.get("lock_tx_hash")
    if not lock_tx_hash and not _legacy_anchorless(row):
        # #3379: anchor-less non-legacy row — same fail-closed park as
        # a reorged lock. No escrow outflow without proof the inbound
        # lock is canonical and deep enough.
        await _set_status_and_mirror(
            cfg,
            row,
            "needs_review_sweep",
            error="settlement row has no lock_tx_hash anchor — refusing unverified escrow outflow",
            expected_statuses={prior_status},
        )
        logger.error("Settlement %s: no lock anchor — escrow sweep refused", row["id"])
        return "reorged"
    if lock_tx_hash:
        state, _canonical_tx = await _inbound_lock_state(str(lock_tx_hash))
        if state == "reorged":
            await _set_status_and_mirror(
                cfg,
                row,
                "needs_review_sweep",
                error=f"inbound lock {lock_tx_hash} no longer canonically sealed — refusing unbacked escrow outflow",
                expected_statuses={prior_status},
            )
            logger.error(
                "Settlement %s: inbound lock %s vanished from the canonical chain — sweep refused",
                row["id"],
                lock_tx_hash,
            )
            return "reorged"
        if state == "wait":
            return "deferred"
    return None


def _intent_leg(row: dict[str, Any], intent_status: str) -> str:
    """Which outflow leg this sweep intent would sign (#5092)."""
    if intent_status == "refunding":
        return "refund"
    return "leg2" if row.get("settle_ait_tx_hash") else "leg1"


async def _adopt_prior_outflow(
    cfg: ExchangeCfg, row: dict[str, Any], prior: dict[str, Any], intent_leg: str, prior_status: str
) -> str:
    """#5092: chain truth adopted for the current leg — the value already
    moved exactly as this sweep intended, so the row advances to the
    post-leg state WITHOUT a fresh signature. Adoption never chains the
    inline leg-2 signing: later legs start through the gated sweep path on
    the next pass, so an already-sealed legacy leg can never be re-signed.
    The adoption alert is the restore detector.
    """
    sealed_hash = str(prior.get("tx_hash") or prior.get("hash") or "")
    row_id = str(row["id"])
    if intent_leg == "refund":
        await _set_status_and_mirror(cfg, row, "refunded", refund_tx_hash=sealed_hash, expected_statuses={prior_status})
    elif intent_leg == "leg1":
        # #5219: the adoption must NOT write 'settling' — that status is
        # counted in-flight by _inflight_sweep(), and the adopted row carries
        # no stored payment, so _escrow_sweep would self-block on its own row
        # forever (the #5013 trap), freezing every escrow payment in both
        # lanes with no admin exit. 'queued_fee_settle' is the fee-leg park:
        # not counted in flight, and _resolve_sweep's parked-fee branch
        # re-enters the gated sweep next pass — leg 2 signs (or adopts when
        # the chain carries it too) exactly as the fee-deficit park does.
        await _update_with_retry(
            row_id,
            "queued_fee_settle",
            settle_ait_tx_hash=sealed_hash,
            error=f"leg-1 outflow adopted from chain ({sealed_hash}) — ledger restore suspected; leg 2 re-evaluates next pass",
            expected_statuses={prior_status},
        )
    else:
        # When the caller already proved leg 1 (the inline re-check path
        # passes the patched row carrying it), keep both hashes on the row.
        extra: dict[str, Any] = {}
        if row.get("settle_ait_tx_hash"):
            extra["settle_ait_tx_hash"] = str(row["settle_ait_tx_hash"])
        await _set_status_and_mirror(
            cfg, row, "settled", settle_fee_tx_hash=sealed_hash, expected_statuses={prior_status}, **extra
        )
    logger.critical(
        "ALERT: settlement %s already has a sealed escrow outflow %s for this leg — adopted instead of "
        "sweeping again; the ledger was restored from before the sweep. Hold and reconcile per the "
        "restore runbook",
        row_id,
        sealed_hash,
    )
    return "adopted"


async def _prior_outflow_gate_exchange(
    cfg: ExchangeCfg, row: dict[str, Any], intent_status: str, prior_status: str
) -> str | None:
    """#5092: chain truth before any escrow sweep signature. Returns the
    sweep's outcome when the gate decides ('deferred'/'adopted'/'held'),
    None when no prior outflow exists and signing may proceed.

    An intent-less row is not proof this lock's value never moved — a
    restored ledger is exactly that shape with the sweep already sealed on
    chain. Exact lock-reference evidence adopts same-direction movement and
    holds cross-direction; legacy row-id evidence only ever holds (row ids
    can collide across a restore boundary); an inconclusive scan defers —
    fail closed, never guess.
    """
    lock_tx_hash = row.get("lock_tx_hash")
    if not lock_tx_hash:
        return None  # the anchorless-refusal path above already parked this row
    leg = _intent_leg(row, intent_status)
    try:
        found = await _scan_exchange_outflows_by_ref(cfg, str(lock_tx_hash), str(row["id"]))
    except RuntimeError as e:
        logger.error("Settlement %s: outflow reference scan inconclusive — sweep deferred: %s", row["id"], e)
        # #5199: the auditor's second sentence — a row that cannot act must
        # SHOW why, not just log it. Best-effort same-status error write,
        # CAS-guarded so a moved-on row is never rewritten; a write failure
        # must never break the sweep path itself.
        try:
            await _update_with_retry(
                str(row["id"]),
                prior_status,
                error=f"escrow sweep deferred — the outflow scan cannot prove no prior payment: {e}",
                expected_statuses={prior_status},
            )
        except Exception as write_exc:  # noqa: BLE001
            logger.error("Settlement %s: deferral reason write failed (visibility only): %s", row["id"], write_exc)
        return "deferred"
    if not found["exact"] and not found["legacy"]:
        return None
    verdict, evidence = _classify_prior_outflows(found["exact"], found["legacy"], leg, _leg_shapes(cfg, row))
    if verdict == "proceed":
        return None
    if evidence is None:
        # A classifier contract violation must never sign either — defer.
        logger.error("Settlement %s: outflow classifier returned %s without evidence — deferred", row["id"], verdict)
        return "deferred"
    if verdict == "adopt":
        return await _adopt_prior_outflow(cfg, row, evidence, leg, prior_status)
    ev_hash = str(evidence.get("tx_hash") or evidence.get("hash") or "")
    await _set_status_and_mirror(
        cfg,
        row,
        "needs_review_sweep",
        error=(
            f"conflicting sealed escrow outflow {ev_hash} exists for this lock — held for operator "
            f"reconciliation; restore suspected"
        ),
        expected_statuses={prior_status},
    )
    logger.critical(
        "ALERT: settlement %s sweep refused — a sealed outflow %s already moved this lock's value the "
        "OTHER way (or carries only weak legacy row-id evidence); held needs_review_sweep. Restore "
        "suspected — reconcile per the restore runbook",
        row["id"],
        ev_hash,
    )
    return "held"


async def _escrow_sweep(
    cfg: ExchangeCfg,
    row: dict[str, Any],
    intent_status: str,
    fee_park_status: str,
    *,
    expected_status: str | None = None,
) -> str:
    """Start the row's next escrow outflow — serialized across both sweep
    lanes, float-checked, intent persisted before broadcast (ETH-9).

    ``expected_status`` is the CAS predicate (#1918): the ledger status the
    row held when this pass read it. Callers that hand in a status-patched
    row (``{**row, "status": ...}``) must pass the *ledger* status here —
    the patched value describes the intent, not the row's current state.

    The whole check→nonce→sign→intent→broadcast section runs under the
    shared ``AIT_ESCROW_SWEEP_LOCK`` so the sell lane cannot interleave a
    colliding nonce (ESCROW-SWEEP-NONCE-RACE-1, #1920).
    """
    prior_status = expected_status or str(row["status"])
    async with sellmon.AIT_ESCROW_SWEEP_LOCK:
        if _inflight_sweep():
            logger.info("Settlement %s: escrow sweep deferred — another sweep in flight", row["id"])
            return "deferred"
        # #5014: the refund ETH-outcome re-check lives where value moves —
        # see _refund_release_recheck.
        if await _refund_release_recheck(cfg, row, intent_status, prior_status):
            return "release_outcome_blocked"
        # #2888: never build an escrow outflow on an inbound lock the
        # canonical chain no longer seals — extracted cluster, see
        # _inbound_lock_sweep_verdict.
        lock_verdict = await _inbound_lock_sweep_verdict(cfg, row, prior_status)
        if lock_verdict is not None:
            return lock_verdict
        # #5092: chain truth before any fresh signature — a restored row
        # has no intent, so the absence of one proves nothing.
        gated = await _prior_outflow_gate_exchange(cfg, row, intent_status, prior_status)
        if gated is not None:
            return gated
        to_address, amount_units, exs_ref = _expected_sweep(cfg, row)
        try:
            # #3374: strict parse — the lenient canonical_address lets
            # str(None)→"none" through, and a parked order_refund with no
            # sender would get an escrow transfer signed to "none".
            to_address = canonical_address(str(to_address), strict=True)
        except ValueError as e:
            await _set_status_and_mirror(
                cfg,
                row,
                "needs_review_sweep",
                error=f"escrow sweep recipient does not parse as an address ({e}) — operator resolution needed",
                expected_statuses={prior_status},
            )
            logger.error("Settlement %s: escrow sweep recipient invalid — refusing to sign: %s", row["id"], e)
            return "bad_recipient"
        amount_ait = units_to_ait(amount_units)
        nonce, balance = await sellmon._account_view(cfg.escrow.escrow_address)
        required = amount_ait + _sweep_fee_ait()
        if balance < required:
            deficit = required - balance
            await _update_with_retry(
                str(row["id"]),
                fee_park_status,
                error=f"escrow fee float deficit {deficit} AIT (need {required}, have {balance})",
                expected_statuses={prior_status},
            )
            return "fee_parked"
        sweep_payload = {"exs_ref": exs_ref, "reason": row["status"]}
        if row.get("lock_tx_hash"):
            # #5092: the lock-reference is the restore-decidable evidence —
            # hash-unique, never colliding across a restore boundary the
            # way row ids can.
            sweep_payload["exs_lock"] = str(row["lock_tx_hash"])
        signed_tx = await sellmon._sign_escrow_transfer(cfg.escrow, to_address, amount_ait, sweep_payload, nonce)
        refusal = await _persist_fresh_intent(str(row["id"]), intent_status, prior_status, nonce, signed_tx)
        if refusal is not None:
            return "deferred"
        tx_hash = await sellmon._broadcast_ait_tx(signed_tx)
        logger.info(
            "Settlement %s: escrow sweep broadcast (%s AIT -> %s, nonce %d, tx %s) — awaiting seal",
            row["id"],
            amount_ait,
            to_address,
            nonce,
            tx_hash,
        )
        return "sent"


async def _resolve_sweep(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    """Resolve an in-flight 'settling'/'refunding' intent, or start the next
    leg / next sweep when the intent slot is stale.

    Terminal status comes only from the chain: the sealed outflow matching
    nonce+recipient+amount+exs_ref. Settle is two legs — leg1 (amount→buyer)
    sealing triggers leg2 (fee→treasury): sign first, then ONE update
    records leg1's hash and leg2's intent together, so the intent fields
    always describe the currently unsealed leg."""
    row_id = str(row["id"])
    status = str(row["status"])
    if status == "queued_fee_settle" and _expected_sweep(cfg, row)[1] <= 0:
        # A row parked by an older build with a zero/sub-unit fee — no fee
        # leg is owed, settle straight away.
        await _set_status_and_mirror(cfg, row, "settled", expected_statuses={status})
        return
    if status in ("queued_fee_settle", "queued_fee_refund"):
        # Fee-float park — retry the same leg's sweep initiation.
        intent = "settling" if status == "queued_fee_settle" else "refunding"
        await _escrow_sweep(cfg, row, intent, status)
        return
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        # No live intent — start this leg's sweep (settle leg1 after
        # 'released', or a refund sweep from 'refund_pending').
        await _escrow_sweep(cfg, row, status, "queued_fee_settle" if status == "settling" else "queued_fee_refund")
        return
    to_address, amount_units, exs_ref = _expected_sweep(cfg, row)
    outflow = await _find_escrow_outflow(cfg, int(nonce), to_address, amount_units, exs_ref)
    if outflow is not None:
        # #2891: a depth-0 'sealed' match is not proof — the block can still
        # reorg out, and _handle_sealed_sweep writes terminal/leg-advance
        # status on it. Require canonical seal + seal_depth first; a
        # phantom match falls through to the nonce logic below.
        gate = await sellmon._outflow_terminal_gate(cfg.seal_depth, outflow)
        if gate == "wait":
            return
        if gate == "sealed":
            await _handle_sealed_sweep(cfg, row, outflow)
            return
    # No matching sealed outflow: consumed nonce by a foreign tx is
    # undecidable → needs_review_sweep; a still-free nonce means the
    # broadcast never landed → re-broadcast the stored blob (identical
    # signature, never a second payment).
    account_nonce, _balance = await sellmon._account_view(cfg.escrow.escrow_address)
    if account_nonce > int(nonce):
        await _update_with_retry(
            row_id,
            "needs_review_sweep",
            error=f"escrow nonce {nonce} consumed by an unmatched transaction",
            expected_statuses={status},
        )
        logger.error("Settlement %s: escrow nonce %d sealed to an unmatched tx — needs review", row_id, nonce)
        return
    # #3371: the resolver used to re-broadcast the stored blob with no
    # serialization re-check — an operator requeue/confirm-swept (or any
    # second in-flight row) could put two escrow sweeps in flight at
    # once. Re-enter the sweep lock and re-check the two-table union
    # (self excluded — this row IS the in-flight one) before broadcasting;
    # a blocked row simply retries next poll.
    async with sellmon.AIT_ESCROW_SWEEP_LOCK:
        if _inflight_sweep(exclude_id=row_id):
            logger.info(
                "Settlement %s: sweep re-broadcast deferred — another escrow sweep is in flight",
                row_id,
            )
            return
        await _rebroadcast_stored_blob(row, row_id, status)


async def _rebroadcast_stored_blob(row: dict[str, Any], row_id: str, status: str) -> None:
    """Re-broadcast the row's stored escrow sweep blob while its nonce stays
    free — bounded by ``sweep_rebroadcasts`` (#3043): an unlandable blob
    escalates to needs_review_sweep after the budget instead of looping
    every poll forever and head-of-line blocking every escrow settlement
    in both lanes (the inflight union covers sell locks too)."""
    stored = row.get("escrow_out_tx")
    if not stored:
        await _update_with_retry(
            row_id,
            "needs_review_sweep",
            error="escrow sweep blob missing",
            expected_statuses={status},
        )
        return
    if sellmon._sweep_rebroadcasts_exhausted(row):
        await _update_with_retry(
            row_id,
            "needs_review_sweep",
            error=(
                f"escrow sweep blob unlandable after {int(row.get('sweep_rebroadcasts') or 0)} "
                "re-broadcasts — nonce still free, blob never sealed; needs operator review"
            ),
            expected_statuses={status},
        )
        logger.critical(
            "ALERT: settlement %s escrow sweep blob unlandable after %s re-broadcasts — "
            "needs_review_sweep; the lane is unblocked for operator review",
            row_id,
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
    head = await sellmon._chain_height()
    last_height = int(row.get("sweep_last_height") or 0)
    rebroadcasts = int(row.get("sweep_rebroadcasts") or 0)
    if last_height and head > last_height:
        rebroadcasts += 1
    # Persist the consumed re-broadcast BEFORE broadcasting — same
    # intent-before-send discipline; a crash between broadcast and
    # count-write must not lose budget and loop unbounded. The write
    # lands every poll (counted or not) so it doubles as the CAS guard:
    # a row that moved on is never re-broadcast for.
    if not await _update_with_retry(
        row_id,
        status,
        sweep_rebroadcasts=rebroadcasts,
        sweep_last_height=max(last_height, head),
        expected_statuses={status},
    ):
        logger.warning("Settlement %s: re-broadcast count write lost CAS — row moved on; not re-broadcasting", row_id)
        return
    tx_hash = await sellmon._broadcast_ait_tx(json.loads(stored))
    logger.info(
        "Settlement %s: re-broadcast stored %s blob (tx %s, attempt %s) — still in flight",
        row_id,
        status,
        tx_hash,
        rebroadcasts,
    )


async def _handle_sealed_sweep(cfg: ExchangeCfg, row: dict[str, Any], outflow: dict[str, Any]) -> None:
    """The sealed outflow matching this row's intent — terminal status for
    refunds, leg-1→leg-2 advance for settles, or the fee-leg seal.

    Leg 1 sealing triggers leg 2: sign first, then ONE update records
    leg1's hash and leg2's intent together, so the intent fields always
    describe the currently unsealed leg."""
    row_id = str(row["id"])
    status = str(row["status"])
    nonce = row.get("escrow_out_nonce")
    sealed_hash = outflow.get("tx_hash") or outflow.get("hash")
    if status == "refunding":
        await _set_status_and_mirror(cfg, row, "refunded", refund_tx_hash=sealed_hash, expected_statuses={status})
        logger.info("Settlement %s: refund sealed at escrow nonce %d", row_id, nonce)
        return
    if not row.get("settle_ait_tx_hash"):
        # Leg 1 sealed — sign leg 2 and persist (hash + new intent) in
        # one update, then broadcast. A crash before the update replays
        # the whole step next poll: leg2 is never broadcast unsigned.
        # Another lane may still hold an unsigned intent at the same
        # nonce — leg-2 defers in that case; the sealed leg-1 outflow is
        # simply re-found next poll. The whole check→nonce→sign→intent→
        # broadcast section runs under the shared AIT_ESCROW_SWEEP_LOCK
        # so the sell lane cannot interleave a colliding nonce (#1920).
        async with sellmon.AIT_ESCROW_SWEEP_LOCK:
            if _inflight_sweep(exclude_id=row_id):
                logger.info("Settlement %s: fee leg deferred — another sweep in flight", row_id)
                return
            to2, amount2, ref2 = _expected_sweep(cfg, {**row, "settle_ait_tx_hash": sealed_hash})
            if amount2 <= 0:
                # EXCHANGE_FEE_PCT=0 or a fee under one chain unit — sending
                # leg 2 would be a zero-value transfer; leg 1 alone settles.
                await _set_status_and_mirror(cfg, row, "settled", settle_ait_tx_hash=sealed_hash, expected_statuses={status})
                logger.info("Settlement %s: leg 1 sealed, no fee owed — settled", row_id)
                return
            nonce2, balance = await sellmon._account_view(cfg.escrow.escrow_address)
            leg2_ait = units_to_ait(amount2)
            if balance < leg2_ait + _sweep_fee_ait():
                await _update_with_retry(
                    row_id,
                    "queued_fee_settle",
                    settle_ait_tx_hash=sealed_hash,
                    error=f"escrow fee float deficit before fee leg (need {leg2_ait + _sweep_fee_ait()}, have {balance})",
                    expected_statuses={status},
                )
                return
            # #5092: the restore shape reaches here too — a backup carrying
            # leg 1's intent while the chain already sealed BOTH legs would
            # inline-sign leg 2 a second time. Chain truth first.
            gated2 = await _prior_outflow_gate_exchange(
                cfg, {**row, "settle_ait_tx_hash": sealed_hash}, "settling", str(row["status"])
            )
            if gated2 is not None:
                return
            leg2_payload = {"exs_ref": ref2, "reason": "settle_fee"}
            if row.get("lock_tx_hash"):
                leg2_payload["exs_lock"] = str(row["lock_tx_hash"])
            signed2 = await sellmon._sign_escrow_transfer(cfg.escrow, to2, leg2_ait, leg2_payload, nonce2)
            verdict2, blocker2 = await _write_intent_guarded(
                row_id,
                "settling",
                settle_ait_tx_hash=sealed_hash,
                escrow_out_nonce=nonce2,
                escrow_out_tx=json.dumps(signed2),
                # Leg 2 is a fresh intent — fresh re-broadcast budget
                # (#3043) and fresh height baseline (#3355).
                sweep_rebroadcasts=0,
                sweep_last_height=0,
                expected_statuses={status},
            )
            if verdict2 != "ok":
                # CAS lost (#1918) — or, #5017, another lane's sweep entered
                # flight since leg 1: the guarded write's union check (this
                # row self-excluded) is what closes the cross-process race.
                # Either way leg 2 must not broadcast for a state nobody owns.
                logger.warning(
                    "Settlement %s: fee-leg intent write refused (%s%s) — not broadcasting",
                    row_id,
                    verdict2,
                    f", {blocker2['lane']} sweep {blocker2['id']} in flight" if blocker2 else "",
                )
                return
            tx_hash2 = await sellmon._broadcast_ait_tx(signed2)
            logger.info("Settlement %s: fee leg broadcast (tx %s, nonce %d)", row_id, tx_hash2, nonce2)
        return
    await _set_status_and_mirror(cfg, row, "settled", settle_fee_tx_hash=sealed_hash, expected_statuses={status})
    logger.info("Settlement %s: fee leg sealed — settled", row_id)


async def _mirror_pass(cfg: ExchangeCfg) -> int:
    """Replay the mirror for every trade-kind ledger row, including terminal
    ones — a transition-time post that failed would otherwise leave the
    tape behind forever once the row leaves the open worklist."""
    conn = _connect_bridge_db()
    try:
        # #3373: the pass used to re-read exchange.db for EVERY trade row
        # ever — O(all history) exchange.db opens + mirror posts per poll.
        # Rows whose mirror is already confirmed at the ledger status
        # (``mirror:<ref>`` mark detail == status) or whose trade is gone
        # from exchange.db (``mirror_absent:<ref>`` mark) are filtered out
        # in SQL; only rows that actually need a replay are returned.
        rows = conn.execute(
            "SELECT s.id, s.kind, s.ref_id, s.status, s.eth_tx_hash, s.settle_ait_tx_hash, "
            "s.settle_fee_tx_hash, s.refund_tx_hash "
            "FROM exchange_settlements s WHERE s.kind = 'trade' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM exchange_monitor_marks m "
            "  WHERE (m.mark = 'mirror:' || s.ref_id AND m.detail = s.status) "
            "     OR m.mark = 'mirror_absent:' || s.ref_id"
            ")"
        ).fetchall()
    finally:
        conn.close()  # ratchet: unawaited-async
    mirrored = 0
    for r in rows:
        row = {
            "id": r[0],
            "kind": r[1],
            "ref_id": r[2],
            "status": r[3],
            "eth_tx_hash": r[4],
            "settle_ait_tx_hash": r[5],
            "settle_fee_tx_hash": r[6],
            "refund_tx_hash": r[7],
        }
        ref_id = int(row["ref_id"])
        status = str(row["status"])
        if await _mirror_trade_state(cfg, str(ref_id), status, row):
            # Confirmed at target — record which status was synced so the
            # next poll skips the exchange.db read entirely. Upsert (not
            # insert) because the detail legitimately changes as the
            # ledger status advances.
            upsert_monitor_mark(f"mirror:{ref_id}", detail=status, outcome="synced")
        mirrored += 1
    return mirrored


# --- per-status handlers -----------------------------------------------------


# #5016: consecutive absent probes before the reorg verdict — the sell
# lane's #3347 rule, which the exchange lane never got. One 404 is a
# transient view (a restarting or lagging node, RPC flakiness), never
# proof of absence; the verdict is earned only by _INBOUND_ABSENT_POLLS
# consecutive absences, and any reappearance resets the count.
_INBOUND_ABSENT_POLLS = 3
_inbound_absent_counts: dict[str, int] = {}


async def _probe_lock_tx(tx_hash: str) -> tuple[str, dict[str, Any] | None]:
    """One raw canonical probe of an inbound lock tx — no absence repetition
    (#5016). ``("ok", tx)`` canonically sealed confirmed; ``("absent", None)``
    the canonical chain does not know the tx at all (a transient view OR a
    reorg — the caller's repetition rule decides which); ``("wait", tx|None)``
    RPC error or mempool-pending; ``("reorged", tx)`` present but sealed
    failed — deterministic chain content: the AIT leg never applied, no
    repetition needed."""
    try:
        tx = await sellmon._fetch_tx_by_hash(tx_hash)
    # RPC containment: fail closed, retry next poll
    except Exception as e:  # noqa: BLE001
        logger.error("Canonical recheck of exchange lock %s failed: %s", tx_hash, e)
        return "wait", None
    if tx is None:
        return "absent", None
    if wdm.tx_sealed_confirmed(tx):
        return "ok", tx
    return ("wait", tx) if tx.get("block_height") is None else ("reorged", tx)


async def _inbound_lock_state(tx_hash: str) -> tuple[str, dict[str, Any] | None]:
    """Canonical recheck of an inbound escrow lock tx (#2888) — same
    tri-state as the sell lane's ``_check_inbound_lock``: ``("ok", tx)``
    still canonically sealed 'confirmed', ``("wait", tx|None)`` transient
    (RPC error, back in the mempool, or a not-yet-repeated absence — #5016),
    ``("reorged", tx|None)`` the chain no longer seals it confirmed — the
    AIT never arrived, so nothing may be paid out against it."""
    state, tx = await _probe_lock_tx(tx_hash)
    if state != "absent":
        # Any answer other than absence resets the evidence — even a
        # mempool-pending or errored probe means the 404s were not
        # consecutive. (An RPC error verdict "wait" is conservative here:
        # it breaks the consecutive-absence chain either way.)
        _inbound_absent_counts.pop(tx_hash, None)
        return state, tx
    # #5151: a node still catching up answers 404 for locks that exist —
    # absence is only evidence when the witness's tip is current. A stale
    # or unreadable tip neither counts nor resets: earlier competently
    # gathered evidence stands, the stale poll is simply not data.
    tip_age = await sellmon._node_tip_block_age_s()
    if tip_age is None or tip_age > sellmon._NODE_TIP_MAX_BLOCK_AGE_S:
        logger.warning(
            "Exchange lock %s: canonical tx absent but the node tip is %s — no absence evidence while the node cannot see the lock's block",
            tx_hash,
            "unreadable" if tip_age is None else f"{tip_age:.0f}s stale",
        )
        return "wait", None
    seen = _inbound_absent_counts.get(tx_hash, 0) + 1
    _inbound_absent_counts[tx_hash] = seen
    if seen < _INBOUND_ABSENT_POLLS:
        logger.warning(
            "Exchange lock %s: canonical tx absent (%s/%s polls) — waiting before the reorg verdict",
            tx_hash,
            seen,
            _INBOUND_ABSENT_POLLS,
        )
        return "wait", None
    _inbound_absent_counts.pop(tx_hash, None)
    return "reorged", None


async def _release_admission_gate(cfg: ExchangeCfg, row: dict[str, Any]) -> bool:
    """#2888: canonical + seal-depth recheck gating the ETH release — the
    exchange lane previously funded orders and paid sellers on a depth-0
    'confirmed' lock with no revalidation (the sell lane's #1269 depth gate
    and #2889 canonical recheck were never ported). Returns True only when
    the recorded ``lock_tx_hash`` is still canonically sealed deep enough.
    Legacy rows without ``lock_tx_hash`` pass (pre-column residual).
    A reorged/failed-sealed lock fails closed: the row keeps its status,
    the reason lands on ``error``, and the ERROR log repeats each poll
    until the tx re-seals or an operator resolves it. #3379: only rows
    created before the anchor column existed pass anchor-less; newer rows
    without ``lock_tx_hash`` park at needs_review — they can be born
    anchor-less (pruned sell order / NULL backing_tx_hash) and must never
    release ETH or sweep escrow unverified."""
    lock_tx_hash = row.get("lock_tx_hash")
    if not lock_tx_hash:
        if _legacy_anchorless(row):
            return True
        await _update_with_retry(
            str(row["id"]),
            "needs_review",
            error="settlement row has no lock_tx_hash anchor — ETH release refused",
            expected_statuses={str(row["status"])},
        )
        logger.error("Settlement %s: no lock anchor — ETH release refused", row["id"])
        return False
    state, tx = await _inbound_lock_state(str(lock_tx_hash))
    if state == "wait":
        return False
    if state == "reorged":
        await _update_with_retry(
            str(row["id"]),
            str(row["status"]),
            error=f"inbound lock {lock_tx_hash} no longer canonically sealed — ETH release refused",
            expected_statuses={str(row["status"])},
        )
        logger.error(
            "Settlement %s: inbound lock %s vanished from the canonical chain — release refused",
            row["id"],
            lock_tx_hash,
        )
        return False
    try:
        head = await sellmon._chain_height()
    # height probe containment — release skipped
    except Exception as e:  # noqa: BLE001
        logger.error("Could not read chain height for seal-depth check on settlement %s: %s", row["id"], e)
        return False
    block_height = (tx or {}).get("block_height")
    if block_height is None or head - int(block_height) < cfg.seal_depth:
        return False
    return True


def _settlement_release_intent_recorded(row: dict[str, Any]) -> bool:
    """#3328: True when the settlement carries a persisted release intent.

    The 'releasing' intent write (``eth_tx_hash`` + ``release_nonce``)
    lands before broadcast; only a failure AFTER it may reach the
    not-sent resolver. A pre-intent failure left nothing on chain, so
    the row must stay open for retry, never be refunded as 'not_sent'.
    An unreadable row answers False — leaving it is always the safe side.
    """
    try:
        fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"]))
    # unreadable row: do not resolve blind
    except Exception:  # noqa: BLE001
        return False
    if not fresh:
        return False
    return bool(fresh.get("eth_tx_hash") or fresh.get("release_nonce") is not None)


def _settlement_age_seconds(row: dict[str, Any]) -> float:
    """Seconds since the settlement row was created; 0.0 on an
    unparseable/missing timestamp — the deadline must never fire on a row
    whose age cannot be proven (#3368, same fail-safe as the sell lane's
    ``_lock_age_seconds``)."""
    try:
        return (utc_now() - parse_stored(row.get("created_at"))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


async def _handle_locked(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    """'locked'/'queued_reserve': admit the trade to the ETH release —
    valid payout address, caps, shared-float reserve, then intent-before-
    broadcast release."""
    if _settlement_age_seconds(row) > cfg.release_deadline_seconds:
        # #3368: a pre-release row that can never pay — over the per-tx
        # cap, a dead reserve, a reorged lock — must not sit here
        # reserving its ETH forever (the sell lane's SELL_RELEASE_DEADLINE
        # equivalent, EXCHANGE_SETTLEMENT_RELEASE_DEADLINE here). The
        # refund lane replays the canonical mirror path
        # (locked→releasing→refund_pending→refunding→refunded), so the
        # tape sees the same states a release failure would produce.
        persisted = await _set_status_and_mirror(
            cfg,
            row,
            "refund_pending",
            error=f"release deadline passed ({int(cfg.release_deadline_seconds)}s) — refunding lock",
            expected_statuses={str(row["status"])},
        )
        if persisted:
            await _start_refund(cfg, row, "release deadline passed", from_status="refund_pending")
        return
    if not await _release_admission_gate(cfg, row):
        return
    try:
        await _release_eth_for_settlement(cfg, row)
    except ReserveHeldError:
        # #5092: the restore scan parked the row needs_review with its own
        # critical alert — pre-flight, nothing signed. Never resolve as a
        # release failure: the resolver would read 'not_sent' and refund
        # the lock for a payment the chain may already carry.
        return
    except wdm.ReserveUnknownError:
        # #3072: pre-flight reserve fault — nothing was signed or
        # broadcast. The refund resolver would verify 'not_sent' and pay
        # out a refund for what is really a temporary store fault; let
        # the row stay open so the next poll retries the release.
        raise
    # release failure resolved in-place, never raised into the poll
    except Exception as e:  # noqa: BLE001
        logger.error("ETH release failed for settlement %s: %s", row["id"], e)
        # #3328: only a persisted release intent ('releasing' + nonce +
        # hash, written before broadcast) may reach the not-sent resolver.
        # A pre-intent failure — gas/estimate RPC, balance read, release
        # key, flock — left nothing on chain; the row keeps 'locked'/
        # 'queued_reserve' and the next poll retries.
        if not _settlement_release_intent_recorded(row):
            logger.warning(
                "Settlement %s: pre-intent release failure — row stays %s for retry",
                row["id"],
                row["status"],
            )
            return
        await _resolve_release_failure(cfg, row, e)


async def _resolve_release_failure(cfg: ExchangeCfg, row: dict[str, Any], exc: Exception) -> None:
    """Refund only on positive proof the release never sent."""
    # The snapshot status is stale by now: the 'releasing' intent write
    # landed before the broadcast that raised. Re-read so the CAS
    # predicates on the status the ledger actually holds (#1918).
    fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"]))
    expected = {str(fresh["status"])} if fresh else {str(row["status"])}
    outcome, _reason = await _verify_settlement_release_outcome(row)
    if outcome == "sent":
        logger.warning("Settlement %s: ETH release confirmed despite error (%s)", row["id"], exc)
        await _set_status_and_mirror(cfg, row, "released", expected_statuses=expected)
    elif outcome == "not_sent":
        persisted = await _update_with_retry(
            str(row["id"]),
            "refund_pending",
            error=f"release failed: {exc}",
            expected_statuses=expected,
        )
        if not persisted:
            # CAS lost (#1918): the row moved on since the snapshot — no
            # refund sweep and no mirror for a state nobody owns.
            logger.warning(
                "Settlement %s: refund_pending write lost CAS (was %s) — row moved on; refund not started",
                row["id"],
                row["status"],
            )
            return
        await _mirror_trade_state(cfg, str(row["ref_id"]), "refund_pending", row)
        await _start_refund(cfg, row, f"release failed: {exc}", from_status="refund_pending")
    else:
        await _update_with_retry(
            str(row["id"]),
            "needs_review",
            error=f"release outcome unverifiable: {exc}",
            expected_statuses=expected,
        )
        logger.error("Settlement %s marked needs_review — release outcome unverifiable: %s", row["id"], exc)


async def _handle_inflight(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    """'releasing'/'needs_review': the ETH-9b resume
    check — sent → released, proven unsent → refund path, unknown → stays
    (needs_review rows park but keep re-verifying every poll)."""
    outcome, reason = await _verify_settlement_release_outcome(row)
    if outcome == "sent":
        await _set_status_and_mirror(cfg, row, "released", expected_statuses={row["status"]})
        logger.info("Settlement %s: ETH release confirmed on chain", row["id"])
    elif outcome == "not_sent":
        persisted = await _set_status_and_mirror(
            cfg, row, "refund_pending", error="release never reached the chain", expected_statuses={row["status"]}
        )
        if persisted:
            await _start_refund(cfg, row, "release never reached the chain", from_status="refund_pending")
    else:
        if row["status"] != "needs_review":
            await _set_status_and_mirror(
                cfg, row, "needs_review", error="release outcome unverifiable", expected_statuses={row["status"]}
            )
        age = wdm._release_intent_age_seconds(row)
        age_txt = f"{int(age)}s" if age != float("inf") else "unknown"
        if reason == "absent_in_grace":
            logger.warning(
                "Settlement %s (%s) not yet visible on-chain — inside absence grace; parked",
                row["id"],
                row["status"],
            )
        elif reason in ("chain_view", "nonce_pending") and age < wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS:
            # ETH-18 port: a pending/below-depth view on a just-broadcast
            # release is a normal delay, not an incident — WARNING like
            # the sell lane; verify_error and a consumed nonce keep ERROR.
            logger.warning(
                "Settlement %s (%s) not yet confirmed on-chain — reason=%s, age=%s (grace %ds); parked needs_review",
                row["id"],
                row["status"],
                reason,
                age_txt,
                wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS,
            )
        else:
            logger.error(
                "Settlement %s (%s) still unverifiable — needs review (reason=%s, age=%s)",
                row["id"],
                row["status"],
                reason,
                age_txt,
            )


async def _handle_released(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    """'released': re-verify the receipt each poll; on 'sent' start the
    settle sweeps, on 'not_sent' (reorg/dropped) refund the lock."""
    outcome, _reason = await _verify_settlement_release_outcome(row)
    if outcome == "sent":
        # The ledger still reads 'released' — the patched row only names
        # the intent the sweep is about to persist.
        await _escrow_sweep(cfg, {**row, "status": "settling"}, "settling", "queued_fee_settle", expected_status="released")
    elif outcome == "not_sent":
        persisted = await _set_status_and_mirror(
            cfg, row, "refund_pending", error="release transaction dropped or reverted", expected_statuses={row["status"]}
        )
        if persisted:
            await _start_refund(cfg, row, "release transaction dropped or reverted", from_status="refund_pending")


async def _refund_eth_payment_scan_gate(cfg: ExchangeCfg, row: dict[str, Any], prior_status: str) -> bool:
    """#5197: True when the refund sweep must NOT sign because the ETH-chain
    scan cannot prove the customer was never paid.

    Mirror of the sell lane's gate. #5014 refuses refunds for rows WITH a
    recorded release intent; the restore gap is rows WITHOUT one — the
    original timeline priced, paid and died before the intent write
    survived, so the restored row carries nothing. The deadline alone is
    not proof that nothing was paid: before the refund sweep signs, scan
    the ETH chain with the same primitive the release gate uses. Found or
    not provable — hold machine-terminal for operator reconciliation.
    order_refund rows have no ETH leg at all and pass trivially; a row
    with no valid payout address could never have been paid in any
    timeline (release admission validates it) and passes by construction.
    """
    if str(row.get("kind")) != "trade":
        return False

    async def _hold(detail: str) -> bool:
        await _set_status_and_mirror(
            cfg,
            row,
            "needs_review_sweep",
            error=(detail + "; held for operator reconciliation per the restore runbook"),
            expected_statuses={prior_status},
        )
        logger.critical(
            "ALERT: settlement %s held — automatic refund blocked: %s",
            row["id"],
            detail,
        )
        return True

    seller_eth = str(row.get("seller_eth_address") or "")
    if not wdm._is_valid_eth_address(seller_eth):
        return False
    eth_amount_raw = row.get("eth_amount")
    if eth_amount_raw in (None, "", "0"):
        return await _hold(
            "refund-time ETH payment scan cannot run — the row carries no priced amount "
            "(post-restore the original timeline may have priced and paid after the backup); "
            "the deadline alone is not proof that nothing was paid"
        )
    try:
        created = parse_stored(str(row.get("created_at") or ""))
    except (TypeError, ValueError):
        return await _hold("refund-time ETH payment scan has no usable created_at horizon")
    amount_wei = int(Decimal(str(eth_amount_raw)) * Decimal(10**18))
    try:
        head = int(await wdm._eth_rpc("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            wdm._eth_rpc,
            wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
            dest=seller_eth,
            amount_wei=amount_wei,
            since_ts=int(created.timestamp()) - 3600,
            exclude=frozenset(),
            head=head,
        )
    except _OPS_ERRORS as exc:
        return await _hold(f"refund-time ETH payment scan unreachable — absence unprovable: {exc}")
    # fail closed on any scan fault — an undecidable scan proves nothing either way
    except Exception as exc:  # noqa: BLE001
        return await _hold(f"refund-time ETH payment scan errored — absence unprovable: {exc}")
    verdict = scan.get("verdict")
    if verdict == "clean":
        return False
    if verdict == "match":
        return await _hold(
            f"refund-time ETH payment scan found a sealed payment {scan.get('tx_hash')} "
            f"of exactly {eth_amount_raw} ETH to {seller_eth} — refunding would double-compensate"
        )
    return await _hold(f"refund-time ETH payment scan verdict {verdict} — absence unprovable ({scan.get('detail')})")


async def _start_refund(cfg: ExchangeCfg, row: dict[str, Any], reason: str, *, from_status: str | None = None) -> None:
    """Initiate the escrow refund sweep for this row (retriable until the
    intent persists; in-flight rows belong to the resolver).

    ``from_status`` is the ledger status the row holds *now* (#1918): a
    caller that just wrote 'refund_pending' passes it so the sweep's CAS
    does not predicate on the stale snapshot status."""
    if await _refund_eth_payment_scan_gate(cfg, row, from_status or str(row["status"])):
        return
    try:
        await _escrow_sweep(
            cfg,
            {**row, "status": "refunding"},
            "refunding",
            "queued_fee_refund",
            expected_status=from_status or str(row["status"]),
        )
        return
    # refund sweep failure resolved by the resolver
    except Exception as e:  # noqa: BLE001
        logger.error("Refund sweep errored for settlement %s: %s", row["id"], e)
    fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"])) or {}
    if fresh.get("status") == "refunding":
        logger.error("Settlement %s: refund broadcast threw post-intent — the resolver will prove it", row["id"])


async def _process_settlement(cfg: ExchangeCfg, row: dict[str, Any]) -> None:
    kind = str(row["kind"])
    status = str(row["status"])
    if status == "needs_review_sweep":
        # Terminal for the machine — only an operator moves it.
        return
    if kind == "order_refund":
        # No ETH leg, no mirror: locked → refund sweep → refunded.
        if status in ("locked", "refund_pending", "queued_fee_refund"):
            await _start_refund(cfg, row, "order refund")
        elif status == "refunding":
            await _resolve_sweep(cfg, row)
        return
    handler = _TRADE_STATUS_HANDLERS.get(status)
    if handler is not None:
        await handler(cfg, row)


_TRADE_STATUS_HANDLERS: dict[str, Callable[[ExchangeCfg, dict[str, Any]], Awaitable[None]]] = {
    "locked": _handle_locked,
    "queued_reserve": _handle_locked,
    "releasing": _handle_inflight,
    "needs_review": _handle_inflight,
    "released": _handle_released,
    "settling": _resolve_sweep,
    "refunding": _resolve_sweep,
    "refund_pending": lambda cfg, row: _start_refund(cfg, row, str(row.get("error") or "refund")),
    "queued_fee_settle": _resolve_sweep,
    "queued_fee_refund": _resolve_sweep,
}


# ---------------------------------------------------------------------------
# Poll loop
# ---------------------------------------------------------------------------
