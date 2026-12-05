"""Reconcile atask escrows whose on-chain lock outlived the local row (#2998).

``POST /v1/tasks/submit`` persists the escrow row PENDING *before* the
on-chain ``/rpc/escrow/create`` submit — but ``PaymentEscrow.lock`` only
flips the row to LOCKED after the chain answers. When the chain accepted
the ESCROW_LOCK and the answer was then lost (502 after submit, timeout,
exhausted 425 retries while the lock still sealed later), the row stays
PENDING with ``tx_hash_lock=None`` forever: ``expire_stale`` only refunds
LOCKED rows, the chain-side ``sw_job_*`` sweep does not cover ``atask_*``
ids, and the coordinator-api stranded-escrow sweeper only scans
``job_payments`` — never ``task_escrows``. The result is a funded on-chain
escrow invisible to every sweep until a manual RPC refund.

This pass is the agent-coordinator sibling of the coordinator-api
``StrandedEscrowRefundSweeper`` (#2996): the chain point-read
(``GET /rpc/escrow/{task_id}``) is the truth, the local row only selects
candidates. For each PENDING/REJECTED entry older than the grace period:

* chain record shows a live lock **and the task was distributed** — a live
  load-balancer assignment *or* the entry's ``was_distributed_at``
  tombstone (#3027: the balancer evicts terminal assignments past
  ``_max_assignments``, so the escrow row's own durable metadata is the
  distributed-signal that survives eviction and restarts) → *adopt*: flip
  the row to LOCKED with the chain's lock hash/contract id so the normal
  release/refund/expire paths settle it. This is the persist-failure heal —
  the task is live and refunding would steal a payable escrow.
* chain record shows a live lock **and no assignment and no tombstone** →
  the submit died before distribution, nobody can claim the escrow →
  *refund* it on-chain and mark the row REFUNDED. The chain refund is
  idempotent per job id and ``refund_orphaned`` re-checks the status under
  the manager lock, so concurrent workers/races cannot double-act.
  (Pre-#3027 rows carry no tombstone: an assignment evicted before the
  first probe is indistinguishable from "never distributed" and still
  takes this path — the tombstone can only protect rows stamped while the
  evidence existed.)
* no record / settled record / record still mid-flight → skip and stamp
  ``metadata["orphan_probe_at"]`` so bookkeeping-only PENDING rows
  (payment without a lock payload — PENDING by design) rotate out of the
  candidate batch instead of starving it.

A genuinely row-less on-chain escrow cannot be enumerated — the chain RPC
exposes point reads only, no escrow list — so this sweeper covers every
case where a local row exists in a non-LOCKED state; the strict persist in
``_create_task_escrow`` prevents new row-less occurrences.
"""

from __future__ import annotations

import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.payment_escrow import META_WAS_DISTRIBUTED_AT, EscrowEntry, EscrowStatus

from .chain_escrow import ChainEscrowClient, EscrowRPCError, make_refund_submitter, record_matches_entry

logger = get_logger(__name__)

# Local states that can mask a live on-chain lock. PENDING is where an
# ambiguous submit leaves the row (``lock()`` flips only after the chain
# answers); REJECTED is terminal for the *recorded* lock tx, but a different
# sealed lock for the same job id can still hold funds.
_ORPHAN_ELIGIBLE_STATUSES = (EscrowStatus.PENDING, EscrowStatus.REJECTED)

# Same live-lock predicate the coordinator-api stranded pass uses (#2996):
# the record must be unsettled, carry no refund/release leg, have released
# nothing, and still read locked/funded. Anything settled or mid-work stays
# untouched — the chain refund endpoint's own state machine is the second
# gate, this list is the first.
_STRANDED_ESCROW_STATES = frozenset({"", "locked", "funded", "created", "job_started"})
_STRANDED_ESCROW_STATUSES = frozenset({"", "locked", "funded"})
_SETTLED_ESCROW_STATES = frozenset({"released", "refunded"})

# Metadata key stamping the last definitive chain probe, so skipped
# candidates re-probe on the grace cadence instead of every sweep.
META_ORPHAN_PROBE_AT = "orphan_probe_at"

# Metadata key counting definitive lock-less chain proofs (#3386): a 404
# record or an already-settled record can never grow a live lock later, so
# each stamps a miss. After _MAX_LOCKLESS_PROOFS misses the row is proven
# bookkeeping-only and leaves the candidate set for good — it stays PENDING
# (harmless: no on-chain funds can exist) but stops consuming batch slots.
META_ORPHAN_PROBE_MISSES = "orphan_probe_misses"
_MAX_LOCKLESS_PROOFS = 3

ORPHAN_REFUND_REASON = "orphaned_lock_no_payment_row"

# The refund endpoint answers 425 while the lock is not yet sealed — same
# retryable deferral the submit path honours; the sweep just tries again.
_LOCK_NOT_CONFIRMED_STATUS = 425


def _record_is_settled(record: dict[str, Any]) -> bool:
    """True when the node's escrow record is already settled either way."""
    if record.get("released_at") or record.get("refunded_at"):
        return True
    state = str(record.get("state") or "").lower()
    status = str(record.get("status") or "").lower()
    return state in _SETTLED_ESCROW_STATES or status in _SETTLED_ESCROW_STATES


def _released_amount_is_zero(record: dict[str, Any]) -> bool:
    """True when the escrow record shows nothing was paid out to the provider."""
    raw = record.get("released_amount")
    if raw is None or raw == "":
        return True
    try:
        return Decimal(str(raw)) == 0
    except (InvalidOperation, ValueError):
        return False


def escrow_record_is_stranded(record: dict[str, Any] | None) -> bool:
    """True when the node's escrow record shows a live lock the local row never saw.

    A missing record (``None`` — the client's 404 mapping) is NOT stranded:
    nothing was ever locked. Mirrors ``_escrow_record_is_stranded`` in the
    coordinator-api stuck-escrow sweeper (#2996).
    """
    if not isinstance(record, dict):
        return False
    if _record_is_settled(record):
        return False
    if record.get("refund_tx_hash") or record.get("released_at") or record.get("refunded_at"):
        return False
    if not _released_amount_is_zero(record):
        return False
    state = str(record.get("state") or "").lower()
    status = str(record.get("status") or "").lower()
    if not state and not status:
        return False
    return state in _STRANDED_ESCROW_STATES and status in _STRANDED_ESCROW_STATUSES


# Local rows that can no longer act on a live chain lock. A sibling in any
# other state — including REJECTED, whose recorded lock tx may itself have
# been misrejected — still counts as a potential owner of the lock (#3383).
_TERMINAL_LOCAL_STATUSES = frozenset({EscrowStatus.RELEASED, EscrowStatus.REFUNDED, EscrowStatus.EXPIRED})


def chain_lock_owned_by_sibling(mgr: Any, entry: EscrowEntry, record: dict[str, Any] | None) -> bool:
    """True when another row for the same ``task_id`` already owns the chain
    lock ``record`` describes (#3383).

    A same-task resubmission gets a fresh escrow row; when its lock seals
    while an older sibling is still sweep-eligible, the record's lock hash /
    contract id belong to the NEWER row. Adopting through the older row
    would steal the sibling's lock bookkeeping and refunding would drain
    its escrow.
    """
    if mgr is None or not isinstance(record, dict):
        return False
    lock_hash = record.get("lock_tx_hash")
    contract_id = record.get("contract_id")
    if not lock_hash and not contract_id:
        return False
    for other in mgr.get_all_escrows():
        if other.escrow_id == entry.escrow_id or other.task_id != entry.task_id:
            continue
        if other.status in _TERMINAL_LOCAL_STATUSES:
            continue
        if lock_hash and other.tx_hash_lock and str(other.tx_hash_lock) == str(lock_hash):
            return True
        if contract_id and other.contract_id and str(other.contract_id) == str(contract_id):
            return True
    return False


def chain_lock_postdates_candidate(mgr: Any, entry: EscrowEntry, record: dict[str, Any] | None) -> bool:
    """True when a NEWER same-task sibling row was created before the chain
    lock's ``created_at`` — the lock can only be that sibling's (#3383).

    ``record["created_at"]`` is the chain-side escrow record creation (the
    lock's apply time). A sibling created between this candidate and the
    lock's creation submitted the lock this candidate is now reading.
    Unparseable timestamps fail open — no sibling proof, no refusal.
    """
    if mgr is None or not isinstance(record, dict) or entry.created_at is None:
        return False
    raw = record.get("created_at")
    if not raw:
        return False
    try:
        lock_ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return False
    for other in mgr.get_all_escrows():
        if other.escrow_id == entry.escrow_id or other.task_id != entry.task_id:
            continue
        if other.status in _TERMINAL_LOCAL_STATUSES:
            continue
        created = other.created_at
        if created is not None and entry.created_at < created <= lock_ts:
            return True
    return False


class OrphanedTaskEscrowSweeper:
    """One reconciliation pass over PENDING/REJECTED task escrows (#2998).

    Synchronous throughout — the chain client and the escrow store are both
    sync — so the lifespan loop runs ``run_once`` via ``asyncio.to_thread``
    like the sibling expire sweep (#1750).
    """

    def __init__(
        self,
        *,
        payment_escrow: Any = None,
        escrow_rpc: ChainEscrowClient | None = None,
        load_balancer: Any = None,
        grace_seconds: float = 900.0,
        batch_size: int = 25,
        dry_run: bool = False,
    ) -> None:
        self._payment_escrow = payment_escrow
        self._escrow_rpc = escrow_rpc
        self._load_balancer = load_balancer
        self.grace_seconds = grace_seconds
        self.batch_size = batch_size
        self.dry_run = dry_run

    def _task_was_distributed(self, task_id: str, entry: EscrowEntry) -> bool:
        """True when the task's escrow is known to have been distributed (#3027).

        Signals, strongest first:

        * the entry's own ``was_distributed_at`` tombstone — stamped when
          the load balancer creates the assignment and re-stamped here on
          first observation; it lives in the escrow store, so it survives
          both the balancer's bounded assignment map (terminal records are
          evicted past ``_max_assignments``) and restarts;
        * a live load-balancer assignment — also stamps the tombstone so a
          later eviction cannot un-say it;
        * an unreadable balancer — treated as distributed, never refund
          blind (existing safe direction).

        With no tombstone and no assignment the submit died before
        distribution.
        """
        if entry.metadata.get(META_WAS_DISTRIBUTED_AT):
            return True
        lb = self._load_balancer
        if lb is None:
            return False
        try:
            assignment = lb.get_assignment(task_id)
        # an unreadable balancer must not refund; treat as distributed
        except Exception:  # noqa: BLE001
            logger.warning("Orphan sweep could not read assignment for task %s", task_id)
            return True
        if assignment is None:
            return False
        self._stamp_distributed(entry)
        return True

    def _stamp_distributed(self, entry: EscrowEntry) -> None:
        """Tombstone ``entry`` as distributed so the verdict outlives eviction.

        Best-effort like ``_stamp_probe``: the in-memory metadata mutation
        already holds for this process even if the store write fails.
        """
        if self.dry_run:
            return
        mgr = self._payment_escrow
        if mgr is None:
            return
        try:
            entry.metadata[META_WAS_DISTRIBUTED_AT] = time.time()
            mgr.persist_entry(entry)
        # the stamp is best-effort bookkeeping
        except Exception:  # noqa: BLE001
            logger.debug("Could not stamp distributed tombstone for escrow %s", entry.escrow_id)

    def _stamp_probe(self, entry: EscrowEntry, *, lockless: bool = False) -> None:
        """Record the probe attempt so still-eligible candidates rotate out
        of the batch (#3012).

        Stamped on EVERY outcome that leaves the entry eligible — settled/
        missing records, failed reads, deferred and failed refunds, CAS-loss
        skips — so a full batch of persistent entry-specific failures cannot
        starve later recoverable escrows, and retries stay bounded to one
        probe per grace cadence. ``dry_run`` persists nothing.

        ``lockless=True`` (#3386) is reserved for outcomes that can never
        grow a live lock later — a 404 record or an already-settled record —
        and additionally counts a lock-less proof. Mid-flight states, RPC
        failures and ambiguous records pass ``False``: the lock may still be
        sealing. After ``_MAX_LOCKLESS_PROOFS`` proofs the row leaves the
        candidate set for good — it stays PENDING (harmless: no on-chain
        funds can exist) but stops consuming batch slots.
        """
        if self.dry_run:
            return
        mgr = self._payment_escrow
        if mgr is None:
            return
        try:
            entry.metadata[META_ORPHAN_PROBE_AT] = time.time()
            if lockless:
                try:
                    misses = int(entry.metadata.get(META_ORPHAN_PROBE_MISSES) or 0) + 1
                except (TypeError, ValueError):
                    misses = 1
                entry.metadata[META_ORPHAN_PROBE_MISSES] = misses
            mgr.persist_entry(entry)
        # the stamp is best-effort bookkeeping
        except Exception:  # noqa: BLE001
            logger.debug("Could not stamp orphan probe for escrow %s", entry.escrow_id)

    def _probe_due(self, entry: EscrowEntry, cutoff: float) -> bool:
        """True when the entry is past grace and due for a (re)probe."""
        created = entry.created_at or 0.0
        if created >= cutoff:
            return False
        last_probe = entry.metadata.get(META_ORPHAN_PROBE_AT)
        try:
            last_probe_f = float(last_probe) if last_probe is not None else 0.0
        except (TypeError, ValueError):
            last_probe_f = 0.0
        # Re-probe on the same cadence as the grace period: a skipped row
        # waits ~grace_seconds before the next chain read.
        return last_probe_f < cutoff

    def _lockless_proven(self, entry: EscrowEntry) -> bool:
        """True when the row has been proven lock-less often enough to retire
        from the candidate set (#3386)."""
        try:
            return int(entry.metadata.get(META_ORPHAN_PROBE_MISSES) or 0) >= _MAX_LOCKLESS_PROOFS
        except (TypeError, ValueError):
            return False

    def _reconcile_candidate(self, entry: EscrowEntry, client: ChainEscrowClient, counts: dict[str, int]) -> None:
        """Point-read the chain for one candidate and adopt or refund it."""
        try:
            record = client.get_escrow_record(entry.task_id)
        except EscrowRPCError as e:
            counts["failed"] += 1
            # #3012: stamp the attempt — an unstamped failure stays at the
            # head of every oldest-first batch and starves later entries.
            self._stamp_probe(entry)
            logger.warning("Orphan escrow sweep could not read chain record for task %s: %s", entry.task_id, e)
            return
        if not escrow_record_is_stranded(record):
            counts["skipped"] += 1
            # #3386: a 404 or an already-settled record can never grow a live
            # lock later — count it as a lock-less proof so bookkeeping-only
            # PENDING rows retire from the candidate set instead of re-probing
            # forever. Ambiguous non-stranded records only stamp the probe.
            lockless = record is None or _record_is_settled(record)
            self._stamp_probe(entry, lockless=lockless)
            return
        if not record_matches_entry(record, entry):
            # #3381: the chain record under this task_id names different
            # parties/amount/lock than the local row — it is a FOREIGN
            # escrow (market job, coordinator-api job, another task). Neither
            # adopt nor refund may touch it; flag for operator review.
            counts["skipped"] += 1
            self._stamp_probe(entry)
            rec = record if isinstance(record, dict) else {}
            entry.metadata["foreign_escrow_suspect"] = True
            entry.metadata["foreign_escrow_record"] = {
                "buyer": rec.get("buyer"),
                "provider": rec.get("provider"),
                "amount": rec.get("amount"),
                "lock_tx_hash": rec.get("lock_tx_hash"),
            }
            try:
                self._payment_escrow.persist_entry(entry)
            # the flag is best-effort; the skip already held
            except Exception:  # noqa: BLE001
                logger.debug("Could not flag foreign-escrow suspect on %s", entry.escrow_id)
            logger.error(
                "Orphan sweep refused to act on FOREIGN escrow record for task %s (escrow %s): "
                "record buyer=%s provider=%s amount=%s lock=%s vs row requester=%s agent=%s amount=%s",
                entry.task_id,
                entry.escrow_id,
                rec.get("buyer"),
                rec.get("provider"),
                rec.get("amount"),
                rec.get("lock_tx_hash"),
                entry.requester,
                entry.agent,
                entry.amount,
            )
            return
        if chain_lock_owned_by_sibling(self._payment_escrow, entry, record) or chain_lock_postdates_candidate(
            self._payment_escrow, entry, record
        ):
            # #3383: the live chain lock belongs to a NEWER same-task row
            # (resubmission), not this candidate — adopting would steal the
            # sibling's lock bookkeeping and refunding would drain its
            # escrow. Skip and re-probe on cadence.
            counts["skipped"] += 1
            self._stamp_probe(entry)
            entry.metadata["chain_lock_owned_by_sibling"] = True
            try:
                self._payment_escrow.persist_entry(entry)
            # the flag is best-effort; the skip already held
            except Exception:  # noqa: BLE001
                logger.debug("Could not flag sibling-owned chain lock on %s", entry.escrow_id)
            logger.error(
                "Orphan sweep refused to act on chain lock for task %s (escrow %s): "
                "lock is owned by / postdates a same-task sibling row",
                entry.task_id,
                entry.escrow_id,
            )
            return
        distributed = self._task_was_distributed(entry.task_id, entry)
        # #3383: a REJECTED row may adopt only when it recorded the very
        # lock hash the chain record carries — proof the rejection verdict
        # was wrong. A REJECTED row with no lock hash can never prove the
        # live lock is its own, so the REJECTED arm is refund-only.
        adoptable = entry.status == EscrowStatus.PENDING or (
            entry.status == EscrowStatus.REJECTED and entry.tx_hash_lock is not None
        )
        if distributed and adoptable:
            self._adopt_candidate(entry, record, counts)
        else:
            self._refund_candidate(entry, record, client, counts)

    def _adopt_candidate(self, entry: EscrowEntry, record: dict[str, Any] | None, counts: dict[str, int]) -> None:
        """Heal a distributed task's row to LOCKED from the chain record."""
        # Live work owns this escrow — flip the row to LOCKED so the normal
        # settle/expire paths can act on it.
        if self.dry_run:
            logger.info("[DRY-RUN] Would adopt chain lock for escrow %s (task %s)", entry.escrow_id, entry.task_id)
            counts["adopted"] += 1
            return
        prior_status = entry.status
        adopted = self._payment_escrow.adopt_chain_lock(
            entry,
            tx_hash_lock=record.get("lock_tx_hash") if isinstance(record, dict) else None,
            contract_id=record.get("contract_id") if isinstance(record, dict) else None,
        )
        if adopted:
            counts["adopted"] += 1
            logger.warning(
                "Adopted on-chain lock for escrow %s (task %s): local row was %s",
                entry.escrow_id,
                entry.task_id,
                prior_status,
            )
        else:
            counts["skipped"] += 1
            # CAS loss leaves the row eligible — stamp so it rotates (#3012).
            self._stamp_probe(entry)

    def _refund_candidate(
        self, entry: EscrowEntry, record: dict[str, Any] | None, client: ChainEscrowClient, counts: dict[str, int]
    ) -> None:
        """Refund an orphan whose submit died before distribution.

        The chain record's ``lock_tx_hash``/``contract_id`` are handed to
        ``refund_orphaned`` so the verified lock identity lands on the row
        *before* the refund tx is submitted (#3006): if that refund is
        apply-rejected, the reconcile restores LOCKED and the expire sweep
        can build a real chain submitter — without the backfill the row
        reads bookkeeping-only and gets marked REFUNDED with no transaction,
        stranding the on-chain funds.
        """
        if self.dry_run:
            logger.info("[DRY-RUN] Would refund orphaned escrow %s (task %s)", entry.escrow_id, entry.task_id)
            counts["refunded"] += 1
            return
        submitter = make_refund_submitter(client, entry.task_id, reason=ORPHAN_REFUND_REASON)
        try:
            self._payment_escrow.refund_orphaned(
                entry,
                submitter=submitter,
                tx_hash_lock=record.get("lock_tx_hash") if isinstance(record, dict) else None,
                contract_id=record.get("contract_id") if isinstance(record, dict) else None,
            )
        except ValueError:
            # A concurrent transition (resubmit lock, settle path) won —
            # the CAS inside refund_orphaned already re-checked. The row is
            # still eligible; stamp so it rotates instead of pinning the head.
            counts["skipped"] += 1
            self._stamp_probe(entry)
            return
        except EscrowRPCError as e:
            # #3012: deferred/failed refunds stay eligible — stamp the
            # attempt so they re-probe on the grace cadence, not every pass.
            self._stamp_probe(entry)
            if e.status_code == _LOCK_NOT_CONFIRMED_STATUS:
                counts["deferred"] += 1
            else:
                counts["failed"] += 1
                logger.error("Orphan escrow refund failed for task %s: %s", entry.task_id, e)
            return
        counts["refunded"] += 1
        logger.warning(
            "Refunded orphaned escrow %s for task %s: on-chain lock had no payment row",
            entry.escrow_id,
            entry.task_id,
        )

    def run_once(self) -> dict[str, int]:
        """One reconciliation pass. Returns counts for logging and tests."""
        counts = {"candidates": 0, "adopted": 0, "refunded": 0, "failed": 0, "deferred": 0, "skipped": 0}
        mgr = self._payment_escrow
        client = self._escrow_rpc
        if mgr is None or client is None:
            return counts
        cutoff = time.time() - self.grace_seconds

        def _last_probe(entry: EscrowEntry) -> float:
            try:
                return float(entry.metadata.get(META_ORPHAN_PROBE_AT) or 0.0)
            except (TypeError, ValueError):
                return 0.0

        # #3386: rows proven lock-less leave the candidate set, and the batch
        # is ordered by last-probe time (never-probed first, created_at as
        # tiebreak) instead of created_at — bookkeeping-only PENDING rows that
        # can never strand a lock no longer pin the head of every batch ahead
        # of real orphans.
        candidates = sorted(
            (
                e
                for e in mgr.get_all_escrows()
                if e.status in _ORPHAN_ELIGIBLE_STATUSES and self._probe_due(e, cutoff) and not self._lockless_proven(e)
            ),
            key=lambda e: (_last_probe(e), e.created_at or 0.0),
        )[: self.batch_size]
        for entry in candidates:
            counts["candidates"] += 1
            self._reconcile_candidate(entry, client, counts)
        logger.debug(
            "Orphaned escrow sweep complete: candidates=%s adopted=%s refunded=%s failed=%s deferred=%s skipped=%s",
            counts["candidates"],
            counts["adopted"],
            counts["refunded"],
            counts["failed"],
            counts["deferred"],
            counts["skipped"],
        )
        return counts
