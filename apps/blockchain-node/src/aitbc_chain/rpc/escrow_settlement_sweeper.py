"""Demote-only settlement-mark sweeper (the "lite" mark-on-seal option).

Since #3502 the release route marks the row only after the submitted leg
verifies *sealed* — ``released_at`` / ``refunded_at`` and
``status='released'|'refunded'`` go on only for a confirmed transaction.
This sweeper remains the backstop for the residual cases: a mark whose
hash is later found unsealed (historical rows, refund path, probe gaps)
is demoted rather than trusted forever, and an unmarked leg whose hash
seals is re-marked. If the transaction is dropped
before sealing — the S-8 disease — the row keeps claiming settled forever.

This sweeper shrinks the lie window without changing the mark semantics:

* A marked leg whose stored hash is in the sealed ``transaction`` table is
  *verified* — the row is left exactly as it is. The sweeper never rewrites
  a healthy mark: timestamps keep the acceptance time the route recorded,
  and a stored hash that is itself sealed is never overwritten.
* A marked leg whose hash stays unsealed past ``_MAX_AGE_SECONDS`` (the same
  900 s threshold the ``aitbc_escrow_settlement_unlanded`` detector uses)
  AND is absent from the proposer's mempool is demoted: the timestamp is
  cleared and the row's status re-derived; when no leg remains settled the
  row becomes ``status='settlement_failed'``. "Absent from the proposer's
  mempool" is required because a local miss says nothing about the
  proposer — a leg that is merely still pending at 900 s must not be
  treated as dead (the mempool TTL is 3600 s). Any probe failure — non-200,
  an unreachable proposer, or a *truncated* answer (``count >= limit``,
  where a real pending tx could sit beyond the page) — fails the demote
  closed: no leg is demoted on an unverified absence.
* The dead hash is *kept* on the demoted row. The C4 detector counts a
  stored hash as a claimed leg (Task 50), so the alert keeps firing until
  the leg is repaired or written off — demotion changes the row's claim,
  not its audit trail. A demoted/unmarked leg whose hash later seals is
  *re-marked*: timestamp set to the seal record's ``created_at``, and the
  stored hash filled only when empty or itself unsealed.
* Rows that claim settled only through ``status`` (timestamps NULL) are
  swept the same way: a sealed leg re-marks them, an unsealed one becomes
  ``settlement_failed``.

Re-drive stays route-driven — the sweeper never submits. A demoted row is
re-driveable through the normal release/refund routes, which refuse v2-era
locks (sealed below ``settings.state_transition_v3_height``) with 409 so the
sweeper plus the coordinator retry paths can never replay the v2 dead-set
without an operator go.

Runs inside ``aitbc-blockchain-rpc`` next to the mempool sweeper: the service
runs ``--workers N``, and the app lifespan only starts this on the worker
holding the per-host sweeper leader lock (``rpc/sweeper_leader.py``), so
exactly one instance sweeps each host's own escrow table — matching the
per-host truth of the marks.

Probe target: ``HUB_BLOCKCHAIN_RPC_URL`` — set on every host to the actual
hub — falling back to the route module's ``_HUB_RPC_URL``. The latter alone
is wrong on hosts whose ``HUB_RPC_URL``/``BLOCKCHAIN_RPC_URL`` point at
themselves: their local mempool is not the proposer's, and a local miss says
nothing about whether the proposer still holds the transaction.

Detector-consistency note: "sealed" here means a ``transaction`` row for
the hash with ``status='confirmed'`` AND a ``block_height`` — identical to
the detector's ``SELECT 1 ... WHERE tx_hash = ? AND status = 'confirmed'
AND block_height IS NOT NULL`` probe and to
``aitbc.utils.tx_status.tx_sealed_for_money`` (#3049, #3156). A
transaction that sealed with a failed status, or was rejected, therefore
does NOT count as landed: the leg is treated as unsealed and the sweeper
and detector agree on demoting/flagging it.
"""

from __future__ import annotations

import asyncio
import os as os
from datetime import UTC, datetime
from decimal import Decimal
from typing import NamedTuple as NamedTuple

from sqlmodel import select as select
from starlette.concurrency import run_in_threadpool

from aitbc.network import SharedHttpClient as SharedHttpClient
from aitbc.utils import units_to_ait

from ..config import settings
from ..contracts.escrow import (
    DEFAULT_FEE_BPS as DEFAULT_FEE_BPS,
    get_escrow_manager,
    recompute_release_proofs as recompute_release_proofs,
    row_state_for as row_state_for,
)
from ..contracts.escrow_txn import escrow_row_lock as escrow_row_lock
from ..mempool import compute_tx_hash as compute_tx_hash
from ..database import session_scope
from ..logger import get_logger
from ..models import Escrow as Escrow, Transaction as Transaction
from . import escrow_routes
from .escrow_routes import _chain_id as _chain_id, _HUB_RPC_URL as _HUB_RPC_URL
from .escrow_settlement_sweeper_scan import (
    _ChangeCandidate,
    _ESCROW_TX_TYPES as _ESCROW_TX_TYPES,
    _FeeSweepCandidate,
    _OrphanRefundCandidate,
    _PhantomVoidCandidate,
    _MAX_AGE_SECONDS,
    _MEMPOOL_PROBE_LIMIT as _MEMPOOL_PROBE_LIMIT,
    _SETTLED_STATUSES as _SETTLED_STATUSES,
    _accumulate_escrow_leg as _accumulate_escrow_leg,
    _change_candidate_for_job as _change_candidate_for_job,
    _change_pass_dry_run,
    _change_pass_enabled,
    _claiming as _claiming,
    _count_change_pass,
    _count_fee_pass,
    _count_orphan_refund_pass,
    _count_phantom_void_pass,
    _escrow_legs_by_job as _escrow_legs_by_job,
    _fee_sweep_pass_dry_run,
    _fee_sweep_pass_enabled,
    _floor_eligible_job_ids,
    _mark_age_seconds as _mark_age_seconds,
    _new_leg_acc as _new_leg_acc,
    _orphan_lock_ids,
    _orphan_refund_pass_dry_run,
    _orphan_refund_pass_enabled,
    _phantom_void_pass_dry_run,
    _phantom_void_pass_enabled,
    _pending_blocks_authority,
    _proposer_pending_hashes,
    _proposer_pending_txs,
    _proposer_rpc_url,
    _released_unmarked_job_ids,
    _sealed_by_hashes as _sealed_by_hashes,
    _sealed_by_jobs as _sealed_by_jobs,
    _sweep_leg as _sweep_leg,
    _sweep_reconcile_row as _sweep_reconcile_row,
    _sweep_scan as _sweep_scan,
    change_owed_candidates,
    confirmed_lock_hash_for_candidate,
    fee_sweep_candidates,
    orphan_refund_candidates,
    phantom_void_candidates,
    sweep_once,
    void_escrow_candidates,
)

_logger = get_logger(__name__)


# --------------------------------------------------------------------------
# Periodic fee-residue pass (Task A4)
#
# The route-emitted sweep is unreachable as built (S-12): every settlement leg
# is signed at the sealed authority nonce, so the sweep loses the mempool's
# (sender, nonce) slot to the higher-fee release, and the retry path skips
# every row with refunded_amount NULL. This pass derives the residue from
# *sealed chain legs* — never from row columns — and submits at most one
# ESCROW_FEE_SWEEP per tick, through the same _submit_fee_sweep_tx the route
# uses (dedupe, env recipient, settlement key, never raises).
#
# Safety order for each candidate job:
#   1. residue = sealed lock - Σ sealed releases - Σ sealed refunds - Σ sealed
#      sweeps; skip when <= 0 (already drained or never settled).
#   2. fee-only proof: residue must fit inside the platform fee the sealed
#      releases withheld. A release leg's on-chain value is billed*(1-r), so
#      billed reconstructs as value*10000/(10000-bps) and the withheld fee is
#      billed - value. If a refund leg is owed but evicted or unsent, custody
#      carries fee + owed change and the residue exceeds the bound — deferred,
#      never guessed. Protected rows are deferred unconditionally: the
#      energy-floor bump lets value != billed*(1-r), which makes the
#      reconstruction unreliable.
#   3. custody equality: sweep only when the derived custody balance equals
#      the residue exactly; None or a mismatch defers.
#   4. pending guard, fail closed: nothing is submitted while the proposer's
#      mempool is unprobeable or holds any tx from the settlement authority
#      or any ESCROW_* tx.
#   5. grace: the job's newest sealed leg must be older than
#      escrow_fee_sweep_pass_grace_seconds so a metered multi-leg settle is
#      never interrupted mid-flight.
#   6. height floor: a job with any settlement leg below
#      escrow_fee_sweep_pass_min_height is ignored — the pre-v11 custody
#      census is an operator decision, not this pass's business.
#
# _fee_sweep_pass_dry_run (env ESCROW_FEE_SWEEP_PASS_DRY_RUN=1) logs and
# counts every eligible job without submitting, so a first deploy can be
# read before it writes.
# --------------------------------------------------------------------------

# Rotation cursor for the candidate ring: each pass examines the next
# max_jobs-sized window of floor-eligible jobs and wraps at the end, so no
# job waits more than one full cycle regardless of fleet size.
_fee_pass_watermark: str = ""

# Per-job submission backoff (D9): a deterministically rejected sweep —
# consensus refusal, recipient drift — would otherwise resubmit every tick
# forever and swamp the error metric. In-memory like the watermark: a
# restart simply retries once.
_FEE_PASS_BACKOFF_BASE_S = 60.0
_FEE_PASS_BACKOFF_MAX_S = 3600.0
_pass_submit_failures: dict[str, tuple[int, float]] = {}
# Cap on the eligible-id scan used to prune stale backoff entries (F2).
# An entry whose job is absent from the scanned set is deleted — past the
# cap a still-eligible job loses its backoff (one early retry, harmless),
# never its eligibility.
_FAILURE_PRUNE_SCAN_LIMIT = 10_000


_FEE_PASS_RESULT_LABELS = (
    "submitted",
    "dry_run",
    "deferred_custody",
    "deferred_unproven",
    "deferred_unproven_baseline",
    "deferred_change_pending",
    "deferred_pending",
    "deferred_grace",
    "deferred_backoff",
    "skipped_floor",
    "no_row",
    "no_lock",
    "no_residue",
    "error",
)


async def _fee_sweep_pass_once(now: datetime | None = None) -> dict[str, int]:
    """One fee-residue pass. Never raises; counted in its own metric."""
    stats = dict.fromkeys(_FEE_PASS_RESULT_LABELS, 0)
    try:
        if not _fee_sweep_pass_enabled():
            return stats
        settlement_key = escrow_routes._get_settlement_key()
        settlement_address = escrow_routes._get_settlement_address()
        if not settlement_key or not settlement_address:
            # Still tick (A7c): the pass IS enabled — a keyless-enabled pass
            # that emits nothing would be invisible to the Stale alerts.
            _count_fee_pass(stats)
            return stats
        now = now or datetime.now(UTC)
        candidates, sel = await run_in_threadpool(_load_fee_candidates, now)
        for key in (
            "skipped_floor",
            "no_row",
            "no_lock",
            "no_residue",
            "deferred_grace",
            "deferred_unproven",
            "deferred_unproven_baseline",
            "deferred_change_pending",
        ):
            stats[key] += sel[key]
        if not candidates:
            _count_fee_pass(stats)
            return stats
        pending = await _proposer_pending_txs()
        if pending is None:
            stats["deferred_pending"] += 1
            _count_fee_pass(stats)
            return stats
        authority = settlement_address.lower()
        if _pending_blocks_authority(pending, authority):
            stats["deferred_pending"] += 1
            _count_fee_pass(stats)
            return stats
        await _submit_fee_sweep_candidates(candidates, stats, _fee_sweep_pass_dry_run(), now.timestamp())
    # pass containment: one bad pass must not kill the sweeper
    except Exception as e:  # noqa: BLE001
        _logger.warning("ESCROW_FEE_SWEEP pass failed: %s", e)
        stats["error"] += 1
    _count_fee_pass(stats)
    return stats


def _unproven_baseline_ids() -> frozenset[str]:
    """#2604: job_ids recorded as known-unproven dispositions
    (``ESCROW_UNPROVEN_BASELINE_JOB_IDS``, comma-separated). Their deferred
    rows count under ``deferred_unproven_baseline`` so the UnprovenRows
    alerts see only new rows. See docs/ops/escrow-settlement-ops.md."""
    return frozenset(j.strip() for j in settings.escrow_unproven_baseline_job_ids.split(",") if j.strip())


def _load_fee_candidates(now: datetime) -> tuple[list[_FeeSweepCandidate], dict[str, int]]:
    global _fee_pass_watermark
    with session_scope() as session:
        candidates, sel, _fee_pass_watermark = fee_sweep_candidates(
            session,
            now,
            max_jobs=settings.escrow_fee_sweep_pass_max_jobs,
            grace_seconds=settings.escrow_fee_sweep_pass_grace_seconds,
            min_height=settings.escrow_fee_sweep_pass_min_height,
            after_job_id=_fee_pass_watermark,
            unproven_baseline=_unproven_baseline_ids(),
        )
        if _pass_submit_failures:
            # F2: drop backoff entries for jobs absent from the eligible
            # set — without this the map grows by one stale entry per
            # departed job forever. Eligible jobs inside the scan window
            # keep their backoff.
            eligible_ids = set(
                _floor_eligible_job_ids(
                    session,
                    settings.escrow_fee_sweep_pass_min_height,
                    "",
                    _FAILURE_PRUNE_SCAN_LIMIT,
                )
            )
            for stale in [j for j in _pass_submit_failures if j not in eligible_ids]:
                del _pass_submit_failures[stale]
    return candidates, sel


async def _submit_fee_sweep_candidates(
    candidates: list[_FeeSweepCandidate], stats: dict[str, int], dry_run: bool, now_ts: float
) -> None:
    for cand in candidates:
        failures, retry_at = _pass_submit_failures.get(cand.job_id, (0, 0.0))
        if now_ts < retry_at:
            stats["deferred_backoff"] += 1
            continue
        custody = await escrow_routes._escrow_custody_balance(cand.job_id)
        if custody is None or custody != cand.expected_units:
            stats["deferred_custody"] += 1
            continue
        if dry_run:
            _logger.info(
                "ESCROW_FEE_SWEEP pass [dry-run] would sweep job_id=%s residue=%s (fee bound %s)",
                cand.job_id,
                cand.expected_units,
                cand.fee_bound_units,
            )
            stats["dry_run"] += 1
            continue
        tx_hash = await escrow_routes._submit_fee_sweep_tx(cand.job_id, cand.job_id, cand.expected_units)
        if tx_hash:
            _logger.info(
                "ESCROW_FEE_SWEEP pass submitted job_id=%s residue=%s tx=%s",
                cand.job_id,
                cand.expected_units,
                tx_hash,
            )
            _pass_submit_failures.pop(cand.job_id, None)
            stats["submitted"] += 1
        else:
            # D9: exponential backoff per job — a permanently rejected
            # sweep backs off instead of resubmitting every tick.
            _pass_submit_failures[cand.job_id] = (
                failures + 1,
                now_ts + min(_FEE_PASS_BACKOFF_BASE_S * (2**failures), _FEE_PASS_BACKOFF_MAX_S),
            )
            stats["error"] += 1
        break  # at most one submission per pass


# --------------------------------------------------------------------------
# Owed-change pass (A6/F1b): the release route never signs the buyer-change
# leg in-request — it would collide on the release's own (sender, nonce)
# mempool slot, and an in-request seal-wait would out-live the caller's
# timeout (nginx 30 s / CLI 10 s vs 60 s+ block intervals) and invite a
# re-entered second submission. This pass pays the owed change instead:
#
#   - discovery is row-driven: released escrows whose refund is unmarked;
#   - owed change is derived ONLY from sealed chain legs plus the billed
#     gross the route recorded per release (A7):
#       owed = lock_units − Σbilled − Σrefund
#     (recompute_release_proofs replays the route's own fee rule per leg —
#     the sealed value must equal the recomputed release or nothing is
#     proven; legacy rows without recorded billed stay deferred_unproven);
#   - the refund is submitted only when the proposer mempool holds NO
#     authority or escrow transaction — the change leg can never share a
#     mempool window with the release or a fee sweep;
#   - the row is marked (refunded_amount/refund_tx_hash) only from a sealed
#     refund leg — heal runs first every tick, so a restart between submit
#     and seal re-drives from chain truth, not row state;
#   - it runs BEFORE the fee pass in the tick: a submitted refund lands in
#     the proposer mempool, which makes the fee pass's own pending guard
#     defer — refund and sweep are never in the mempool together.
#
# Flags: ESCROW_CHANGE_PASS_ENABLED arms it; ESCROW_CHANGE_PASS_DRY_RUN logs
# and counts without submitting. Both unset → the pass is inert.
# --------------------------------------------------------------------------

_change_pass_watermark: str = ""
_change_pass_failures: dict[str, tuple[int, float]] = {}

_CHANGE_PASS_RESULT_LABELS = (
    "submitted",
    "dry_run",
    "marked",
    "no_owed",
    "no_legs",
    "skipped_floor",
    "deferred_unproven",
    "deferred_unproven_baseline",
    "deferred_custody",
    "deferred_pending",
    "deferred_backoff",
    "error",
)


async def _change_pass_once(now: datetime | None = None) -> dict[str, int]:
    """One owed-change pass. Never raises; counted in its own metric."""
    stats = dict.fromkeys(_CHANGE_PASS_RESULT_LABELS, 0)
    try:
        if not _change_pass_enabled():
            return stats
        settlement_key = escrow_routes._get_settlement_key()
        settlement_address = escrow_routes._get_settlement_address()
        if not settlement_key or not settlement_address:
            # Still tick (A7c): the pass IS enabled — a keyless-enabled pass
            # that emits nothing would be invisible to the Stale alerts.
            _count_change_pass(stats)
            return stats
        now = now or datetime.now(UTC)
        candidates, sel = await run_in_threadpool(_load_change_candidates, now)
        for key, n in sel.items():
            stats[key] += n
        if not candidates:
            _count_change_pass(stats)
            return stats
        pending = await _proposer_pending_txs()
        if pending is None:
            stats["deferred_pending"] += 1
            _count_change_pass(stats)
            return stats
        authority = settlement_address.lower()
        if _pending_blocks_authority(pending, authority):
            stats["deferred_pending"] += 1
            _count_change_pass(stats)
            return stats
        await _submit_change_candidates(candidates, stats, authority, _change_pass_dry_run(), now.timestamp())
    # pass containment: one bad pass must not kill the sweeper
    except Exception as e:  # noqa: BLE001
        _logger.warning("ESCROW change pass failed: %s", e)
        stats["error"] += 1
    _count_change_pass(stats)
    return stats


def _load_change_candidates(now: datetime) -> tuple[list[_ChangeCandidate], dict[str, int]]:
    global _change_pass_watermark
    with session_scope() as session:
        candidates, sel, _change_pass_watermark = change_owed_candidates(
            session,
            now,
            max_jobs=settings.escrow_fee_sweep_pass_max_jobs,
            min_height=settings.escrow_fee_sweep_pass_min_height,
            after_job_id=_change_pass_watermark,
            unproven_baseline=_unproven_baseline_ids(),
        )
        if _change_pass_failures:
            # Same prune rule as the fee pass: drop backoff entries for
            # jobs absent from the eligible (released, unmarked) set.
            eligible_ids = set(_released_unmarked_job_ids(session, "", _FAILURE_PRUNE_SCAN_LIMIT))
            for stale in [j for j in _change_pass_failures if j not in eligible_ids]:
                del _change_pass_failures[stale]
    return candidates, sel


async def _locked_refund_leg(
    job_id: str,
    buyer_address: str,
    provider_address: str,
    amount_ait: Decimal,
    contract_id: str,
    authority: str,
) -> tuple[str | None, str]:
    """Probe→sign→submit one settlement refund leg under the job's escrow lock (#4405).

    Returns ``(tx_hash, outcome)``: ``submitted``/``failed`` carry the submit
    result; ``deferred`` means the proposer-mempool guard refused this tick;
    ``busy`` means a route holds the job's ``escrow_mutation`` lock and the
    caller should try the next candidate. The lock is what makes the A6c
    re-probe meaningful: ``_settlement_signing_nonce`` reads sealed *and*
    mempool state (#781), so a route settlement of the same job can no
    longer slip a same-window leg between this probe and the POST — the
    old "sealed-only nonce" rationale for skipping the lock is stale.
    """
    try:
        async with escrow_routes.escrow_mutation(job_id, session_scope):
            pending = await _proposer_pending_txs()
            if pending is None or _pending_blocks_authority(pending, authority):
                return None, "deferred"
            tx_hash = await escrow_routes._submit_refund_tx(buyer_address, provider_address, amount_ait, job_id, contract_id)
            return tx_hash, "submitted" if tx_hash else "failed"
    except escrow_routes.EscrowBusy:
        return None, "busy"


async def _submit_change_candidates(
    candidates: list[_ChangeCandidate], stats: dict[str, int], authority: str, dry_run: bool, now_ts: float
) -> None:
    for cand in candidates:
        failures, retry_at = _change_pass_failures.get(cand.job_id, (0, 0.0))
        if now_ts < retry_at:
            stats["deferred_backoff"] += 1
            continue
        custody = await escrow_routes._escrow_custody_balance(cand.job_id)
        if custody is None or custody != cand.custody_units:
            stats["deferred_custody"] += 1
            continue
        if dry_run:
            _logger.info(
                "ESCROW change pass [dry-run] would refund job_id=%s owed=%s to %s",
                cand.job_id,
                cand.owed_units,
                cand.buyer_address,
            )
            stats["dry_run"] += 1
            continue
        # A6c + #4405: re-probe and submit under the job's escrow_mutation
        # lock — the earlier pending check is a stale snapshot by signing
        # time, and the lock serialises this probe→sign→POST window against
        # a route release/refund of the same job. _settlement_signing_nonce
        # reads sealed+mempool state, so a concurrent leg is seen and the
        # second signer takes a fresh nonce rather than colliding.
        contract_id = await escrow_routes._find_contract_id(get_escrow_manager(), cand.job_id)
        tx_hash, outcome = await _locked_refund_leg(
            cand.job_id,
            cand.buyer_address,
            cand.provider_address,
            units_to_ait(cand.owed_units),
            contract_id or "",
            authority,
        )
        if outcome == "busy":
            # A route holds this job's lock — a settlement is in flight;
            # defer and try the next candidate.
            stats["deferred_pending"] += 1
            continue
        if outcome == "deferred":
            stats["deferred_pending"] += 1
            return
        if tx_hash:
            _logger.info(
                "ESCROW change pass submitted job_id=%s owed=%s tx=%s",
                cand.job_id,
                cand.owed_units,
                tx_hash,
            )
            _change_pass_failures.pop(cand.job_id, None)
            stats["submitted"] += 1
        else:
            _change_pass_failures[cand.job_id] = (
                failures + 1,
                now_ts + min(_FEE_PASS_BACKOFF_BASE_S * (2**failures), _FEE_PASS_BACKOFF_MAX_S),
            )
            stats["error"] += 1
        break  # at most one submission per pass


# --------------------------------------------------------------------------
# Orphan tx-only lock refund pass (#2380)
#
# ``sw_job_*`` ESCROW_LOCKs have no escrow row and no job row, so the mark
# sweep, the change pass, and the fee pass all skip them — the
# ``EscrowOpenTxOnlyLock`` alert is the only witness. Past the min age with
# no settlement leg, this pass refunds the FULL lock to the buyer recorded
# as the lock's sender. Guards, all required:
#
#   - prefix-bound to ``sw_job`` job_ids — manual ``market escrow create``
#     ids are never auto-refunded (the owner may still intend to settle);
#   - exactly one sealed lock, no sealed release/refund leg, no escrow row,
#     lock height at/above max(state_transition_v3_height,
#     escrow_fee_sweep_pass_min_height) — below the v3 floor a "refund"
#     debits the settlement authority's own float, not custody;
#   - lock older than escrow_orphan_refund_pass_min_age_seconds — a live
#     shop-window job must never have its escrow pulled mid-call;
#   - custody balance must equal the lock value at submit time — anything
#     else means legs exist that the scan cannot see;
#   - the same pending-authority serialization as the change pass, and
#     _submit_refund_tx's own sealed+mempool dedup (#2376) makes a retry or
#     a concurrent route refund return the in-flight hash instead of
#     double-paying;
#   - the refund recipient is the lock sender resolved through
#     _resolve_chain_account — the node-wallet custody refusal in
#     _submit_refund_tx applies unchanged.
#
# There is no row to mark: the pass writes nothing off-chain. A sealed
# refund leg removes the job from the candidate set on the next scan, so
# restart-between-submit-and-seal re-derives from chain truth.
#
# Flags: ESCROW_ORPHAN_REFUND_PASS_ENABLED arms it;
# ESCROW_ORPHAN_REFUND_PASS_DRY_RUN logs and counts without submitting.
# --------------------------------------------------------------------------

_orphan_refund_pass_watermark: str = ""
_orphan_refund_failures: dict[str, tuple[int, float]] = {}

_ORPHAN_REFUND_RESULT_LABELS = (
    "submitted",
    "dry_run",
    "no_owed",
    "deferred_custody",
    "deferred_pending",
    "deferred_backoff",
    "error",
    # scan-side keys merged into the same stats dict
    "no_lock",
    "multi_lock",
    "settled",
    "has_row",
    "skipped_floor",
    "deferred_age",
)


async def _orphan_refund_pass_once(now: datetime | None = None) -> dict[str, int]:
    """One orphan tx-only lock refund pass. Never raises; counted in its own metric."""
    stats = dict.fromkeys(_ORPHAN_REFUND_RESULT_LABELS, 0)
    try:
        if not _orphan_refund_pass_enabled():
            return stats
        settlement_key = escrow_routes._get_settlement_key()
        settlement_address = escrow_routes._get_settlement_address()
        if not settlement_key or not settlement_address:
            _count_orphan_refund_pass(stats)
            return stats
        now = now or datetime.now(UTC)
        candidates, sel = await run_in_threadpool(_load_orphan_candidates, now)
        for key, n in sel.items():
            stats[key] += n
        if not candidates:
            _count_orphan_refund_pass(stats)
            return stats
        pending = await _proposer_pending_txs()
        if pending is None or _pending_blocks_authority(pending, settlement_address.lower()):
            stats["deferred_pending"] += 1
            _count_orphan_refund_pass(stats)
            return stats
        await _submit_orphan_candidates(
            candidates, stats, settlement_address.lower(), _orphan_refund_pass_dry_run(), now.timestamp()
        )
    # pass containment: one bad pass must not kill the sweeper
    except Exception as e:  # noqa: BLE001
        _logger.warning("ESCROW orphan-refund pass failed: %s", e)
        stats["error"] += 1
    _count_orphan_refund_pass(stats)
    return stats


def _load_orphan_candidates(now: datetime) -> tuple[list[_OrphanRefundCandidate], dict[str, int]]:
    global _orphan_refund_pass_watermark
    # The floor is the higher of the v3-custody activation and the shared
    # fee-sweep floor: below v3 a refund debits the authority's float, and
    # the fee floor is the operator's own "do not touch old custody" bound.
    min_height = max(settings.state_transition_v3_height, settings.escrow_fee_sweep_pass_min_height)
    with session_scope() as session:
        candidates, sel, _orphan_refund_pass_watermark = orphan_refund_candidates(
            session,
            now,
            max_jobs=settings.escrow_orphan_refund_pass_max_jobs,
            min_age_seconds=settings.escrow_orphan_refund_pass_min_age_seconds,
            min_height=min_height,
            after_job_id=_orphan_refund_pass_watermark,
        )
        if _orphan_refund_failures:
            eligible_ids = set(_orphan_lock_ids(session, "", _FAILURE_PRUNE_SCAN_LIMIT))
            for stale in [j for j in _orphan_refund_failures if j not in eligible_ids]:
                del _orphan_refund_failures[stale]
    return candidates, sel


async def _submit_orphan_candidates(
    candidates: list[_OrphanRefundCandidate], stats: dict[str, int], authority: str, dry_run: bool, now_ts: float
) -> None:
    for cand in candidates:
        failures, retry_at = _orphan_refund_failures.get(cand.job_id, (0, 0.0))
        if now_ts < retry_at:
            stats["deferred_backoff"] += 1
            continue
        if cand.owed_units <= 0:
            stats["no_owed"] += 1
            continue
        custody = await escrow_routes._escrow_custody_balance(cand.job_id)
        if custody is None or custody != cand.custody_units:
            stats["deferred_custody"] += 1
            continue
        if dry_run:
            _logger.info(
                "ESCROW orphan-refund pass [dry-run] would refund job_id=%s owed=%s to %s",
                cand.job_id,
                cand.owed_units,
                cand.buyer_address,
            )
            stats["dry_run"] += 1
            continue
        # Same locked re-probe as the change pass (#4405): probe→sign→POST
        # runs under the job's escrow_mutation so a route settlement of the
        # same job cannot interleave a same-window leg.
        tx_hash, outcome = await _locked_refund_leg(
            cand.job_id,
            cand.buyer_address,
            cand.provider_address,
            units_to_ait(cand.owed_units),
            "",
            authority,
        )
        if outcome == "busy":
            stats["deferred_pending"] += 1
            continue
        if outcome == "deferred":
            stats["deferred_pending"] += 1
            return
        if tx_hash:
            _logger.info(
                "ESCROW orphan-refund pass submitted job_id=%s owed=%s tx=%s",
                cand.job_id,
                cand.owed_units,
                tx_hash,
            )
            _orphan_refund_failures.pop(cand.job_id, None)
            stats["submitted"] += 1
        else:
            _orphan_refund_failures[cand.job_id] = (
                failures + 1,
                now_ts + min(_FEE_PASS_BACKOFF_BASE_S * (2**failures), _FEE_PASS_BACKOFF_MAX_S),
            )
            stats["error"] += 1
        break  # at most one submission per pass


# --------------------------------------------------------------------------
# Phantom-lock void pass (#2390)
#
# Escrow rows written ``locked`` against a mempool-admitted ESCROW_LOCK that
# was later evicted read funded forever while every settlement gate 425s on
# a hash that never seals. A row whose ``lock_tx_hash`` resolves neither in
# the sealed ``transaction`` table nor in the proposer mempool — past the
# min age — is voided: ``status="void"`` is bookkeeping for "no funds ever
# moved" until positive confirmed-lock proof says otherwise. The in-memory
# contract is evicted so GET stops reporting funded. Dry-run and enabled
# flags mirror the orphan pass; a failed probe skips the candidate
# (unknown is never "dead").
# --------------------------------------------------------------------------


async def _revive_late_sealed_void_rows(dry_run: bool, stats: dict[str, int]) -> None:
    """Repair already-void rows for which positive confirmed-lock proof exists."""
    void_candidates = await run_in_threadpool(_load_void_escrow_candidates)
    stats["void_scanned"] = len(void_candidates)
    if not void_candidates:
        return
    void_matches = await run_in_threadpool(_confirmed_lock_hashes_by_job, void_candidates)
    if not void_matches:
        return
    if dry_run:
        stats["would_revive"] = len(void_matches)
        return
    revived_ids = await run_in_threadpool(_revive_void_rows, void_candidates, void_matches)
    stats["revived"] = len(revived_ids)
    _evict_contracts_for_jobs(revived_ids)


async def _repair_late_sealed_locked_rows(
    unresolved: list[_PhantomVoidCandidate], dry_run: bool, stats: dict[str, int]
) -> dict[str, str]:
    """Repair live rows to a same-binding lock sealed under another hash."""
    confirmed_by_job = await run_in_threadpool(_confirmed_lock_hashes_by_job, unresolved) if unresolved else {}
    repair_candidates = [c for c in unresolved if c.job_id in confirmed_by_job]
    if not repair_candidates:
        return confirmed_by_job
    if dry_run:
        stats["would_repair"] = len(repair_candidates)
        return confirmed_by_job
    repaired_ids = await run_in_threadpool(_repair_locked_row_hashes, repair_candidates, confirmed_by_job)
    stats["repaired"] = len(repaired_ids)
    _evict_contracts_for_jobs(repaired_ids)
    return confirmed_by_job


async def _phantom_void_pass_once(now: datetime | None = None) -> dict[str, int]:
    """One phantom-lock void/revival pass. Never raises; counted in its own metric."""
    stats = {
        "scanned": 0,
        "alive": 0,
        "voided": 0,
        "would_void": 0,
        "probe_error": 0,
        "error": 0,
        "void_scanned": 0,
        "revived": 0,
        "would_revive": 0,
        "repaired": 0,
        "would_repair": 0,
    }
    try:
        if not _phantom_void_pass_enabled():
            return stats
        now = now or datetime.now(UTC)
        dry_run = _phantom_void_pass_dry_run()

        # Positive proof beats the void bookkeeping: a row already marked
        # void becomes locked again when the chain carries a confirmed lock
        # with exactly its job/buyer/provider/amount binding.
        await _revive_late_sealed_void_rows(dry_run, stats)

        candidates = await run_in_threadpool(_load_phantom_void_candidates, now)
        stats["scanned"] = len(candidates)
        if not candidates:
            _count_phantom_void_pass(stats)
            return stats

        sealed = await run_in_threadpool(_sealed_lock_hashes, candidates)
        unresolved = [c for c in candidates if c.lock_tx_hash not in sealed]
        # Before calling the recorded envelope dead, look by job. A late
        # rebroadcast or an identical-binding retry may have sealed under a
        # different hash; that transaction is the escrow's funding and the
        # row's hash is repaired to point at it.
        confirmed_by_job = await _repair_late_sealed_locked_rows(unresolved, dry_run, stats)

        pending = await _proposer_pending_hashes()
        if pending is None:
            # Mempool truth unavailable — nothing can be proven dead. Rows with
            # positive sealed proof were already repaired/revived above.
            unproven = [c for c in unresolved if c.job_id not in confirmed_by_job]
            stats["probe_error"] = len(unproven)
            _count_phantom_void_pass(stats)
            return stats

        dead = [c for c in unresolved if c.job_id not in confirmed_by_job and c.lock_tx_hash not in pending]
        stats["alive"] = len(candidates) - len(dead)
        if not dead:
            _count_phantom_void_pass(stats)
            return stats

        if dry_run:
            for cand in dead:
                _logger.warning(
                    "ESCROW phantom-void pass [dry-run] would void job_id=%s lock=%s",
                    cand.job_id,
                    cand.lock_tx_hash,
                )
            stats["would_void"] = len(dead)
        else:
            voided_ids = await run_in_threadpool(_void_phantom_rows, dead)
            stats["voided"] = len(voided_ids)
            _evict_voided_contracts(voided_ids)
        _count_phantom_void_pass(stats)
    # a pass failure must never end the loop
    except Exception as e:  # noqa: BLE001
        _logger.warning("ESCROW phantom-void pass failed: %s", e)
        stats["error"] = 1
    return stats


def _load_phantom_void_candidates(now: datetime) -> list[_PhantomVoidCandidate]:
    with session_scope() as session:
        return phantom_void_candidates(
            session,
            now,
            min_age_seconds=settings.escrow_phantom_void_min_age_seconds,
            max_rows=settings.escrow_phantom_void_max_rows,
        )


def _load_void_escrow_candidates() -> list[_PhantomVoidCandidate]:
    with session_scope() as session:
        return void_escrow_candidates(session, max_rows=settings.escrow_phantom_void_max_rows)


def _confirmed_lock_hashes_by_job(candidates: list[_PhantomVoidCandidate]) -> dict[str, str]:
    """Positive sealed-lock proof by job for the bounded candidate set."""
    if not candidates:
        return {}
    found: dict[str, str] = {}
    recipient = escrow_routes.get_node_wallet_address()
    with session_scope() as session:
        for cand in candidates:
            tx_hash = confirmed_lock_hash_for_candidate(session, cand, recipient=recipient)
            if tx_hash:
                found[cand.job_id] = tx_hash
    return found


def _candidate_row_mismatch(row: Escrow, cand: _PhantomVoidCandidate) -> bool:
    """True when the row changed away from the scanned binding before the write."""
    return (
        row.chain_id != cand.chain_id
        or row.buyer != cand.buyer
        or row.provider != cand.provider
        or int(row.amount or 0) != cand.amount_units
        or bool(row.protected) != cand.protected
        or row.energy_quote_id != cand.energy_quote_id
        or row.energy_quote_digest != cand.energy_quote_digest
        or row.energy_settlement_route != cand.energy_settlement_route
        or row.energy_settlement_asset != cand.energy_settlement_asset
        or row.energy_settlement_unit_scale != cand.energy_settlement_unit_scale
    )


def _repair_locked_row_hashes(candidates: list[_PhantomVoidCandidate], matches: dict[str, str]) -> list[str]:
    """Point live rows at the confirmed same-binding lock found by job."""
    repaired: list[str] = []
    with session_scope() as session:
        for cand in candidates:
            confirmed_hash = matches.get(cand.job_id)
            if not confirmed_hash:
                continue
            with escrow_row_lock(session, cand.job_id) as locked:
                if not locked:
                    continue
                row = session.get(Escrow, cand.job_id)
                if row is not None:
                    session.refresh(row)
                if (
                    row is None
                    or row.status != "locked"
                    or row.lock_tx_hash != cand.lock_tx_hash
                    or row.released_at is not None
                    or row.refunded_at is not None
                    or _candidate_row_mismatch(row, cand)
                ):
                    continue
                row.lock_tx_hash = confirmed_hash
                session.add(row)
                session.commit()
                repaired.append(cand.job_id)
    if repaired:
        _logger.warning(
            "ESCROW phantom-void pass repaired %d escrow row(s) to their late-sealed lock",
            len(repaired),
        )
    return repaired


def _revive_void_rows(candidates: list[_PhantomVoidCandidate], matches: dict[str, str]) -> list[str]:
    """Set void rows back to locked only on positive confirmed-lock proof."""
    revived: list[str] = []
    with session_scope() as session:
        for cand in candidates:
            confirmed_hash = matches.get(cand.job_id)
            if not confirmed_hash:
                continue
            with escrow_row_lock(session, cand.job_id) as locked:
                if not locked:
                    continue
                row = session.get(Escrow, cand.job_id)
                if row is not None:
                    session.refresh(row)
                if (
                    row is None
                    or row.status != "void"
                    or row.released_at is not None
                    or row.refunded_at is not None
                    or _candidate_row_mismatch(row, cand)
                ):
                    continue
                row.status = "locked"
                row.lock_tx_hash = confirmed_hash
                session.add(row)
                session.commit()
                revived.append(cand.job_id)
    if revived:
        _logger.warning(
            "ESCROW phantom-void pass revived %d void escrow row(s) whose lock sealed late",
            len(revived),
        )
    return revived


def _sealed_lock_hashes(candidates: list[_PhantomVoidCandidate]) -> set[str]:
    """Recorded lock hashes that resolve to a sealed ``transaction`` row on
    the candidate's own chain."""
    wanted = {c.lock_tx_hash for c in candidates}
    if not wanted:
        return set()
    chain_by_hash = {c.lock_tx_hash: c.chain_id for c in candidates}
    with session_scope() as session:
        found = session.exec(
            select(Transaction)
            .where(Transaction.tx_hash.in_(wanted))  # type: ignore[attr-defined]
            .where(Transaction.status == "confirmed")
            .where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]
        )
        return {tx.tx_hash for tx in found if tx.tx_hash in wanted and str(tx.chain_id) == chain_by_hash.get(tx.tx_hash)}


def _void_phantom_rows(candidates: list[_PhantomVoidCandidate]) -> list[str]:
    """Mark each dead candidate's escrow row ``void`` under its row lock.
    Returns the job_ids actually written."""
    voided: list[str] = []
    with session_scope() as session:
        for cand in candidates:
            with escrow_row_lock(session, cand.job_id) as locked:
                if not locked:
                    continue
                row = session.get(Escrow, cand.job_id)
                if row is not None:
                    session.refresh(row)
                if (
                    row is None
                    or row.status != "locked"
                    or row.lock_tx_hash != cand.lock_tx_hash
                    or row.released_at is not None
                    or row.refunded_at is not None
                ):
                    continue
                row.status = "void"
                session.add(row)
                session.commit()
                voided.append(cand.job_id)
    if voided:
        _logger.error(
            "ESCROW phantom-void pass marked %d escrow row(s) void (lock tx never sealed)",
            len(voided),
        )
    return voided


def _evict_contracts_for_jobs(job_ids: list[str]) -> None:
    """Drop cached contracts whose row truth changed outside the cache."""
    mgr = get_escrow_manager()
    if mgr is None:
        return
    wanted = set(job_ids)
    for cid, contract in list(mgr.escrow_contracts.items()):
        if contract.job_id not in wanted:
            continue
        try:
            mgr.evict_contract(cid)
        # eviction is best-effort; the row write is already the record
        except Exception as e:  # noqa: BLE001
            _logger.debug("phantom-void contract evict failed for %s: %s", cid, e)


def _evict_voided_contracts(voided_job_ids: list[str]) -> None:
    """Drop the in-memory FUNDED contracts for voided rows so GET /escrow
    stops reporting funded on the node that holds them."""
    _evict_contracts_for_jobs(voided_job_ids)


async def _sweep_once() -> dict[str, int]:
    proposer_pending = await _proposer_pending_hashes()
    stats: dict[str, int] = {}

    def _run_mark_sweep() -> None:
        nonlocal stats
        with session_scope() as session:
            stats = sweep_once(session, datetime.now(UTC), proposer_pending)

    await run_in_threadpool(_run_mark_sweep)
    if stats["demoted"] or stats["remarked"]:
        _logger.info(
            "settlement-mark sweep: rows=%d verified=%d demoted=%d re-marked=%d",
            stats["rows"],
            stats["verified"],
            stats["demoted"],
            stats["remarked"],
        )
    # The orphan tx-only lock pass runs FIRST: it returns whole locked
    # amounts to buyers of dead sw_job_* jobs — the class no other pass can
    # see. Then the owed-change pass, then the fee-residue pass: a submitted
    # refund lands in the proposer mempool, which trips the next pass's own
    # pending guard — settlement legs can never share a mempool window (A6).
    # All passes are bounded, gated, and never in the way of the demote path
    # above — their own try/except keeps a pass failure from touching the
    # mark reconciliation's result.
    await _orphan_refund_pass_once()
    await _phantom_void_pass_once()
    await _change_pass_once()
    await _fee_sweep_pass_once()
    return stats


async def _sweep_settlement_marks_forever() -> None:
    while True:
        await asyncio.sleep(settings.escrow_settlement_sweep_interval)
        try:
            await _sweep_once()
        except asyncio.CancelledError:
            raise
        # a sweep failure must never end the loop
        except Exception as e:  # noqa: BLE001
            _logger.warning("Settlement-mark sweep failed: %s", e)


def start_settlement_sweeper() -> asyncio.Task[None] | None:
    """Start the demote-only sweeper, unless the interval disables it.

    Owned by the RPC app for the same reason as the mempool sweeper:
    ``aitbc-blockchain-rpc`` runs ``--workers N``, and the lifespan only
    calls this on the worker holding the sweeper leader lock
    (``rpc/sweeper_leader.py``), so exactly one sweeper exists per host
    and each sweeps only its own escrow table.
    """
    if settings.escrow_settlement_sweep_interval <= 0:
        _logger.info("Settlement-mark sweeper disabled (escrow_settlement_sweep_interval <= 0)")
        return None
    from aitbc.async_tasks import create_task_with_logging

    _logger.info(
        "Settlement-mark sweeper started: max_age=%ds interval=%ds proposer=%s",
        _MAX_AGE_SECONDS,
        settings.escrow_settlement_sweep_interval,
        _proposer_rpc_url(),
    )
    return create_task_with_logging(_sweep_settlement_marks_forever(), name="settlement-mark-sweeper")
