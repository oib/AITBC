"""Auto-refund escrows that are stuck in non-completable job states.

A job that is canceled, fails, expires, or is disputed and never resolved may
still have its payment escrowed. This sweeper refunds those held payments back
to the buyer after a grace period, so funds do not remain locked forever.

A refund the node defers with HTTP 425 ("escrow lock not yet sealed") is
retried, but only for a bounded time: a lock that never lands would get that
answer forever. Past the give-up window the sweeper asks the node where the
lock is and marks the payment failed (no refund, no chain write) only when the
lock is neither sealed nor in the mempool.
"""

from __future__ import annotations

import asyncio
import copy
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import String, cast, update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError
from aitbc.network import AsyncAITBCHTTPClient
from aitbc_shared import JobPayment, PaymentEscrow

from ....config import settings
from ....storage.db import get_engine
from ...infrastructure.domain.job import Job
from ..acceptance import DISPUTED, HELD_STATES, META_DISPUTED_AT, REFUNDABLE_STATES, SETTLEMENT_FAILED
from ..domain.escrow_relay import EscrowRelay
from ..provider_binding import same_address
from .escrow_relay_metrics import (
    STUCK_ESCROW_REASON_REFUND_ERROR,
    STUCK_ESCROW_REASON_UNDERFUNDED,
    record_stuck_escrow_refund_failure,
)
from .payments import (
    PaymentService,
    _escrow_record_is_settled,
    _find_http_status_error,
    _is_settlement_underfunded,
    _lookup_chain_lock,
    _lookup_escrow_record,
)
from .payments_helpers import _chain_settlement_inflight
from .payments_refund import _is_market_host_rail, _result_is_delivered

logger = get_logger(__name__)

# Expected failure surface for the stuck-escrow sweep -- it calls
# PaymentService.refund_payment and probes the chain RPC, both money
# paths, so the tuple mirrors the payment service's own surface:
# filesystem/JSON, data-shape, runtime, SQLAlchemy session errors, lazy
# imports, httpx transport errors, the aitbc error hierarchy,
# HTTPException (ownership/validation failures the service raises),
# decimal parse failures, timestamp overflows and assertion guards.
# BaseExceptions still propagate (asyncio.CancelledError is re-raised
# explicitly).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    RuntimeError,
    AssertionError,
    OverflowError,
    ImportError,
    SQLAlchemyError,
    AITBCError,
    httpx.HTTPError,
    InvalidOperation,
    HTTPException,
)

# First time the node answered 425 "lock not sealed" to this payment's refund.
META_UNSEALED_SINCE = "unsealed_since"
META_REFUND_SKIPPED = "refund_skipped"
REFUND_SKIPPED_NEVER_SEALED = "escrow_lock_never_sealed"

# Last time the underfunded-settlement-wallet WARNING fired for this payment.
# The chain refuses every refund while the wallet is short (#2329), so the
# warning repeats at most once per alert window per payment instead of once
# per sweep; the Prometheus counter still ticks on every refusal.
META_SETTLEMENT_UNDERFUNDED_AT = "settlement_wallet_underfunded_at"

# How many pending transactions the mempool probe asks for — the node clamps
# ``limit`` to 500, so a larger ask can NEVER fill the page and the "page
# full" guard below would be dead code: a lock sitting past the first 500
# entries would read as absent and the sweeper would demote a live escrow
# (#4445 — the #4432 variant the escrow-route fix missed). When the payment
# carries the buyer address the probe is ``sender=``-scoped, so the page
# covers that sender's pending txs instead of the whole mempool's head.
_MEMPOOL_PROBE_LIMIT = 500

LOCK_SEALED = "sealed"
LOCK_IN_MEMPOOL = "mempool"
LOCK_ABSENT = "absent"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def stuck_escrow_sweeper_enabled() -> bool:
    """Whether the stuck-escrow sweeper should run. Defaults to true."""
    return os.getenv("COORDINATOR_STUCK_ESCROW_SWEEP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


def _to_utc(dt: datetime | None) -> datetime | None:
    """Make a datetime comparable with ``datetime.now(UTC)``."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_utc(raw: Any) -> datetime | None:
    """Parse an ISO timestamp from payment metadata as UTC, or None."""
    if not raw:
        return None
    try:
        return _to_utc(datetime.fromisoformat(str(raw)))
    except (TypeError, ValueError):
        return None


def slash_obligation_discharged(result: dict[str, Any]) -> bool:
    """#5161: whether a slash() result discharges the obligation.

    Close only when a slash was submitted — the durable pending row rides
    the fire-and-reconcile machinery from there, so a ``pending_id`` in the
    result (submitted / in-flight sibling / ambiguous) discharges it — or
    when no bond exists at all (never required, or released before the fire:
    nothing can ever be slashed, and re-reporting a moot obligation forever
    hides the real ones). Every other refusal — unconfigured authority,
    miner without a wallet, zero computed amount, or anything unrecognised
    — leaves the obligation OPEN: nothing was slashed, and the sweep
    re-tries and re-reports until someone resolves it.
    """
    if result.get("slashed") is True or result.get("pending_id"):
        return True
    return str(result.get("reason", "")).startswith(("no active bond", "job does not require"))


def _operator_ruling(meta_data: dict[str, Any] | None) -> str | None:
    """The outcome of the stored operator ruling, if one is recorded (#5100).

    Returns "release"/"refund" for a well-formed ruling, the empty string for
    a present-but-corrupt one (evidence, not a verdict — the caller skips the
    row rather than guessing which side to pay), and None when no ruling is
    recorded at all.
    """
    if not meta_data:
        return None
    ruling = meta_data.get("operator_ruling")
    if ruling is None:
        return None
    if not isinstance(ruling, dict):
        logger.error("Stored operator ruling is not a dict: %r — skipping the row rather than guessing", ruling)
        return ""
    # #5234: a withdrawn ruling is no ruling — the operator took it back
    # through the withdraw route (the only way out of a refund that provably
    # cannot execute); the stamped dict stays as evidence.
    if ruling.get("withdrawn_at"):
        return None
    outcome = ruling.get("outcome")
    if outcome in ("release", "refund"):
        return str(outcome)
    logger.error("Stored operator ruling carries an unknown outcome %r — skipping the row rather than guessing", outcome)
    return ""


def _disputed_at(meta_data: dict[str, Any] | None) -> datetime | None:
    """Parse the disputed-at timestamp from payment metadata, if present."""
    if not meta_data:
        return None
    raw = meta_data.get(META_DISPUTED_AT)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except (TypeError, ValueError) as e:
        logger.warning("Could not parse disputed_at %r: %s", raw, e)
        return None


class StuckEscrowSweeper:
    """Refund held escrows for jobs that cannot complete or are not resolved."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        min_age_seconds: int | None = None,
        disputed_min_age_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
        unsealed_giveup_seconds: int | None = None,
        underfund_alert_seconds: int | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_STUCK_ESCROW_SWEEP_INTERVAL_SECONDS", 300)
        # Give the normal cancel/fail/expire handlers time to settle on their own.
        self.min_age_seconds = min_age_seconds or _env_int("COORDINATOR_STUCK_ESCROW_SWEEP_MIN_AGE_SECONDS", 120)
        # Disputes are operator-resolvable; give them a longer default before auto-refunding.
        self.disputed_min_age_seconds = disputed_min_age_seconds or _env_int(
            "COORDINATOR_STUCK_ESCROW_SWEEP_DISPUTED_MIN_AGE_SECONDS", 86400
        )
        self.batch_size = batch_size or _env_int("COORDINATOR_STUCK_ESCROW_SWEEP_BATCH_SIZE", 25)
        # How long a refund may keep getting 425 "lock not sealed" before the
        # sweeper checks whether the lock exists at all.
        self.unsealed_giveup_seconds = unsealed_giveup_seconds or _env_int(
            "COORDINATOR_STUCK_ESCROW_UNSEALED_GIVEUP_SECONDS", 3600
        )
        # Minimum spacing between underfunded-wallet WARNINGs for one payment.
        self.underfund_alert_seconds = underfund_alert_seconds or _env_int(
            "COORDINATOR_STUCK_ESCROW_UNDERFUNDED_ALERT_SECONDS", 3600
        )
        self.dry_run = os.getenv("COORDINATOR_STUCK_ESCROW_SWEEP_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    @staticmethod
    def _ruled_settlement_failed_verdict(payment: JobPayment) -> tuple[bool, str] | None:
        """The #5185 ruling read for a settlement_failed row.

        (True, reason) when a valid ruling makes the row a candidate — the
        ruled direction re-drives; (False, "") for a corrupt ruling, which
        skips loudly because guessing which side to pay is worse than
        stranding; None when no ruling is stored at all, leaving the row to
        the legacy state-based logic.
        """
        ruling = _operator_ruling(payment.meta_data)
        if ruling in ("release", "refund"):
            return True, f"operator ruled {ruling}; finishing the ruled direction from settlement_failed"
        if ruling is not None:
            return False, ""
        return None

    def _is_stuck(self, job: Job, payment: JobPayment) -> tuple[bool, str]:
        """Return (True, reason) if this held payment should be auto-refunded."""
        now = datetime.now(UTC)

        # #5185: a stored ruling owns the row in settlement_failed exactly as
        # it does in dispute — the ruling IS the resolution, not the job
        # state. Read before every state-based branch: a ruled direction is
        # never overridden by what the job happens to look like, and a
        # COMPLETED job's stranded ruling (the refund envelope dropped after
        # the ruling was stored) becomes a candidate here instead of sitting
        # settlement_failed forever. No ruling at all falls through to the
        # legacy state logic unchanged: settlement_failed stays operator
        # territory.
        if payment.status == SETTLEMENT_FAILED:
            verdict = self._ruled_settlement_failed_verdict(payment)
            if verdict is not None:
                return verdict

        # Terminal non-completable job states.
        if job.state in {"CANCELED", "FAILED", "EXPIRED"}:
            return self._terminal_state_verdict(job, payment, now)

        # Disputed payments stay in held state until an operator rules. If no
        # ruling is issued within the longer grace period, refund the buyer.
        if payment.status == DISPUTED:
            return self._disputed_verdict(job, payment, now)

        return False, ""

    def _terminal_state_verdict(self, job: Job, payment: JobPayment, now: Any) -> tuple[bool, str]:
        """The CANCELED/FAILED/EXPIRED branch of _is_stuck — extracted, not
        changed (c901 push-gate repair)."""
        # #2680: once usable output is delivered, any refund is an
        # arbiter call — the non-admin delivered-work gate in
        # refund_payment does not apply here because the sweeper passes
        # is_admin=True. Without this check a client could cancel a
        # RUNNING job after the miner delivered and collect the work
        # AND the refund. Leave the payment held for an operator.
        # (The disputed branch is untouched: a COMPLETED job always
        # reads as delivered there, and its 24h auto-refund is the
        # designed operator-timeout fallback.)
        if _result_is_delivered(job):
            return False, ""
        # #5137: a market rental's settlement is market-owned end-to-end
        # — the sweeper must never AUTO-refund it, whatever the mirror
        # job's state. The buyer's cancel-first attack exists precisely
        # because cancellation makes the row a candidate here.
        # Recognition is the market_job_id binding the client cannot
        # omit (the funding validation forces it onto coordinator-funded
        # rows), not the informal source marker alone. Deliberate
        # operator rulings are exempt — they re-drive below, since a
        # recorded ruling IS the resolution, not an automatic guess.
        if _is_market_host_rail(job, payment):
            return False, ""
        updated_at = _to_utc(payment.updated_at)
        if updated_at and updated_at < now - timedelta(seconds=self.min_age_seconds):
            return True, f"job {job.state.lower()} and escrow not released"
        return False, ""

    def _disputed_verdict(self, job: Job, payment: JobPayment, now: Any) -> tuple[bool, str]:
        """The DISPUTED branch of _is_stuck — extracted, not changed
        (c901 push-gate repair)."""
        # #5100: a recorded ruling IS the resolution — the grace period
        # exists to give the operator time to rule, and once the ruling is
        # stored there is nothing left to wait for. The row becomes a
        # candidate immediately so the ruled direction re-drives now; a
        # corrupt ruling is skipped loudly rather than guessed at.
        ruling = _operator_ruling(payment.meta_data)
        if ruling in ("release", "refund"):
            return True, f"operator ruled {ruling}; re-driving the ruled direction"
        if ruling is not None:
            return False, ""
        # #5137: the 24h operator-timeout fallback is automatic — it
        # must not fire on a market rental either. A written ruling
        # above is deliberate and stays exempt.
        if _is_market_host_rail(job, payment):
            return False, ""
        disputed_at = _to_utc(_disputed_at(payment.meta_data)) or _to_utc(payment.updated_at)
        if disputed_at and disputed_at < now - timedelta(seconds=self.disputed_min_age_seconds):
            return True, "dispute not resolved and escrow not released"
        return False, ""

    def _find_candidates(self, session: Any) -> list[tuple[Job, JobPayment, str]]:
        """Jobs whose payment is held but the job is canceled, failed, expired, or disputed."""
        stmt = (
            select(Job, JobPayment)
            .join(JobPayment, col(Job.payment_id) == JobPayment.id)
            .where(col(JobPayment.status).in_(HELD_STATES | {SETTLEMENT_FAILED}))
            .where(col(JobPayment.escrowed_at).is_not(None))
            .where(col(Job.payment_id).is_not(None))
            .where(col(Job.state).in_({"CANCELED", "FAILED", "EXPIRED"}))
        )
        # Page with OFFSET until a short page on BOTH queries: _is_stuck
        # filters in Python (min-age, dispute grace), so a single LIMIT
        # batch lets ineligible head rows starve eligible ones (#2699).
        jobs = []
        offset = 0
        while True:
            page = list(session.execute(stmt.order_by(Job.id).offset(offset).limit(self.batch_size)).all())
            jobs.extend(page)
            if len(page) < self.batch_size:
                break
            offset += self.batch_size

        # Disputed payments may keep state==COMPLETED, so query them separately.
        # #5185: settlement_failed rows on COMPLETED jobs ride along — the
        # ruling read in _is_stuck admits only rows with a stored ruling;
        # everything else is filtered out there exactly as before.
        dispute_stmt = (
            select(Job, JobPayment)
            .join(JobPayment, col(Job.payment_id) == JobPayment.id)
            .where(col(JobPayment.status).in_((DISPUTED, SETTLEMENT_FAILED)))
            .where(col(JobPayment.escrowed_at).is_not(None))
            .where(col(Job.payment_id).is_not(None))
            .where(col(Job.state) == "COMPLETED")
        )
        offset = 0
        while True:
            page = list(session.execute(dispute_stmt.order_by(Job.id).offset(offset).limit(self.batch_size)).all())
            jobs.extend(page)
            if len(page) < self.batch_size:
                break
            offset += self.batch_size

        out = []
        for job, payment in jobs:
            if payment is None:
                continue
            should_refund, reason = self._is_stuck(job, payment)
            if should_refund:
                out.append((job, payment, reason))
        return out

    async def _redrive_ruled_release(self, session: Any, job: Job) -> str:
        """Re-drive a ruled release; returns the counts key for the outcome.

        release_payment is idempotent (chain-side dedup adopts or re-issues
        the envelope) and carries its own attempt cap, so re-driving every
        sweep is safe; a False answer leaves the row disputed for the next
        pass.
        """
        if not job.payment_id:
            return "failed"
        try:
            released = await PaymentService(session).release_payment(
                job.client_id, job.id, job.payment_id, "operator ruled release"
            )
        except _OPS_ERRORS as e:
            logger.error("Stuck escrow ruled-release re-drive raised for job %s: %s", job.id, e)
            return "failed"
        if released:
            return "released"
        logger.warning("Job %s ruled release did not settle; retrying next sweep", job.id)
        return "failed"

    async def _fire_slash_obligation(self, session: Any, job: Job, payment: JobPayment) -> None:
        """Discharge a stored slash obligation once its refund has settled.

        #5161: the obligation closes only when the slash was submitted (the
        slashing service records its own durable pending row before any chain
        submit — #4429 — so the fire-and-reconcile machinery takes over) or
        when no bond exists at all. Every other refusal — unconfigured
        authority, miner without a wallet, zero computed amount — is logged
        critical and leaves the obligation OPEN; the sweep re-fires it on
        every pass until someone resolves it.
        """
        # deepcopy: a shallow copy shares the nested obligation dict with the
        # ORM's loaded value, so mutating it makes old == new contentwise and
        # the plain JSON column never flags dirty — the write silently drops.
        meta = copy.deepcopy(payment.meta_data or {})
        obligation = meta.get("slash_obligation")
        if not isinstance(obligation, dict) or obligation.get("fulfilled_at"):
            return
        from ...market.services.bond_slashing import BondSlashingService, SlashingCondition

        result = await BondSlashingService(session).slash(
            job, SlashingCondition.FRAUD, str(obligation.get("reason") or "dispute ruled for the buyer")
        )
        if not slash_obligation_discharged(result):
            logger.critical(
                "Slash obligation for job %s could not fire (%s); the obligation stays unfulfilled in the payment meta",
                job.id,
                result.get("reason"),
            )
            return
        obligation["fulfilled_at"] = datetime.now(UTC).isoformat()
        obligation["slash_result"] = {k: v for k, v in result.items() if isinstance(v, (str, bool, int, float, type(None)))}
        payment.meta_data = meta
        session.add(payment)
        session.commit()  # ratchet: unawaited-async
        logger.info("Slash obligation for job %s fired after the ruled refund settled: %s", job.id, result)

    async def _fire_open_obligations(self, session: Any) -> None:
        """#5161: re-fire open slash obligations on already-refunded rows.

        The fire in the refund pass covers only the settle-in-this-sweep
        case: a service stop between the refund write and the fire, an
        unconfigured authority at that moment, or a refusal that correctly
        leaves the obligation open would otherwise lose the slash for good,
        because a refunded row is never a sweep candidate again. Keyset-
        paged over the (small) set of refunded rows carrying any obligation
        key; fulfilled ones are filtered in Python and cost only a read.
        """
        if self.dry_run:
            return
        last_id = ""
        while True:
            rows = list(
                session.execute(
                    select(JobPayment)
                    .where(
                        JobPayment.status == "refunded",
                        col(JobPayment.id) > last_id,
                        cast(JobPayment.meta_data, String).like("%slash_obligation%"),
                    )
                    .order_by(JobPayment.id)
                    .limit(200)
                )
                .scalars()
                .all()
            )
            if not rows:
                return
            for payment in rows:
                meta = payment.meta_data or {}
                obligation = meta.get("slash_obligation")
                if not isinstance(obligation, dict) or obligation.get("fulfilled_at"):
                    continue
                job = session.get(Job, payment.job_id) if payment.job_id else None
                if job is None:
                    continue
                await self._fire_slash_obligation(session, job, payment)
            last_id = rows[-1].id
            if len(rows) < 200:
                return

    async def run_once(self) -> dict[str, int]:
        """One sweep. Returns counts for logging and tests."""
        counts = {"candidates": 0, "refunded": 0, "failed": 0, "deferred": 0, "demoted": 0, "released": 0}
        with self._session_factory() as session:
            for job, _payment, reason in self._find_candidates(session):
                counts["candidates"] += 1
                if not job.payment_id:
                    continue
                if self.dry_run:
                    logger.info(
                        "[DRY-RUN] Would refund stuck payment %s for job %s: %s",
                        job.payment_id,
                        job.id,
                        reason,
                    )
                    counts["refunded"] += 1
                    continue
                # #5100: a stored 'release' ruling re-drives the RELEASE, never
                # the refund — without this the sweep paid the exact side the
                # operator ruled against once the in-flight envelope dropped.
                # release_payment is idempotent (chain-side dedup adopts or
                # re-issues the envelope) and carries its own attempt cap, so
                # re-driving every sweep is safe; a ruled refund falls through
                # to the refund path the sweep was already taking.
                ruling = _operator_ruling(_payment.meta_data) if _payment.status in (DISPUTED, SETTLEMENT_FAILED) else None
                if ruling == "release":
                    counts[await self._redrive_ruled_release(session, job)] += 1
                    continue
                try:
                    refunded = await PaymentService(session).refund_payment(
                        job.client_id, job.id, job.payment_id, reason, is_admin=True
                    )
                except _OPS_ERRORS as e:
                    status_error = _find_http_status_error(e)
                    if status_error is not None and status_error.response.status_code == 425:
                        counts[await self._handle_unsealed_lock(session, job, _payment.id)] += 1
                        continue
                    counts["failed"] += 1
                    if _is_settlement_underfunded(e):
                        self._note_settlement_underfunded(session, job, _payment.id)
                    else:
                        record_stuck_escrow_refund_failure(STUCK_ESCROW_REASON_REFUND_ERROR)
                        logger.error("Stuck escrow sweep raised for job %s: %s", job.id, e)
                    continue
                if refunded:
                    outcome_key = self._apply_refunded_result(session, job, _payment.id, reason)
                    counts[outcome_key] += 1
                    if outcome_key == "refunded":
                        # #5101: a dispute ruled for the buyer carries a slash
                        # obligation — the bond burns when the refund settles,
                        # whoever drove it. The synchronous resolve path slash
                        # covers only the settle-in-one-call case; an inflight
                        # refund that seals through this sweep would otherwise
                        # never slash unless the operator ruled twice.
                        await self._fire_slash_obligation(session, job, _payment)
                else:
                    counts["failed"] += 1
                    logger.warning("Job %s stuck escrow did not settle; retrying next sweep", job.id)
            await self._fire_open_obligations(session)
        logger.debug(
            "Stuck escrow sweep complete: candidates=%s refunded=%s failed=%s",
            counts["candidates"],
            counts["refunded"],
            counts["failed"],
        )
        return counts

    def _apply_refunded_result(self, session: Any, job: Job, payment_row_id: str, reason: str) -> str:
        """Apply the row writes for a refund the service reported done.

        A refund the chain never recorded (no refund_transaction_hash) is
        downgraded to failed rather than left claiming refunded. Returns the
        counts key: "refunded" or "failed"."""
        now = datetime.now(UTC)
        payment = session.get(JobPayment, payment_row_id)
        escrow = (
            (session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment.id)).scalars().first())
            if payment
            else None
        )
        if payment and payment.status == "refunded" and payment.refund_transaction_hash:
            payment.refunded_at = now
            payment.updated_at = now
            session.add(payment)
            job.payment_status = "refunded"
            session.add(job)
            if escrow:
                escrow.is_refunded = True
                escrow.is_active = False
                escrow.refunded_at = now
                session.add(escrow)
            session.commit()
            logger.info("Refunded stuck payment %s for job %s: %s", payment.id, job.id, reason)
            return "refunded"
        if payment and payment.status == "refunded":
            logger.warning(
                "Job %s stuck escrow refund has no on-chain record; downgrading to failed",
                job.id,
            )
            payment.status = "failed"
            payment.refunded_at = None
            payment.updated_at = now
            session.add(payment)
            job.payment_status = "failed"
            session.add(job)
            if escrow:
                escrow.is_refunded = False
                escrow.is_active = False
                escrow.refunded_at = None
                session.add(escrow)
            session.commit()
            return "failed"
        logger.warning("Job %s stuck escrow did not settle; retrying next sweep", job.id)
        return "failed"

    async def _handle_unsealed_lock(self, session: Any, job: Job, payment_id: str) -> str:
        """Bound the wait on a refund the node defers with 425 "lock not sealed".

        The 425 means "not yet, retry" for a lock still in flight. The first one
        stamps the payment; inside the give-up window the refund is simply
        retried next sweep. Past the window the node is asked where the lock is,
        and the payment is demoted only when the lock is neither sealed nor in
        the mempool. An answer the sweeper cannot get keeps the payment held.
        Returns the counts key: "deferred" or "demoted".
        """
        payment = session.get(JobPayment, payment_id, populate_existing=True)
        if payment is None or payment.status not in REFUNDABLE_STATES:
            return "deferred"
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        since = _parse_utc(meta.get(META_UNSEALED_SINCE))
        if since is None:
            meta[META_UNSEALED_SINCE] = now.isoformat()
            payment.meta_data = meta
            session.add(payment)
            # sync Session (sqlmodel)
            session.commit()  # ratchet: unawaited-async
            logger.warning(
                "Refund for job %s payment %s deferred: the escrow lock is not sealed; "
                "retrying each sweep and checking the lock after %ss",
                job.id,
                payment_id,
                self.unsealed_giveup_seconds,
            )
            return "deferred"
        waited = (now - since).total_seconds()
        if waited <= self.unsealed_giveup_seconds:
            logger.debug("Refund for job %s still deferred by 425 after %.0fs", job.id, waited)
            return "deferred"
        try:
            # #4445: scope the mempool page to the lock's signer when the
            # payment recorded the buyer — the page then covers this
            # sender's pending txs, not just the mempool's first 500.
            presence, lock_hash = await self._lock_presence(job.id, sender=meta.get("buyer_address"))
        except _OPS_ERRORS as e:
            logger.warning(
                "Could not tell where the escrow lock for job %s is; keeping payment %s held: %s",
                job.id,
                payment_id,
                e,
            )
            return "deferred"
        if presence != LOCK_ABSENT:
            logger.warning(
                "Escrow lock for job %s is %s after %.0fs of 425; keeping payment %s held",
                job.id,
                presence,
                waited,
                payment_id,
            )
            return "deferred"
        if not self._demote_never_sealed(session, job, payment_id, meta, now):
            return "deferred"
        logger.warning(
            "Escrow lock %s for job %s never sealed (425 for %.0fs, absent from blocks and mempool); "
            "payment %s marked failed with no refund: nothing was locked on chain",
            lock_hash or "(unknown hash)",
            job.id,
            waited,
            payment_id,
        )
        return "demoted"

    def _note_settlement_underfunded(self, session: Any, job: Job, payment_id: str) -> None:
        """Tag, count and dedup the underfunded-settlement-wallet refusal (#2329).

        The refund still counts as a sweep failure and is retried every sweep
        -- a wallet top-up self-heals with no operator action. What changes is
        the signal: every refusal ticks the
        ``aitbc_stuck_escrow_refund_failures_total{reason="settlement_wallet_underfunded"}``
        counter, while the WARNING carrying that same stable tag repeats at
        most once per ``underfund_alert_seconds`` per payment (stamped in
        ``meta_data``, the same idiom as ``META_UNSEALED_SINCE``).
        """
        record_stuck_escrow_refund_failure(STUCK_ESCROW_REASON_UNDERFUNDED)
        payment = session.get(JobPayment, payment_id, populate_existing=True)
        now = datetime.now(UTC)
        last_alert = _parse_utc((payment.meta_data or {}).get(META_SETTLEMENT_UNDERFUNDED_AT)) if payment is not None else None
        if last_alert is not None and (now - last_alert).total_seconds() < self.underfund_alert_seconds:
            logger.debug(
                "Refund for job %s still refused: %s",
                job.id,
                STUCK_ESCROW_REASON_UNDERFUNDED,
            )
            return
        if payment is not None and payment.status in REFUNDABLE_STATES:
            meta = dict(payment.meta_data or {})
            meta[META_SETTLEMENT_UNDERFUNDED_AT] = now.isoformat()
            payment.meta_data = meta
            session.add(payment)
            # sync Session (sqlmodel)
            session.commit()  # ratchet: unawaited-async
        logger.warning(
            "%s: refund for job %s payment %s refused -- the escrow settlement wallet "
            "cannot cover the payout; top it up, the sweep retries every %ss",
            STUCK_ESCROW_REASON_UNDERFUNDED,
            job.id,
            payment_id,
            self.interval_seconds,
        )

    def _demote_never_sealed(self, session: Any, job: Job, payment_id: str, meta: dict[str, Any], now: datetime) -> bool:
        """Mark the payment failed, but only while it is still held.

        Two workers may reach the same payment in one sweep; the conditional
        update lets exactly one of them demote it and the other do nothing.
        """
        meta = dict(meta)
        meta[META_REFUND_SKIPPED] = REFUND_SKIPPED_NEVER_SEALED
        result = session.execute(
            update(JobPayment)
            .where(col(JobPayment.id) == payment_id)
            .where(col(JobPayment.status).in_(REFUNDABLE_STATES))
            .values(status="failed", meta_data=meta, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            session.rollback()
            logger.debug("Payment %s left the held states before the demotion; nothing to do", payment_id)
            return False
        job.payment_status = "failed"
        session.add(job)
        escrow = session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment_id)).scalars().first()
        if escrow:
            escrow.is_active = False
            escrow.is_refunded = False
            session.add(escrow)
        session.commit()
        return True

    async def _lock_presence(self, job_id: str, *, sender: str | None = None) -> tuple[str, str | None]:
        """Where the node holds the job's ESCROW_LOCK, and the lock hash it records.

        Returns ("sealed" | "mempool" | "absent", hash or None). Raises when
        the node cannot answer, so "could not tell" is never read as "absent".
        ``sender`` scopes the mempool page to the lock's signer (the buyer)
        when the payment carries the address — the node filters before
        slicing, so the bounded page still covers this sender's entries.
        """
        rpc_url = settings.blockchain_rpc_url.rstrip("/")
        client = AsyncAITBCHTTPClient(timeout=10.0, api_key=settings.blockchain_rpc_api_key)
        if await _lookup_chain_lock(rpc_url, client, job_id):
            return LOCK_SEALED, None
        # No chain_id: the node then reads its own chain, the one the lock was
        # submitted to; a mismatched id would filter everything out and read
        # as "absent". The route has no job filter and no tx hash per entry.
        query = f"limit={_MEMPOOL_PROBE_LIMIT}"
        if isinstance(sender, str) and sender:
            query += f"&sender={sender}"
        pending = await client.get_json(f"{rpc_url}/rpc/mempool?{query}")
        if (
            not isinstance(pending, dict)
            or pending.get("success") is False
            or pending.get("error")
            or not isinstance(pending.get("transactions"), list)
        ):
            raise RuntimeError(f"unusable mempool answer for job {job_id}")
        txs = pending["transactions"]
        # Any pending transaction naming the job keeps it held, not only the
        # lock. Presence is positive evidence and needs no window
        # completeness: a visible live entry proves itself wherever it sits.
        if any(isinstance(tx, dict) and (tx.get("payload") or {}).get("job_id") == job_id for tx in txs):
            return LOCK_IN_MEMPOOL, None
        # #4562: absence is different — it is only as strong as the window's
        # completeness, and post-eviction page length cannot prove that. The
        # node evicts sealed entries AFTER its limit slice, so a raw window
        # truncated at the cap can shrink below it post-eviction and read as
        # a complete short page — hiding a live lock exactly where a full
        # page once raised. The only completeness proof is the pre-eviction
        # metadata the node exports since #4553: raw_window_truncated=False
        # means the raw sender window fit the page. True means truncated;
        # missing/unusable means the node predates the metadata — both are
        # unknown, never absent.
        if pending.get("raw_window_truncated") is not False:
            raise RuntimeError(
                f"mempool window not proven complete for job {job_id} "
                f"(raw_window_truncated={pending.get('raw_window_truncated')!r}); cannot rule the lock out"
            )
        # The node's escrow row only names the hash for the log; it is not evidence.
        lock_hash = None
        try:
            record = await client.get_json(f"{rpc_url}/rpc/escrow/{job_id}")
            if isinstance(record, dict) and record.get("lock_tx_hash"):
                lock_hash = str(record["lock_tx_hash"])
        except _OPS_ERRORS as e:
            logger.debug("No escrow record hash for job %s: %s", job_id, e)
        return LOCK_ABSENT, lock_hash

    async def run_forever(self) -> None:
        logger.info(
            "Stuck escrow sweeper started: interval=%ss min_age=%ss disputed_min_age=%ss batch=%s dry_run=%s",
            self.interval_seconds,
            self.min_age_seconds,
            self.disputed_min_age_seconds,
            self.batch_size,
            self.dry_run,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Stuck escrow sweep failed: %s", e)
                continue
            if counts["candidates"]:
                logger.info(
                    "Stuck escrow sweep: candidates=%s refunded=%s failed=%s deferred=%s demoted=%s",
                    counts["candidates"],
                    counts["refunded"],
                    counts["failed"],
                    counts["deferred"],
                    counts["demoted"],
                )


# --- Stranded late-seal refunds (#2996, ESCROW-LATE-LOCK-STRAND-1) -------------
#
# A paid `aitbc ai submit` creates the job, then POSTs /v1/payments; the
# coordinator asks the chain node for POST /rpc/escrow/create with the
# buyer-signed ESCROW_LOCK. The create client's timeout is ~10s while the
# node can take longer, so the response is lost, the coordinator marks the
# payment ``failed`` (meta_data.escrow_error_kind in
# {"unavailable","funding_unknown","unsealed"}), and the lock seals minutes
# later — a stable terminal pair: payment failed + chain escrow locked,
# buyer funds stranded. refund_payment cannot help (it refuses non-held
# states by design), so this pass reconciles the pair directly: the chain
# point-read is the truth, meta_data only prioritises nothing.

META_STRANDED_REFUND = "escrow_stranded_refund"
META_STRANDED_REFUND_AT = "escrow_stranded_refund_at"
# Same meta key payments_escrow writes for a confirmed lock, so downstream
# readers see one field regardless of which path recorded it.
META_ESCROW_LOCK_TX_HASH = "escrow_lock_tx_hash"

STRANDED_REFUND_REASON = "escrow_lock_sealed_after_payment_failed"

# #4521: a failed payment whose chain projection 404s is NOT proof no lock
# exists — the row is written at submit time but can be lost with the create
# response or deleted by the stale-create path while the buyer-signed
# envelope (a bearer instrument submittable through the public
# /transactions/market endpoint) still sits in the mempool or even sealed.
# Terminal parking on absence is therefore never correct; instead the sweep
# probes sealed chain truth directly and backs the re-probe interval off
# geometrically while absence keeps proving clean. No row is ever parked:
# even at the backoff cap every row is re-probed daily, so a late-sealing
# lock is always found and refunded — the backoff only buys journal
# quiet, it never decides money.
META_ABSENT_PROBE_COUNT = "escrow_absent_probe_count"
META_ABSENT_LAST_PROBE_AT = "escrow_absent_last_probe_at"


def _absent_backoff_seconds(probe_count: int) -> int:
    """Re-probe delay after ``probe_count`` consecutive clean absence proofs.

    5min -> 20min -> 80min -> ~5.3h -> 24h cap (env-tunable). The count is
    monotone per row and never reset: a row that once proved absent ten
    times keeps its long interval even across restarts, because nothing
    about the row's money-safety ever depends on the probe rate.
    """
    base = _env_int("ESCROW_ABSENT_BACKOFF_BASE_SECONDS", 300)
    multiplier = _env_int("ESCROW_ABSENT_BACKOFF_MULTIPLIER", 4)
    cap = _env_int("ESCROW_ABSENT_BACKOFF_CAP_SECONDS", 86400)
    if probe_count <= 0:
        return 0
    return int(min(base * (multiplier ** (probe_count - 1)), cap))


def _absent_probe_due(payment: JobPayment, now: datetime) -> bool:
    """True when a ``failed`` row's next absence re-probe is due.

    Rows without the stamp are always due (first probe). A stamp with an
    unparseable timestamp fails open (probe rather than silence). Only
    plain ``failed`` rows back off — ``settlement_failed`` rows are active
    refund recoveries and keep the full cadence.
    """
    if payment.status != "failed":
        return True
    meta = payment.meta_data if isinstance(payment.meta_data, dict) else {}
    count = meta.get(META_ABSENT_PROBE_COUNT)
    raw_last = meta.get(META_ABSENT_LAST_PROBE_AT)
    if not isinstance(count, int) or count <= 0 or not isinstance(raw_last, str):
        return True
    last = _parse_utc(raw_last)
    if last is None:
        return True
    return (now - last).total_seconds() >= _absent_backoff_seconds(count)


# Chain escrow states/statuses where the lock is live and refunding is safe.
# Anything settled (released/refunded/expired), mid-work (job_completed,
# disputed, resolved) or unknown stays untouched — the refund endpoint's own
# state machine is the second gate, this list is the first.
_STRANDED_ESCROW_STATES = frozenset({"", "locked", "funded", "created", "job_started"})
_STRANDED_ESCROW_STATUSES = frozenset({"", "locked", "funded"})


def stranded_escrow_refund_sweeper_enabled() -> bool:
    """Whether the stranded-escrow refund pass should run. Defaults to true."""
    return os.getenv("COORDINATOR_STRANDED_ESCROW_SWEEP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


def _released_amount_is_zero(record: dict[str, Any]) -> bool:
    """True when the escrow record shows nothing was paid out to the provider."""
    raw = record.get("released_amount")
    if raw is None or raw == "":
        return True
    try:
        return Decimal(str(raw)) == 0
    except (InvalidOperation, ValueError):
        return False


def _escrow_record_is_refunded(record: dict[str, Any] | None) -> bool:
    """True when the node's escrow record shows the refund already landed.

    Used only for ``settlement_failed`` stranded recoveries (#3031): the
    local row says the refund died, the chain says it did not — the chain
    wins and the row is marked refunded with the record's hash instead of
    submitting a second refund.
    """
    if not isinstance(record, dict):
        return False
    if record.get("refund_tx_hash") or record.get("refunded_at"):
        return True
    state = str(record.get("state") or "").lower()
    status = str(record.get("status") or "").lower()
    return state == "refunded" or status == "refunded"


def _is_unreachable_stranded_refund(payment: JobPayment, job: Job) -> bool:
    """True when a ``settlement_failed`` row is a stranded recovery no other
    refund queue can see (#3031).

    The refund-hash audit requeues a dead refund to ``settlement_failed`` so
    the refund sweepers retry it — but the ordinary queue joins
    ``Job.payment_id`` and requires ``escrowed_at``, neither of which a
    stranded late-lock recovery (#2996) ever established. (The ZK escrow
    sweep cannot see these rows at all since #3079: it scans only held
    ``escrowed``/``pending_acceptance`` payments and never refunds — it only
    parks gate-failed escrows for operator review.) Such a row is only
    reachable here: this pass refunds by ``job_id``, the same key the chain
    escrow uses, so it never depends on the job's payment attachment and
    cannot displace a different payment. Rows that DO carry both linkage
    fields stay with the standard queues — one owner per row.
    """
    meta = payment.meta_data if isinstance(payment.meta_data, dict) else {}
    if not meta.get(META_STRANDED_REFUND):
        return False
    return payment.escrowed_at is None or job.payment_id != payment.id


def _fresh_row_is_candidate(fresh: JobPayment | None) -> bool:
    """Pre-POST re-read guard: the row must still be a stranded candidate.

    ``failed`` rows always qualify (the chain record is the real gate);
    ``settlement_failed`` rows qualify only while they still carry the
    stranded-recovery mark (#3031).
    """
    if fresh is None:
        return False
    if fresh.status == "failed":
        return True
    return (
        fresh.status == SETTLEMENT_FAILED
        and isinstance(fresh.meta_data, dict)
        and bool(fresh.meta_data.get(META_STRANDED_REFUND))
    )


def _escrow_record_is_stranded(record: dict[str, Any] | None) -> bool:
    """True when the node's escrow record shows a live lock a failed payment never saw.

    Stranded means: the escrow exists, is not settled either way, carries no
    refund or release leg, released nothing, and still reads locked/funded.
    A missing record (404) is NOT stranded — nothing was ever locked.
    """
    if not isinstance(record, dict):
        return False
    if _escrow_record_is_settled(record):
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


# JobPayment statuses after which no attempt can still own a live escrow.
# Anything else — pending, escrowed, held, disputed, settlement states, or a
# status this build does not know — counts as live, so an unrecognised row
# can only ever make the sweep skip, never refund underneath it (#4210).
_TERMINAL_PAYMENT_STATUSES = frozenset({"failed", "refunded", "released", "completed", "skipped"})


def _job_has_live_payment(session: Any, payment: JobPayment) -> bool:
    """True when another payment row on this job is still live.

    The chain escrow is keyed by ``job_id``, not payment id: a retry's live
    payment can own the lock an older ``failed`` row would otherwise refund
    (#4210). Only terminal sibling rows may coexist with a stranded
    candidate.
    """
    stmt = (
        select(JobPayment.id)
        .where(col(JobPayment.job_id) == payment.job_id)
        .where(col(JobPayment.id) != payment.id)
        .where(~col(JobPayment.status).in_(_TERMINAL_PAYMENT_STATUSES))
        .limit(1)
    )
    return session.execute(stmt).first() is not None


def _escrow_record_belongs_to_payment(record: dict[str, Any] | None, payment: JobPayment) -> bool:
    """True when the chain escrow record can be the lock this payment created.

    Positive-mismatch only (#4210): fields the payment never recorded — the
    stranded case (#2996) is exactly a payment that failed before it saw its
    lock — or fields the record does not expose cannot disprove ownership.
    A recorded lock hash that differs, a different buyer, or a different
    locked amount proves the live escrow belongs to another attempt.
    """
    if not isinstance(record, dict):
        return False
    meta = payment.meta_data if isinstance(payment.meta_data, dict) else {}

    recorded_lock = meta.get(META_ESCROW_LOCK_TX_HASH)
    record_lock = record.get("lock_tx_hash")
    if recorded_lock and record_lock and str(recorded_lock) != str(record_lock):
        return False

    buyer = meta.get("buyer_address")
    record_buyer = record.get("buyer")
    if buyer and record_buyer and not same_address(str(buyer), str(record_buyer)):
        return False

    record_amount = record.get("amount")
    if record_amount is not None and payment.amount is not None:
        try:
            if Decimal(str(record_amount)) != Decimal(str(payment.amount)):
                return False
        except (InvalidOperation, ValueError):
            pass
    return True


class StrandedEscrowRefundSweeper:
    """Refund ``failed`` token payments whose escrow lock sealed after the failure (#2996).

    Only touches payments already terminally ``failed`` — held payments
    (escrowed/pending_acceptance/disputed/settlement_failed) belong to
    :class:`StuckEscrowSweeper`, and refund_payment's state guard is
    deliberately not bypassed: this pass posts the chain refund itself and
    then CAS-marks the row, which is safe precisely because the payment is
    already failed (no release path can still claim it).

    It also owns the *whole* lifecycle of a recovery it marked (#3031): when
    the refund-hash audit proves the submitted refund died and requeues the
    row to ``settlement_failed``, the ordinary refund queue cannot see it —
    it joins ``Job.payment_id`` and requires ``escrowed_at``, which a
    late-lock recovery never established (the ZK escrow sweep never refunds
    and never scans ``settlement_failed`` rows either, #3079). Those
    ``settlement_failed`` rows are re-picked here (still keyed by
    ``job_id``, still chain-verified) as long as the standard queues cannot
    reach them.
    """

    def __init__(
        self,
        interval_seconds: int | None = None,
        grace_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_STRANDED_ESCROW_SWEEP_INTERVAL_SECONDS", 300)
        # Grace so a payment whose escrow create is still legitimately in
        # flight is not refunded underneath the recovery path.
        self.grace_seconds = grace_seconds or _env_int("ESCROW_STRAND_GRACE_SECONDS", 900)
        self.batch_size = batch_size or _env_int("COORDINATOR_STRANDED_ESCROW_SWEEP_BATCH_SIZE", 25)
        self.dry_run = os.getenv("COORDINATOR_STRANDED_ESCROW_SWEEP_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _find_candidates(self, session: Any) -> list[tuple[JobPayment, Job]]:
        """Failed aitbc_token payments older than the grace period, joined to their job.

        Every failed token payment is a candidate regardless of
        meta_data.escrow_error_kind — the chain point-read decides whether a
        lock actually landed. ``settlement_failed`` rows join the scan too,
        but only stranded recoveries the standard refund queues cannot reach
        (#3031): the refund-hash audit returns a dead refund to
        ``settlement_failed``, and a recovered payment was never stamped
        ``escrowed_at`` while ``job.payment_id`` may point at a newer
        payment, so the stuck-escrow and ZK sweepers would never see it.
        Pages with OFFSET until a short page, same as the sibling sweeper,
        because the age filter runs in Python (stored timestamps come back
        naive on SQLite).
        """
        stmt = (
            select(JobPayment, Job)
            .join(Job, col(Job.id) == col(JobPayment.job_id))
            .where(col(JobPayment.status).in_(("failed", SETTLEMENT_FAILED)))
            .where(col(JobPayment.payment_method) == "aitbc_token")
            .where(col(JobPayment.job_id).is_not(None))
            .order_by(col(JobPayment.id))
        )
        rows = []
        offset = 0
        while True:
            page = list(session.execute(stmt.offset(offset).limit(self.batch_size)).all())
            rows.extend(page)
            if len(page) < self.batch_size:
                break
            offset += self.batch_size

        cutoff = datetime.now(UTC) - timedelta(seconds=self.grace_seconds)
        out = []
        for payment, job in rows:
            updated_at = _to_utc(payment.updated_at)
            # An unknown age cannot prove the grace period elapsed; leave it.
            if updated_at is None or updated_at >= cutoff:
                continue
            if payment.status == SETTLEMENT_FAILED and not _is_unreachable_stranded_refund(payment, job):
                continue
            if not _absent_probe_due(payment, datetime.now(UTC)):
                continue
            out.append((payment, job))
        return out

    def _settlement_headers(self) -> dict[str, str]:
        """X-Settlement-Key for the chain's escrow refund route (#1917)."""
        key = settings.blockchain_rpc_settlement_api_key
        return {"X-Settlement-Key": key} if key else {}

    async def _submit_stranded_refund(self, client: AsyncAITBCHTTPClient, rpc_url: str, job_id: str) -> dict[str, Any]:
        """POST the on-chain refund; returns the node's response dict."""
        return await client.post(
            f"{rpc_url}/rpc/escrow/{job_id}/refund",
            json={"reason": STRANDED_REFUND_REASON},
            headers=self._settlement_headers(),
            # Lets the client's retry policy re-drive an ambiguous post-send
            # failure; the node dedups refunds per job_id regardless.
            idempotency_key=f"stranded-escrow-refund-{job_id}",
        )

    def _mark_stranded_refunded(
        self,
        session: Any,
        payment: JobPayment,
        job: Job,
        refund_tx_hash: str | None,
        record: dict[str, Any] | None,
    ) -> bool:
        """CAS the failed row to refunded; False when another worker already moved it.

        The ``status IN ('failed', 'settlement_failed')`` predicate is the
        multi-worker guard: two sweepers can both read the stranded record
        and both POST (the chain refund is idempotent per job_id), but only
        one wins this write. ``settlement_failed`` is the refund-hash audit's
        requeue state for a stranded recovery whose submitted refund died
        (#3031) — this pass owns re-refunding it.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data) if isinstance(payment.meta_data, dict) else {}
        meta[META_STRANDED_REFUND] = True
        meta[META_STRANDED_REFUND_AT] = now.isoformat()
        lock_tx_hash = record.get("lock_tx_hash") if isinstance(record, dict) else None
        if lock_tx_hash:
            meta[META_ESCROW_LOCK_TX_HASH] = str(lock_tx_hash)
        result = session.execute(
            update(JobPayment)
            .where(col(JobPayment.id) == payment.id)
            .where(col(JobPayment.status).in_(("failed", SETTLEMENT_FAILED)))
            .values(
                status="refunded",
                refunded_at=now,
                updated_at=now,
                refund_transaction_hash=refund_tx_hash,
                meta_data=meta,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            session.rollback()
            logger.debug(
                "Payment %s left 'failed'/'settlement_failed' before the stranded-refund mark; nothing to do", payment.id
            )
            return False
        # Mirror the status onto the job only when the job is actually
        # attached to this payment — a displaced recovery must not overwrite
        # a different payment's denormalized status (#3031).
        if job.payment_id in (None, payment.id):
            job.payment_status = "refunded"
            session.add(job)
        escrow = session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment.id)).scalars().first()
        if escrow:
            escrow.is_refunded = True
            escrow.is_active = False
            escrow.refunded_at = now
            session.add(escrow)
        session.commit()
        logger.info(
            "Refunded stranded payment %s for job %s: the escrow lock sealed after the payment failed",
            payment.id,
            payment.job_id,
        )
        return True

    def _handle_settled_record(self, session: Any, payment: JobPayment, job: Job, record: Any) -> str:
        """Outcome when the chain record shows no live stranded lock.

        For a ``settlement_failed`` stranded recovery (#3031) a record that
        already shows the refund landed means the audit's "dead" verdict was
        wrong — a rebroadcast can seal late — so the chain truth is adopted
        instead of submitting a second refund. Everything else is skipped.
        Returns the counts key.
        """
        if payment.status in ("failed", SETTLEMENT_FAILED) and _escrow_record_is_refunded(record):
            # Chain truth: the refund already paid the buyer back, whoever
            # drove it. For ``settlement_failed`` the audit's "dead" verdict
            # was wrong (a rebroadcast can seal late); for a plain ``failed``
            # row an earlier in-flight leg sealed between passes (#5102).
            # Either way the row must record reality — refunded, with the hash.
            refund_tx_hash = record.get("refund_tx_hash") if isinstance(record, dict) else None
            if self._mark_stranded_refunded(session, payment, job, refund_tx_hash, record):
                return "refunded"
        return "skipped"

    async def _submit_and_mark(
        self,
        session: Any,
        client: AsyncAITBCHTTPClient,
        rpc_url: str,
        payment: JobPayment,
        job: Job,
        record: dict[str, Any] | None,
    ) -> str:
        """Re-read, POST the idempotent refund and CAS-mark; returns the counts key."""
        # Re-read before the POST: another worker may have settled the row
        # since the candidate scan. The CAS below remains the hard guarantee
        # for the write.
        fresh = session.get(JobPayment, payment.id, populate_existing=True)
        if not _fresh_row_is_candidate(fresh):
            return "skipped"
        try:
            refund_data = await self._submit_stranded_refund(client, rpc_url, payment.job_id)
        except _OPS_ERRORS as e:
            status_error = _find_http_status_error(e)
            if status_error is not None and status_error.response.status_code == 425:
                # Same "lock not yet sealed" deferral the held-state sweeper
                # handles: retry next pass, do not mark.
                return "deferred"
            logger.error("Stranded-escrow refund failed for job %s: %s", payment.job_id, e)
            return "failed"
        if _chain_settlement_inflight(refund_data):
            # Admitted-but-unsealed (#4861): the envelope is in flight exactly
            # once — with 60 s blocks this is the usual first answer, not a
            # refusal. Nothing is marked; the next pass's chain read adopts
            # the seal with its hash (#5102).
            logger.info("Stranded-escrow refund for job %s in flight; the chain read adopts the seal", payment.job_id)
            return "deferred"
        if not isinstance(refund_data, dict) or refund_data.get("success") is not True:
            logger.error("Stranded-escrow refund refused for job %s: %s", payment.job_id, refund_data)
            return "failed"
        refund_tx_hash = refund_data.get("refund_tx_hash") or refund_data.get("transaction_hash")
        return "refunded" if self._mark_stranded_refunded(session, payment, job, refund_tx_hash, record) else "skipped"

    async def _reconcile_candidate(
        self,
        session: Any,
        client: AsyncAITBCHTTPClient,
        rpc_url: str,
        payment: JobPayment,
        job: Job,
        counts: dict[str, int],
    ) -> None:
        """One candidate: verify the chain record, then refund, adopt or skip."""
        # The escrow is keyed by job_id: a live sibling payment (a funded
        # retry) may own the lock this failed row would otherwise refund
        # (#4210). Checked before the chain read so the skip costs no RPC.
        if _job_has_live_payment(session, payment):
            counts["skipped"] += 1
            logger.info(
                "Stranded-escrow sweep skipping payment %s for job %s: a live sibling payment may own the escrow",
                payment.id,
                payment.job_id,
            )
            return
        try:
            record = await _lookup_escrow_record(rpc_url, client, payment.job_id)
        except _OPS_ERRORS as e:
            counts["failed"] += 1
            logger.warning(
                "Stranded-escrow sweep could not read the escrow record for job %s: %s",
                payment.job_id,
                e,
            )
            return
        if not _escrow_record_is_stranded(record):
            if record is None:
                counts[await self._reconcile_absent_projection(session, client, rpc_url, payment, job)] += 1
            else:
                counts[self._handle_settled_record(session, payment, job, record)] += 1
            return
        if not _escrow_record_belongs_to_payment(record, payment):
            counts["skipped"] += 1
            logger.info(
                "Stranded-escrow sweep skipping payment %s for job %s: the escrow record does not match this attempt",
                payment.id,
                payment.job_id,
            )
            return
        counts["stranded"] += 1
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would refund stranded payment %s for job %s",
                payment.id,
                payment.job_id,
            )
            counts["refunded"] += 1
            return
        counts[await self._submit_and_mark(session, client, rpc_url, payment, job, record)] += 1

    _SEALED_TX_PAGE_LIMIT = 500  # endpoint clamp is [1, 500]
    _SEALED_TX_MAX_PAGES = 10  # 5000 rows for one job_id is already absurd

    async def _fetch_tx_page(
        self,
        client: AsyncAITBCHTTPClient,
        rpc_url: str,
        job_id: str,
        before_id: int | None,
    ) -> list[Any] | None:
        """One page of the job's ESCROW_LOCK rows, or None on any ambiguity."""
        url = f"{rpc_url}/rpc/transactions?transaction_type=ESCROW_LOCK&job_id={job_id}&limit={self._SEALED_TX_PAGE_LIMIT}"
        if before_id is not None:
            url += f"&before_id={before_id}"
        try:
            # /rpc/transactions returns a JSON array, so it must go through
            # the union-returning accessor: client.get() is object-only and
            # raises TypeError on arrays (#4521 respin 3 — every real probe
            # deferred forever before this fix).
            rows: Any = await client.get_json(url)
        except _OPS_ERRORS as e:
            logger.warning("Sealed-lock probe failed for job %s: %s", job_id, e)
            return None
        return rows if isinstance(rows, list) else None

    @staticmethod
    def _classify_tx_page(rows: list[Any]) -> tuple[bool, int | None] | None:
        """``(found, min_transaction_id)`` for one page; None on a malformed row.

        Only a row with a sealing height AND ``status='confirmed'`` is
        lock truth (#4521 respin 2): rejected artifacts persist with
        ``block_height=NULL``/``status='rejected'`` and a sealed-but-failed
        apply has a height but no lock.
        """
        found = False
        min_id: int | None = None
        for row in rows:
            if not isinstance(row, dict):
                return None
            tid = row.get("transaction_id")
            if isinstance(tid, int) and not isinstance(tid, bool):
                min_id = tid if min_id is None else min(min_id, tid)
            if row.get("block_height") is not None and row.get("status") == "confirmed":
                found = True
        return found, min_id

    async def _probe_sealed_lock(self, client: AsyncAITBCHTTPClient, rpc_url: str, job_id: str) -> str:
        """Direct sealed-chain-truth probe: is any ESCROW_LOCK for ``job_id`` sealed?

        Returns ``"found"``, ``"absent"`` or ``"unknown"``. This is the
        probe the escrow projection cannot give (#4521): the projection row
        is written at submit time and can be lost with a create response or
        deleted by the stale-create path while the lock lives on-chain.

        List presence is NOT truth (#4521 respin 2): the transaction table
        also persists rejected proposal artifacts — same type, same job
        binding, ``block_height=NULL``, ``status='rejected'`` — and a
        newest-first page can crowd an older confirmed lock out. So the
        probe walks the job's rows with the ``before_id`` cursor until the
        job's history is exhausted, and only a row with a sealing height
        AND ``status='confirmed'`` counts as found. Absence is claimed only
        after a complete enumeration; anything ambiguous — transport error,
        non-list page, malformed row, page cap — is ``unknown`` and defers,
        never reads as absent.
        """
        before_id: int | None = None
        for _page in range(self._SEALED_TX_MAX_PAGES):
            page = await self._fetch_tx_page(client, rpc_url, job_id, before_id)
            if page is None:
                return "unknown"
            verdict = self._classify_tx_page(page)
            if verdict is None:
                return "unknown"
            found, min_id = verdict
            if found:
                return "found"
            if len(page) < self._SEALED_TX_PAGE_LIMIT:
                return "absent"
            if min_id is None:
                return "unknown"
            before_id = min_id
        return "unknown"

    def _has_relay_envelope(self, session: Any, job_id: str) -> bool:
        """True when the escrow relay holds an envelope for this job (#4521).

        A relay row means a buyer-signed lock can still be resubmitted
        through a path the coordinator itself operates — the closest thing
        to a live resubmission channel there is. While one exists the row
        keeps the full probe cadence; the backoff is a noise optimisation,
        never worth delaying the refund a live envelope is owed.
        """
        try:
            row = session.execute(select(EscrowRelay.id).where(col(EscrowRelay.job_id) == job_id).limit(1)).first()
        except SQLAlchemyError as e:
            # Schema drift or a broken session must never crash the sweep —
            # fail open (treat as a live envelope: no backoff) and free the
            # session so the rest of the pass can still use it.
            logger.warning("Escrow-relay veto check failed for job %s, failing open: %s", job_id, e)
            session.rollback()
            return True
        return row is not None

    def _stamp_absent_probe(self, session: Any, payment: JobPayment) -> bool:
        """Record one more clean absence proof; False when the row moved on.

        The status predicate is the multi-worker guard — a row that left
        ``failed`` since the scan must not accrue backoff it no longer
        needs. Losing the write race is harmless either way: the worst
        outcome is one extra probe next cycle, never a missed refund.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data) if isinstance(payment.meta_data, dict) else {}
        count = meta.get(META_ABSENT_PROBE_COUNT)
        meta[META_ABSENT_PROBE_COUNT] = (count if isinstance(count, int) else 0) + 1
        meta[META_ABSENT_LAST_PROBE_AT] = now.isoformat()
        result = session.execute(
            update(JobPayment)
            .where(col(JobPayment.id) == payment.id)
            .where(col(JobPayment.status) == "failed")
            .values(meta_data=meta, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            session.rollback()
            return False
        session.commit()
        payment.meta_data = meta
        return True

    def _clear_absent_stamp(self, session: Any, payment: JobPayment) -> None:
        """Drop the absence backoff stamp once chain truth says a lock exists.

        Called on probe-found BEFORE the refund attempt so that a
        transient refund failure retries at full cadence next cycle
        instead of sitting out the remaining backoff (#4521 respin 2).
        Losing the race is harmless: the row is about to be refunded or
        retried either way.
        """
        meta = dict(payment.meta_data) if isinstance(payment.meta_data, dict) else {}
        if META_ABSENT_PROBE_COUNT not in meta and META_ABSENT_LAST_PROBE_AT not in meta:
            return
        meta.pop(META_ABSENT_PROBE_COUNT, None)
        meta.pop(META_ABSENT_LAST_PROBE_AT, None)
        result = session.execute(
            update(JobPayment)
            .where(col(JobPayment.id) == payment.id)
            .where(col(JobPayment.status) == "failed")
            # Deliberately NOT bumping updated_at: the grace window keys off
            # it, and a found-lock row that owes a refund must retry next
            # sweep, not re-enter the 15-minute grace quarantine.
            .values(meta_data=meta)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            session.rollback()
            return
        session.commit()
        payment.meta_data = meta

    async def _reconcile_absent_projection(
        self,
        session: Any,
        client: AsyncAITBCHTTPClient,
        rpc_url: str,
        payment: JobPayment,
        job: Job,
    ) -> str:
        """Handle a candidate whose escrow projection 404s (#4521).

        Order matters: probe the sealed chain truth FIRST. A sealed lock
        with no projection is exactly the req-4 shape — the buyer's money
        is locked for a job that never ran, so the refund is submitted
        immediately (the chain refund route reconstructs the row+contract
        from the on-chain lock itself). Only when the sealed truth is
        clean does the backoff advance, and never while a relay envelope
        lives. Nothing is ever parked: the backoff caps at a day, so even
        a row misclassified by every layer above is still re-probed.
        """
        probe = await self._probe_sealed_lock(client, rpc_url, payment.job_id)
        if probe == "unknown":
            return "deferred"
        if probe == "found":
            # Cadence semantics (#4521 respin 2): a found lock means this row
            # may owe money NOW — clear any absence backoff before the refund
            # attempt so a transient refund failure retries next cycle at
            # full cadence rather than sleeping out the remaining interval.
            self._clear_absent_stamp(session, payment)
            logger.info(
                "Stranded-escrow sweep: projection absent but a sealed ESCROW_LOCK exists for job %s — refunding against chain truth",
                payment.job_id,
            )
            return await self._submit_and_mark(session, client, rpc_url, payment, job, None)
        if payment.status == "failed" and not self._has_relay_envelope(session, payment.job_id):
            self._stamp_absent_probe(session, payment)
            return "absent"
        return "skipped"

    async def run_once(self) -> dict[str, int]:
        """One reconciliation pass. Returns counts for logging and tests."""
        counts = {"candidates": 0, "stranded": 0, "refunded": 0, "failed": 0, "deferred": 0, "skipped": 0, "absent": 0}
        rpc_url = settings.blockchain_rpc_url.rstrip("/")
        client = AsyncAITBCHTTPClient(timeout=10.0, api_key=settings.blockchain_rpc_api_key)
        with self._session_factory() as session:
            for payment, job in self._find_candidates(session):
                counts["candidates"] += 1
                await self._reconcile_candidate(session, client, rpc_url, payment, job, counts)
        logger.debug(
            "Stranded escrow sweep complete: candidates=%s stranded=%s refunded=%s failed=%s deferred=%s skipped=%s absent=%s",
            counts["candidates"],
            counts["stranded"],
            counts["refunded"],
            counts["failed"],
            counts["deferred"],
            counts["skipped"],
            counts["absent"],
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Stranded escrow refund sweeper started: interval=%ss grace=%ss batch=%s dry_run=%s",
            self.interval_seconds,
            self.grace_seconds,
            self.batch_size,
            self.dry_run,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Stranded escrow sweep failed: %s", e)
                continue
            if counts["candidates"]:
                logger.info(
                    "Stranded escrow sweep: candidates=%s stranded=%s refunded=%s failed=%s deferred=%s skipped=%s absent=%s",
                    counts["candidates"],
                    counts["stranded"],
                    counts["refunded"],
                    counts["failed"],
                    counts["deferred"],
                    counts["skipped"],
                    counts["absent"],
                )
