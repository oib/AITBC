"""Stake phantom-close pass (#5075).

``stake_tokens`` writes the Stake row active before the STAKE_LOCK seals.
A lock rejected at apply or evicted from the mempool leaves the row
reading as real stake forever — consensus weight, governance voting
power, balance-tracker "staked" — backed by nothing. Live recon on
2026-12-22: node0 carried 2.9 AIT of active stake whose locks never
existed; hub carried two micro-stakes and one agent stake the same way.

The pass is the escrow phantom-void precedent (#2390) applied to stakes,
with the same safety ordering:

1. **Positive proof beats bookkeeping** — a row whose lock provably
   sealed is alive no matter what the row says, and a ``void`` row whose
   lock late-seals revives to active (otherwise the escrowed money would
   strand behind dead bookkeeping).
2. **Mempool truth is required for a death verdict** — a row whose
   recorded lock hash is still pending in the proposer mempool is alive;
   when the probe is unreadable nothing closes at all.
3. **The age horizon does the judging** — rows younger than
   ``stake_phantom_min_age_seconds`` are never scanned; a lock still in
   flight cannot be misread as dead.

Legacy rows (pre-#5069, NULL ``lock_tx_hashes``) carry no hash to probe —
after the horizon their absent confirmed backing is proof enough: their
locks were queued long before the scan, so nothing can legitimately be
in flight. The revival half covers even the pathological late seal.

``void`` is bookkeeping for "no funds ever moved" — it is deliberately
not ``withdrawn`` (which would imply money returned). Void rows count
nowhere and cannot be unstaked, exactly because there is nothing to
release.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import Session, col, select

from ..config import settings
from ..database import session_scope
from ..logger import get_logger
from ..models import Stake
from ..protocol_escrow import stake_row_lock_confirmed
from starlette.concurrency import run_in_threadpool

from .escrow_settlement_sweeper_scan import _proposer_pending_hashes

_logger = get_logger(__name__)


def stake_phantom_pass_enabled() -> bool:
    return os.getenv("STAKE_PHANTOM_PASS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def stake_phantom_pass_dry_run() -> bool:
    return os.getenv("STAKE_PHANTOM_PASS_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


# Rotation watermarks for the two candidate rings (#5138): each pass examines
# the next ``stake_phantom_max_rows``-sized window of ids after the watermark
# and wraps at the end, so every row is reached within one full cycle no
# matter how many never-changing rows sit in front — pre-fix the scan always
# took the lowest ids and rows beyond the cap were never looked at (a phantom
# stayed active, a late-sealed stake stayed void, forever). In-memory like
# the escrow fee-sweep watermark the pattern mirrors: a restart simply
# rescans from the start, which is one extra cycle, never a starved row.
_active_pass_watermark: int = 0
_void_pass_watermark: int = 0


def _ring_window(session: Session, base_where: list, watermark: int, max_rows: int) -> tuple[list[Stake], int]:
    """One ring window: rows matching ``base_where`` with id after the
    watermark, ordered, capped — plus wrap fill bounded above by the
    watermark when the tail comes back short, so nothing inside a pass is
    examined twice and the ring covers the whole id space across passes.
    Returns the rows in scan order and the next watermark (0 resets the
    ring to the start when nothing matched at all)."""
    rows = list(
        session.exec(select(Stake).where(*base_where, col(Stake.id) > watermark).order_by(col(Stake.id)).limit(max_rows)).all()
    )
    if len(rows) < max_rows and watermark:
        rows += list(
            session.exec(
                select(Stake)
                .where(*base_where, col(Stake.id) <= watermark)
                .order_by(col(Stake.id))
                .limit(max_rows - len(rows))
            ).all()
        )
    last_id = rows[-1].id if rows else None
    next_watermark = last_id if last_id is not None else 0
    return rows, next_watermark


def _load_candidates(session: Session, now: datetime) -> tuple[list[Stake], list[Stake]]:
    """(aged active rows, void rows) bounded by the scan cap."""
    global _active_pass_watermark, _void_pass_watermark
    max_rows = settings.stake_phantom_max_rows
    horizon = now - timedelta(seconds=settings.stake_phantom_min_age_seconds)
    active, _active_pass_watermark = _ring_window(
        session, [Stake.status == "active", Stake.created_at <= horizon], _active_pass_watermark, max_rows
    )
    void, _void_pass_watermark = _ring_window(session, [Stake.status == "void"], _void_pass_watermark, max_rows)
    return active, void


def _scan(session: Session, now: datetime) -> dict[str, Any]:
    """Synchronous scan half — classifies every candidate. Returns the
    classification plus the rows so the async half can probe the mempool."""
    active_rows, void_rows = _load_candidates(session, now)
    backed_active: list[Stake] = []
    unbacked_active: list[Stake] = []
    for row in active_rows:
        (backed_active if stake_row_lock_confirmed(session, row.chain_id, row) else unbacked_active).append(row)
    revivable: list[Stake] = [row for row in void_rows if stake_row_lock_confirmed(session, row.chain_id, row)]
    return {
        "scanned": len(active_rows),
        "void_scanned": len(void_rows),
        "backed": backed_active,
        "unbacked": unbacked_active,
        "revivable": revivable,
    }


def _apply(session: Session, *, revive: list[Stake], void: list[Stake]) -> tuple[int, int]:
    """Write half — status flips only; no money moves on either transition.
    Dry-run never reaches here (the pass returns before the write half)."""
    revived = 0
    voided = 0
    for row in revive:
        row.status = "active"
        row.updated_at = datetime.now(UTC)
        session.add(row)
        revived += 1
    for row in void:
        row.status = "void"
        row.updated_at = datetime.now(UTC)
        session.add(row)
        voided += 1
    if revived or voided:
        session.commit()
    return revived, voided


async def _filter_proven_dead(unbacked: list[Stake], stats: dict[str, int]) -> list[Stake]:
    """The mempool half of the death verdict. A row whose recorded lock hash
    is still pending in the proposer mempool is alive; when the probe is
    unreadable nothing is proven dead at all (fail-closed, the #2390
    precedent)."""
    pending = await _proposer_pending_hashes()
    if pending is None:
        # Mempool truth unreadable — nothing can be proven dead.
        # Revival in the caller is positive proof and still runs.
        stats["probe_error"] = len(unbacked)
        return []
    still_alive = [row for row in unbacked if set(row.lock_tx_hashes or []) & pending]
    stats["backed"] += len(still_alive)
    return [row for row in unbacked if not set(row.lock_tx_hashes or []) & pending]


async def _write_outcome(revivable: list[Stake], unbacked: list[Stake]) -> tuple[int, int]:
    """Write half — re-read in a fresh session (the scan session is closed),
    flip statuses, log the verdicts."""
    revive_ids = [int(r.id or 0) for r in revivable]
    void_ids = [int(r.id or 0) for r in unbacked]

    def _write() -> tuple[int, int]:
        with session_scope() as session:
            revive_rows = [row for row in (session.get(Stake, i) for i in revive_ids) if row is not None]
            void_rows = [row for row in (session.get(Stake, i) for i in void_ids) if row is not None]
            # Re-verify backing in the write session: a lock sealing between
            # scan and write must not be voided behind its own funds — the
            # revival pass would repair it one sweep later, but the row would
            # wrongly stop counting in the meantime.
            void_rows = [row for row in void_rows if not stake_row_lock_confirmed(session, row.chain_id, row)]
            return _apply(session, revive=revive_rows, void=void_rows)

    revived, voided = await run_in_threadpool(_write)
    for row in unbacked:
        _logger.warning(
            "STAKE phantom pass voided stake id=%s address=%s amount=%s — lock never landed",
            row.id,
            row.address,
            row.amount,
        )
    for row in revivable:
        _logger.info("STAKE phantom pass revived stake id=%s — lock late-sealed", row.id)
    return revived, voided


async def stake_phantom_pass_once(now: datetime | None = None) -> dict[str, int]:
    """One stake phantom-close pass. Never raises; counted in its own stats."""
    stats = {
        "scanned": 0,
        "backed": 0,
        "voided": 0,
        "would_void": 0,
        "probe_error": 0,
        "void_scanned": 0,
        "revived": 0,
        "would_revive": 0,
        "error": 0,
    }
    try:
        if not stake_phantom_pass_enabled():
            return stats
        now = now or datetime.now(UTC)
        dry_run = stake_phantom_pass_dry_run()

        def _scan_in_session() -> dict[str, Any]:
            with session_scope() as session:
                return _scan(session, now)

        classification = await run_in_threadpool(_scan_in_session)
        stats["scanned"] = classification["scanned"]
        stats["void_scanned"] = classification["void_scanned"]
        stats["backed"] = len(classification["backed"])
        revivable = classification["revivable"]
        unbacked = classification["unbacked"]

        if unbacked:
            unbacked = await _filter_proven_dead(unbacked, stats)

        if dry_run:
            for row in unbacked:
                _logger.warning(
                    "STAKE phantom pass [dry-run] would void stake id=%s address=%s amount=%s", row.id, row.address, row.amount
                )
            for row in revivable:
                _logger.warning("STAKE phantom pass [dry-run] would revive stake id=%s", row.id)
            stats["would_void"] = len(unbacked)
            stats["would_revive"] = len(revivable)
            return stats

        if unbacked or revivable:
            revived, voided = await _write_outcome(revivable, unbacked)
            stats["revived"] = revived
            stats["voided"] = voided
    # a pass failure must never end the loop
    except Exception as e:  # noqa: BLE001
        _logger.warning("STAKE phantom pass failed: %s", e)
        stats["error"] = 1
    return stats


async def _stake_phantom_pass_forever() -> None:
    while True:
        await asyncio.sleep(settings.stake_phantom_sweep_interval)
        try:
            stats = await stake_phantom_pass_once()
            if stats.get("voided") or stats.get("revived"):
                _logger.info(
                    "stake phantom pass: voided=%d revived=%d scanned=%d", stats["voided"], stats["revived"], stats["scanned"]
                )
        except asyncio.CancelledError:
            raise
        # a pass failure must never end the loop
        except Exception as e:  # noqa: BLE001
            _logger.warning("stake phantom sweep failed: %s", e)


def start_stake_phantom_sweeper() -> Any:
    """Start the stake phantom-close pass alongside the other per-host
    sweepers — the leader-lock gating in ``app._start_sweepers`` already
    guarantees exactly one per host."""
    if settings.stake_phantom_sweep_interval <= 0:
        _logger.info("Stake phantom sweeper disabled (stake_phantom_sweep_interval <= 0)")
        return None
    from aitbc.async_tasks import create_task_with_logging

    _logger.info("Stake phantom sweeper started: interval=%ds", settings.stake_phantom_sweep_interval)
    return create_task_with_logging(_stake_phantom_pass_forever(), name="stake-phantom-sweeper")
