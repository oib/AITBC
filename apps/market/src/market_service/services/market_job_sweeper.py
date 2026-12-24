"""Generic market job payment sweeper (v0.25.7 first-class IPFS).

Handles escrow release and refund for MarketJob / MarketJobPayment
records.  Keeps the market service self-contained and does not rely on the
coordinator's StuckEscrowSweeper.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy import and_, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market import BlockchainRPCClient, OfferFSM, OfferStatus
from aitbc.utils.tx_status import tx_sealed_for_money
from aitbc.utils.units import ait_to_units

from ..config import settings
from ..domain.market import Bid, MarketJob, MarketJobPayment, MarketOffer
from ..domain.offer_status import spellings_of, to_offer_status
from ..storage import get_session_context
from .market_job_phantom import phantom_lock_check
from .market_job_verdict_mirror import (
    _ESCROW_HELD_PAYMENT,
    META_SETTLE_DEFERRAL_FIRST_AT,
    VerdictMirrorMixin,
    _settleable_job_clause,
)
from .market_service.billing import PAYLOAD_BILLING_KEY
from .escrow_lifecycle import (
    BID_ESCROW_EXPIRY_TERMINAL_STATES,
    BID_ESCROW_REFUNDED,
    BID_ESCROW_RELEASED,
    BID_ESCROW_UNFUNDED_EXPIRED,
    ESCROW_CHAIN_FUNDED,
    ESCROW_CHAIN_REFUNDED,
    ESCROW_CHAIN_RELEASED,
    ESCROW_CHAIN_UNKNOWN,
    ESCROW_CHAIN_UNFUNDED,
    bid_escrow_chain_state,
    escrow_release_billed_units,
    sealed_escrow_txs_for_job,
)
from .market_service.shared import (
    direct_lock_ownership_proven,
    active_rental_token_covers,
    alias_lock_binds_market_job,
    escrow_addresses_match,
    escrow_key_claimed_by_job,
    locked_escrow_matches,
    offer_provider_address,
    resolve_escrow_key,
)

logger = get_logger(__name__)

# A 'not yet' settlement answer (404, {success:false}, or any raised error)
# defers a job's escrow only this long before one confirming read decides
# its fate. Six hours mirrors the coordinator's 425-deferral bound: far
# above follower lag and any restart window, bounded churn instead of
# either instant-terminal or forever-silent.
DEFAULT_SETTLE_DEFERRAL_MAX_SECONDS = 6 * 3600


def _release_not_yet_outcome(result: dict[str, Any] | None) -> str:
    """The deferral reason for a falsy release answer — accurately (#4491)."""
    # #4491: an inflight answer is not a rollback — the leg is admitted
    # and sealing; the deferral re-drives and dedup adopts the same hash.
    if result is not None and result.get("inflight"):
        return f"release leg in flight, sealing ({result.get('tx_hash')})"
    if result is None:
        return "no escrow row on the queried node (404)"
    return f"rolled back by the node, retryable ({result.get('message')})"


# HTTP statuses the escrow settle routes return for a *deterministic*
# refusal — the node understood the request and said no on escrow state or
# terms (already released/refunded, a non-settleable final state, a
# protected-asset/scale mismatch, a v2-era lock, malformed amount). Unlike
# 425 'lock not sealed', 5xx, timeouts and transport errors these answers
# cannot become true by waiting, so the sweep confirms with one escrow
# read immediately instead of burning the whole deferral bound retrying a
# fixed answer (#3030). Other 4xx (auth, busy) stay on the transient path.
_DETERMINISTIC_SETTLE_REFUSAL_STATUSES = frozenset({400, 409, 422})


def _release_due_clause(release_cutoff: datetime):
    """Release eligibility for COMPLETED rows.

    Ordinary completions keep the historical expiry-plus-grace rule. A
    provider-final metered billing report is itself the completion signal
    and carries the actual usage input, so holding that escrow until the
    hire expiry window serves no dispute or pricing purpose (#4598).
    """
    final_attested_billing = col(MarketJob.payload)[(PAYLOAD_BILLING_KEY, "final")].as_boolean()
    # #5259: a stored provider ruling is itself due — the expiry-plus-grace
    # window exists so a buyer can still dispute before the money moves, and
    # once a dispute was opened and adjudicated that protection is spent.
    # Without this a ruled-then-cancelled job (expires_at still in the
    # future) holds the adjudicated escrow until the original hire expiry —
    # the money as held, exactly as the audit reads it.
    ruled_provider = col(MarketJob.receipt)["_dispute_resolution"].as_string() == "provider"
    return or_(
        col(MarketJob.expires_at).is_(None),
        col(MarketJob.expires_at) < release_cutoff,
        final_attested_billing,
        ruled_provider,
    )


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def _default_session_factory() -> AbstractAsyncContextManager[AsyncSession]:
    return get_session_context()


# Job states where a still-pending payment has no live path left: the job
# is done, so the only remaining hope is a late escrow lock — probed under
# the same bounded deferral as settlement, then expired (#2442). QUEUED/
# RUNNING are absent on purpose: their escrow may still legitimately seal.
_TERMINAL_JOB_STATES = frozenset({"COMPLETED", "FAILED", "CANCELED", "EXPIRED"})


class _JobCasLost(Exception):
    """Internal sentinel: the job CAS lost its race inside a savepoint —
    raising rolls the savepoint back so a payment flip that preceded it
    cannot persist (#1825)."""


class MarketJobSweeper(VerdictMirrorMixin):
    """Release or refund escrow for market jobs based on state and age."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        batch_size: int | None = None,
        min_age_seconds: int | None = None,
        refund_grace_seconds: int | None = None,
        settle_max_seconds: int | None = None,
        operator_escalation_seconds: int | None = None,
        rpc_client: BlockchainRPCClient | None = None,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
    ) -> None:
        self.settle_max_seconds = settle_max_seconds or _env_int(
            "MARKET_JOB_SWEEP_SETTLE_MAX_SECONDS", DEFAULT_SETTLE_DEFERRAL_MAX_SECONDS
        )
        # #5150: how long an inconclusive lock lookup may defer before the
        # row escalates to the operator (surfaced once, probing stopped).
        # Default 4x the proof bound — long enough that a genuinely slow
        # chain never escalates falsely, short enough that a broken lookup
        # cannot spin for days.
        self.operator_escalation_seconds = operator_escalation_seconds or _env_int(
            "MARKET_JOB_SWEEP_OPERATOR_ESCALATION_SECONDS", 4 * self.settle_max_seconds
        )
        self.interval_seconds = interval_seconds or _env_int("MARKET_JOB_SWEEP_INTERVAL_SECONDS", 300)
        self.batch_size = batch_size or _env_int("MARKET_JOB_SWEEP_BATCH_SIZE", 50)
        # Give normal cancel/fail/expire handlers time to settle on their own.
        self.min_age_seconds = min_age_seconds or _env_int("MARKET_JOB_SWEEP_MIN_AGE_SECONDS", 60)
        # Extra grace after expires_at before releasing to the provider.
        self.refund_grace_seconds = refund_grace_seconds or _env_int("MARKET_JOB_SWEEP_GRACE_SECONDS", 60)
        self._rpc_client = rpc_client or BlockchainRPCClient(
            rpc_url=settings.blockchain_rpc_url,
            api_key=settings.blockchain_rpc_api_key,
            settlement_api_key=settings.blockchain_rpc_settlement_api_key,
        )
        self._session_factory = session_factory or _default_session_factory
        # In-memory keyset cursor for the stale-bid scan. Correctness never
        # depends on it (offer protection is batch-independent), but rotating
        # the cursor prevents permanent funded/unknown rows at the head of the
        # queue from starving every later expiry probe.
        self._expiry_scan_cursor: tuple[datetime, str] | None = None
        # Same rotation for the verdict-adoption scan (#4558 r3): correct
        # non-terminal rows (escrow present, still active) never leave the
        # scan set, so an unordered head-limited batch re-reads the same
        # rows every sweep and a terminalizable phantom behind them is never
        # even observed. The cursor drains the scan set across sweeps.
        self._verdict_scan_cursor: str | None = None
        # #5076: the pending/expired scan needs the same rotation — expired
        # rows never leave the scan set on their own (a genuinely absent
        # escrow probes forever), so an unordered head-limited batch would
        # starve every row behind the first batch_size permanent ones.
        self._unheld_scan_cursor: str | None = None
        self._task: asyncio.Task[Any] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """Start the background sweep loop."""
        if self._task is not None and not self._task.done():
            logger.warning("MarketJobSweeper is already running")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())
        logger.info(
            "MarketJobSweeper started (interval=%ss, batch=%s)",
            self.interval_seconds,
            self.batch_size,
        )

    async def stop(self) -> None:
        """Stop the background sweep loop."""
        self._stop_event.set()  # ratchet: unawaited-async
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            self._task = None
        logger.info("MarketJobSweeper stopped")

    async def _run(self) -> None:
        """Main loop; runs until stop() is called."""
        while not self._stop_event.is_set():
            try:
                await self.sweep_once()
            except Exception:
                logger.exception("MarketJobSweeper iteration failed")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=float(self.interval_seconds),
                )
            except asyncio.TimeoutError:
                pass

    async def sweep_once(self) -> dict[str, int]:
        """Run one sweep and return counts."""
        counts = {
            "released": 0,
            "refunded": 0,
            "failed": 0,
            "offers_expired": 0,
            "disputed_frozen": 0,
            "adopted": 0,
            "verdicts_adopted": 0,
        }

        async with self._session_factory() as session:
            now = datetime.now(UTC)
            now_naive = now.replace(tzinfo=None)

            await self._expire_stale_jobs(session, now_naive)
            await self._expire_stale_reservations(session, now_naive)
            counts["offers_expired"] = await self._expire_stale_offers(session, now_naive)
            adopted, unheld_verdicts = await self._adopt_locked_pending_payments(session, now_naive)
            counts["adopted"] = adopted
            counts["verdicts_adopted"] += unheld_verdicts
            counts["verdicts_adopted"] += await self._adopt_chain_verdicts(session, now_naive)

            # #1783: an open dispute freezes settlement — count them loudly
            # each sweep so a frozen escrow is never silent.
            open_disputes = (
                await session.execute(
                    select(func.count())
                    .select_from(MarketJob)
                    .where(col(MarketJob.disputed_at).is_not(None), col(MarketJob.dispute_cleared_at).is_(None))
                )
            ).scalar() or 0
            if open_disputes:
                logger.warning("MarketJobSweeper: %s job(s) under dispute freeze — settlement skipped", open_disputes)
                counts["disputed_frozen"] = int(open_disputes)

            # 1. Release: jobs that completed and are past the grace period.
            # EXPIRED is deliberately absent: expiry only ever lands on
            # QUEUED/RUNNING (unfinished) jobs, whose escrow belongs to the
            # buyer — the refund pass below handles them. Releasing here
            # would pay the provider for work never done (#v10 item 13).
            # expires_at/updated_at are naive-UTC columns (domain
            # default_factory strips tzinfo); bind naive cutoffs so the
            # comparisons do not depend on dialect-specific tz coercion of
            # an aware datetime (#1575).
            release_cutoff = (now - timedelta(seconds=self.refund_grace_seconds)).replace(tzinfo=None)

            # #5176: a stored provider ruling overrides the COMPLETED-only
            # shape — the operator's adjudication is itself the delivery
            # evidence the expiry/cancel heuristic assumes missing, so a
            # ruled job releases even from EXPIRED/CANCELED. The expiry and
            # cancel paths leave the payment escrowed exactly for this pass.
            ruled_provider_clause = col(MarketJob.receipt)["_dispute_resolution"].as_string() == "provider"
            release_stmt = (
                select(MarketJob, MarketJobPayment)
                .join(MarketJobPayment, col(MarketJob.payment_id) == MarketJobPayment.id)
                .where(col(MarketJobPayment.status) == "escrowed")
                .where(col(MarketJobPayment.escrowed_at).is_not(None))
                .where(_settleable_job_clause())
                .where(or_(col(MarketJob.state).in_({"COMPLETED"}), ruled_provider_clause))
                .where(_release_due_clause(release_cutoff))
                .limit(self.batch_size)
            )
            release_result = await session.execute(release_stmt)
            for job, payment in release_result.all():
                if payment is None:
                    continue
                try:
                    released = await self._release_payment(session, job, payment)
                    if released:
                        counts["released"] += 1
                    else:
                        counts["failed"] += 1
                except Exception:
                    logger.exception("Failed to release payment for job %s", job.id)
                    counts["failed"] += 1

            # 2. Refund: failed/canceled jobs or payments already marked refund_pending.
            min_age = (now - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)

            refund_stmt = (
                select(MarketJob, MarketJobPayment)
                .join(MarketJobPayment, col(MarketJob.payment_id) == MarketJobPayment.id)
                .where(col(MarketJobPayment.status).in_({"escrowed", "refund_pending"}))
                .where(col(MarketJobPayment.escrowed_at).is_not(None))
                .where(_settleable_job_clause())
                # EXPIRED joins FAILED/CANCELED: an expired job is unfinished
                # by definition, so its escrowed payment refunds the buyer
                # even when the expire path missed the refund_pending flip
                # (e.g. the access-token lazy expiry).
                .where(
                    (col(MarketJob.state).in_({"FAILED", "CANCELED", "EXPIRED"}))
                    | (col(MarketJobPayment.status) == "refund_pending")
                )
                .where(col(MarketJob.updated_at) < min_age)
                .limit(self.batch_size)
            )
            refund_result = await session.execute(refund_stmt)
            for job, payment in refund_result.all():
                await self._settle_refund_row(session, job, payment, counts)

            await session.commit()

        logger.info(
            "MarketJobSweeper finished: released=%s, refunded=%s, failed=%s",
            counts["released"],
            counts["refunded"],
            counts["failed"],
        )
        return counts

    async def _settle_refund_row(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment | None,
        counts: dict[str, int],
    ) -> None:
        """Refund one swept row, honouring the rental-token coverage rule."""
        if payment is None:
            return
        # #2348: an EXPIRED ipfs job covered by an active rental
        # token belongs to the IpfsRentalSweeper — it releases the
        # escrow to the provider at token expiry. Refunding here
        # would pay the buyer for a completed rental and race the
        # token rail's release. FAILED/CANCELED and explicit
        # refund_pending rows (cancel/dispute) still refund.
        if job.state == "EXPIRED" and await active_rental_token_covers(session, job.id):
            return
        try:
            refunded = await self._refund_payment(session, job, payment)
            if refunded:
                counts["refunded"] += 1
            else:
                counts["failed"] += 1
        except Exception:
            logger.exception("Failed to refund payment for job %s", job.id)
            counts["failed"] += 1

    @staticmethod
    async def _cas_payment_status(
        session: AsyncSession,
        payment_id: str,
        from_statuses: frozenset[str] | str,
        values: dict[str, Any],
    ) -> bool:
        """Conditional payment-status write — the predicate in WHERE is the CAS."""
        if isinstance(from_statuses, str):
            status_pred = col(MarketJobPayment.status) == from_statuses
        else:
            status_pred = col(MarketJobPayment.status).in_(from_statuses)
        claim = await session.execute(
            update(MarketJobPayment)
            .where(col(MarketJobPayment.id) == payment_id, status_pred)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return getattr(claim, "rowcount", 0) == 1

    @staticmethod
    async def _cas_job_state(
        session: AsyncSession,
        job_id: str,
        from_states: frozenset[str] | str,
        values: dict[str, Any],
    ) -> bool:
        """Conditional job-state write — the predicate in WHERE is the CAS."""
        if isinstance(from_states, str):
            state_pred = col(MarketJob.state) == from_states
        else:
            state_pred = col(MarketJob.state).in_(from_states)
        claim = await session.execute(
            update(MarketJob)
            .where(col(MarketJob.id) == job_id, state_pred)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return getattr(claim, "rowcount", 0) == 1

    async def _expire_stale_jobs(self, session: AsyncSession, now_naive: datetime) -> None:
        """Expire QUEUED/RUNNING jobs past expires_at -> EXPIRED (#1554).

        ttl_seconds was stored but never enforced and only the access-token
        path lazily expired jobs, so an escrowed job could sit forever. An
        escrowed payment flips to refund_pending so the refund pass below
        returns the funds to the buyer — an expired unfinished job must not
        pay the provider.
        """
        expire_stmt = (
            select(MarketJob)
            .where(col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
            .where(col(MarketJob.expires_at).is_not(None))
            .where(col(MarketJob.expires_at) < now_naive)
            # #5176: the dispute freeze covers the lifecycle too — expiring
            # under an open dispute flipped the payment to refund_pending
            # and voided any provider ruling before it landed. The job
            # stays overdue while the operator decides; expiry resumes in
            # the first pass after the dispute clears.
            .where(_settleable_job_clause())
            .limit(self.batch_size)
        )
        expire_result = await session.execute(expire_stmt)
        for job in expire_result.scalars().all():
            try:
                async with session.begin_nested():
                    pay_flipped = False
                    if job.payment_id:
                        pay = await session.get(MarketJobPayment, job.payment_id)
                        # #2348: a job covered by an active rental token
                        # still expires (access ends at expires_at) but its
                        # escrowed payment is NOT flipped to refund_pending —
                        # the IpfsRentalSweeper settles it at token expiry.
                        covered = (
                            pay is not None and pay.status == "escrowed" and await active_rental_token_covers(session, job.id)
                        )
                        # #5176: a stored provider ruling binds the payment
                        # to the release rail even as the job expires — the
                        # operator's adjudication is exactly the delivery
                        # evidence the expiry-is-unfinished heuristic lacks.
                        # The job still expires (access ends); the money
                        # stays escrowed for the extended release pass.
                        ruled_provider = (job.receipt or {}).get("_dispute_resolution") == "provider"
                        if pay is not None and pay.status == "escrowed" and not covered and not ruled_provider:
                            pay_flipped = await self._cas_payment_status(
                                session,
                                pay.id,
                                "escrowed",
                                {"status": "refund_pending", "updated_at": now_naive},
                            )
                    job_ok = await self._cas_job_state(
                        session,
                        job.id,
                        frozenset({"QUEUED", "RUNNING"}),
                        {
                            "state": "EXPIRED",
                            "updated_at": now_naive,
                            "payment_status": "refund_pending" if pay_flipped else job.payment_status,
                        },
                    )
                    if not job_ok:
                        # #1825: leaving the savepoint normally commits the
                        # payment flip while the job stays live — the refund
                        # pass's refund_pending OR-branch would then refund a
                        # running job's escrow. Raise so the savepoint rolls
                        # both writes back together.
                        raise _JobCasLost
            except _JobCasLost:
                session.expunge(job)
                continue
            logger.info("Market job %s expired (expires_at=%s)", job.id, job.expires_at)

    async def _adopt_locked_pending_payments(self, session: AsyncSession, now_naive: datetime) -> tuple[int, int]:
        """#2348: flip pending payments whose on-chain escrow is locked.

        ``create_market_job`` always writes ``status="pending"`` — only
        pin-confirm's on-chain proof flips it to ``escrowed``. When that
        call races the lock seal, or never runs (the legacy direct-lock
        ``market host`` path has no coordinator payment row for
        StuckEscrowSweeper either), the payment stays ``pending`` forever:
        invisible to both settlement passes, so a real locked escrow
        orphans exactly like the #2340 incident. Each sweep re-proves the
        escrow keyed by ``job.id`` with the same locked-state/amount/party
        binding pin-confirm applies and CASes pending -> escrowed; the
        release/refund passes below then see it on this same sweep.

        #5076: the scan also covers ``expired`` rows and adopts terminal
        chain verdicts — a pending/expired payment whose escrow was settled
        by another rail used to match neither this scan (not locked) nor
        the verdict scan (not escrowed) and mirrored the money wrongly
        forever. Returns ``(locked_adopted, verdicts_adopted)``.
        """
        stmt = (
            select(MarketJob, MarketJobPayment)
            .join(MarketJobPayment, col(MarketJob.payment_id) == MarketJobPayment.id)
            .where(
                or_(
                    and_(
                        col(MarketJobPayment.status) == "pending",
                        col(MarketJobPayment.escrowed_at).is_(None),
                    ),
                    col(MarketJobPayment.status) == "expired",
                )
            )
            .where(col(MarketJob.state).in_({"QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELED", "EXPIRED"}))
            .where(_settleable_job_clause())
            # #5081: token_only rows (#3968) can never adopt, dead-end or
            # mirror a verdict — they are permanent scan-set inhabitants.
            # The in-loop early return keeps them correct but they still
            # consume batch slots every sweep (the limit applies before the
            # loop), and the auditor showed the slots can be filled
            # deliberately with nothing but a user-tier API key. Excluding
            # them in the query is the only fix that removes both the slot
            # occupancy and the re-processing cost. The clause must be
            # value-sensitive — ``is_not(True)`` keeps rows missing the key
            # and rows carrying an explicit false; ``is_(False)`` would
            # silently drop every ordinary row (NULL IS FALSE is false).
            .where(col(MarketJob.payload)["token_only"].as_boolean().is_not(True))
        )
        # Batch-starvation-safe scan, same shape as the #4558 r3 verdict
        # scan: expired rows whose escrow stays genuinely absent never leave
        # the scan set, so a head-limited unordered batch would starve every
        # row behind the first batch_size permanent inhabitants. Keyset
        # rotation drains the scan set across sweeps; a cursor reset simply
        # restarts the rotation.
        if self._unheld_scan_cursor is not None:
            stmt = stmt.where(col(MarketJobPayment.id) > self._unheld_scan_cursor)
        stmt = stmt.order_by(col(MarketJobPayment.id).asc()).limit(self.batch_size + 1)
        rows = list((await session.execute(stmt)).all())
        page = rows[: self.batch_size]
        if len(rows) > self.batch_size and page:
            self._unheld_scan_cursor = page[-1][1].id
        else:
            self._unheld_scan_cursor = None
        adopted = 0
        verdicts = 0
        for job, payment in page:
            if payment is None:
                continue
            outcome = await self._adopt_one_pending_payment(session, job, payment, now_naive)
            if outcome == "locked":
                adopted += 1
            elif outcome == "verdict":
                verdicts += 1
        return adopted, verdicts

    async def _adopt_one_pending_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        now_naive: datetime,
    ) -> str:
        """Prove + CAS one unheld payment. Returns "locked" when the escrow
        lock was adopted (pending -> escrowed), "verdict" when a terminal
        chain verdict was mirrored, "" when neither happened."""
        # #3968: token_only rows (agent-task shop tokens) alias a foreign
        # escrow that settles on its own rail — adopting would arm the
        # expiry->refund path against an escrow this job does not own.
        if (job.payload or {}).get("token_only"):
            return ""
        # #2851: settle under the escrow's real key — an ``escrow_job_id``
        # alias (#2737) is invisible to a job.id probe, which used to read
        # 'no escrow' and dead-end payments whose funds were really locked.
        escrow_key = resolve_escrow_key(job)
        try:
            escrow = await self._rpc_client.verify_escrow(escrow_key)
        # an unverifiable escrow must not be adopted
        except Exception as e:  # noqa: BLE001
            logger.debug("Pending-payment escrow check failed for job %s: %s", job.id, e)
            return ""
        # #4458: the lock's provider must be the offer's SoftwareService
        # provider for offer-bound jobs — job.provider_address is
        # caller-writable and cannot name the escrow payee. #4465: an
        # ambiguous or failed authority lookup fails closed — adopting on
        # the caller-writable column is the self-dealt escrow bypass.
        offer_provider, offer_status = await offer_provider_address(session, job.offer_id)
        if offer_status in ("ambiguous", "error"):
            return ""
        if escrow and str(escrow.get("state") or "").lower() in {"released", "refunded"}:
            # #5076: a TERMINAL escrow is not a locked-mismatch — it is the
            # chain verdict this payment never saw. Adopt it behind the
            # strict first-binding proof a never-escrowed row needs.
            verdict = await self._adopt_terminal_verdict_for_unheld_payment(
                session,
                job,
                payment,
                now_naive,
                escrow_key,
                escrow,
                str(escrow.get("state") or "").lower(),
                offer_provider,
            )
            return "verdict" if verdict else ""
        if not escrow or not locked_escrow_matches(
            escrow,
            amount=payment.amount,
            buyer_address=job.buyer_address,
            provider_address=offer_provider or job.provider_address,
            provider_required=bool(offer_provider),
        ):
            # #2442: only a confirmed-absent escrow feeds the dead-end
            # bound — a present-but-mismatched row is real locked money
            # and must keep probing for an operator, never expire.
            # #5150: only a PENDING row enters the dead-end at all. Expired
            # rows ride this scan for verdict adoption (#5076); the
            # dead-end's terminal write is CAS-gated on pending, so engaging
            # it for an expired row re-stamps the deferral marker, re-probes
            # past the bound, and can never complete — the eternal spin of
            # the live incident. For an expired row an absent escrow is
            # simply nothing to do.
            if not escrow and job.state in _TERMINAL_JOB_STATES and payment.status == "pending":
                await self._dead_end_pending_payment(session, job, payment, now_naive, escrow_key)
            return ""
        if escrow_key != job.id and not await self._alias_adoption_proven(session, job, escrow_key, escrow):
            return ""
        # #5165: the direct-key half — a job wearing a foreign escrow's key
        # must not adopt it either. Pre-fix the stranger shape copied the
        # public terms, the adoption armed expiry->refund, and the victim's
        # locked escrow was cancelled out from under its own rail.
        if escrow_key == job.id and not await direct_lock_ownership_proven(self._rpc_client, escrow, job):
            return ""
        async with session.begin_nested():
            flipped = await self._cas_payment_status(
                session,
                payment.id,
                "pending",
                {"status": "escrowed", "escrowed_at": now_naive, "updated_at": now_naive},
            )
            if not flipped:
                return ""
            await session.execute(
                update(MarketJob).where(col(MarketJob.id) == job.id).values(payment_status="escrowed", updated_at=now_naive)
            )
        logger.info("Adopted locked escrow for pending payment %s (job %s)", payment.id, job.id)
        return "locked"

    async def _alias_adoption_proven(
        self,
        session: AsyncSession,
        job: MarketJob,
        escrow_key: str,
        escrow: dict[str, Any],
    ) -> bool:
        """#2851: an ``escrow_job_id`` alias adoption needs the same proof
        ``_require_locked_escrow`` demands at pin-confirm — buyer presence +
        match (the shared matcher skips absent fields), the job's exclusive
        claim on the key, and the signed ESCROW_LOCK naming this market job.
        Without it a caller-declared alias would adopt a foreign escrow.
        """
        actual = escrow.get("buyer")
        expected = job.buyer_address
        if not expected or not actual or not escrow_addresses_match(actual, expected):
            return False
        if not await escrow_key_claimed_by_job(session, job, escrow_key):
            return False
        return await alias_lock_binds_market_job(self._rpc_client, escrow, job)

    async def _dead_end_pending_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        now_naive: datetime,
        escrow_key: str,
    ) -> bool:
        """#2442: expire a pending payment on a terminal job whose escrow
        stays confirmed-absent past the settle bound.

        ``pending`` means pin-confirm never proved a lock. On a live job
        the lock may still legitimately seal, so those rows probe forever;
        on a terminal job the same probe used to run forever too. The
        first absent answer stamps the shared deferral marker, and past
        ``settle_max_seconds`` one chain-level lock lookup converts 'no
        escrow row' into 'no sealed ESCROW_LOCK' before the payment goes
        terminal ``expired`` — mirroring the settlement_failed evidence
        rule: a sealed lock or a failed lookup keeps it pending.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        # #5150: once escalated, the operator owns the row — probing stops
        # entirely. The scan's other arms (lock/verdict adoption) still pick
        # up a real escrow the moment the chain shows one; what ends here is
        # only the absence-proof loop and its five-minute error paging.
        if meta.get("operator_resolution_needed"):
            return False
        first_at = self._deferral_first_at(meta)
        if first_at is None:
            meta[META_SETTLE_DEFERRAL_FIRST_AT] = now.isoformat()
            payment.meta_data = meta
            payment.updated_at = now_naive
            session.add(payment)
            logger.warning(
                "Pending payment %s on terminal job %s (%s) has no locked escrow; will expire if still absent after %ss",
                payment.id,
                job.id,
                job.state,
                self.settle_max_seconds,
            )
            return False
        elapsed = (now - first_at).total_seconds()
        if elapsed <= self.settle_max_seconds:
            return False
        # #5150: bounded escalation. The phantom probe failing 'unknown' is
        # correct money-truth caution — but uncapped it is an eternal error
        # loop with no resolution path. Past the escalation bound the row is
        # stamped and surfaced once (the needs-resolution listing carries it
        # from here); the operator resolves it with the write-off command,
        # never manual db edits.
        escalation_seconds = self.operator_escalation_seconds or self.settle_max_seconds * 4
        if elapsed > escalation_seconds:
            meta["operator_resolution_needed"] = {
                "since": now.isoformat(),
                "deferral_age_seconds": elapsed,
                "detail": "lock lookup inconclusive past the escalation bound — resolve with the operator write-off command",
            }
            payment.meta_data = meta
            payment.updated_at = now_naive
            session.add(payment)
            await session.commit()
            logger.critical(
                "Pending payment %s on terminal job %s needs operator resolution: lock lookup inconclusive "
                "for %.0fs (escalation bound %.0fs) — surfaced, probing stopped; resolve with the write-off command",
                payment.id,
                job.id,
                elapsed,
                escalation_seconds,
            )
            return False
        phantom = await phantom_lock_check(self._rpc_client, job, escrow_key)
        if phantom is not True:
            logger.error(
                "Pending payment %s on terminal job %s deferred %.0fs past the %ss bound; "
                "escrow row absent but lock lookup %s -- still pending",
                payment.id,
                job.id,
                elapsed,
                self.settle_max_seconds,
                "found a sealed ESCROW_LOCK" if phantom is False else "failed (unknown, not absent)",
            )
            return False
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        async with session.begin_nested():
            flipped = await self._cas_payment_status(
                session,
                payment.id,
                "pending",
                {"status": "expired", "updated_at": now_naive, "meta_data": meta},
            )
            if not flipped:
                return False
            await session.execute(
                update(MarketJob).where(col(MarketJob.id) == job.id).values(payment_status="expired", updated_at=now_naive)
            )
        logger.warning(
            "Pending payment %s on terminal job %s expired after %.0fs: no escrow row and no sealed ESCROW_LOCK",
            payment.id,
            job.id,
            elapsed,
        )
        return True

    @staticmethod
    def _release_leg_payment_shape(tx: dict[str, Any]) -> tuple[str, int] | None:
        """Canonical ``(recipient, positive value)`` for one release leg, or None."""
        try:
            recipient = canonical_address(str(tx.get("recipient") or tx.get("to") or ""))
            tx_value = int(tx.get("value", 0) or 0)
        except (TypeError, ValueError):
            return None
        if tx_value <= 0:
            return None
        return recipient, tx_value

    @staticmethod
    def _release_completion_leg(
        release_txs: list[dict[str, Any]], bid: Bid, offer: MarketOffer | None
    ) -> dict[str, Any] | None:
        """Return a release leg that bills the full fixed bid price.

        ESCROW_RELEASE ``value`` is the provider's net leg after the chain
        escrow fee, so it must not be compared directly with the booking
        price. The settlement authority signs the gross billing into
        ``payload.billed``. A fixed-price booking completes only when one
        provider-bound leg bills the whole lock; partial legs do not sum,
        because the chain's own release proof treats repeated release legs
        for one job as an ambiguous recovery shape rather than independent
        incremental billing evidence.
        """
        try:
            required = ait_to_units(bid.price)
        except (InvalidOperation, TypeError, ValueError):
            return None
        if required <= 0 or offer is None or not offer.provider:
            return None
        try:
            expected_provider = canonical_address(str(offer.provider))
        except (TypeError, ValueError):
            return None
        for tx in release_txs:
            if tx.get("type") != "ESCROW_RELEASE":
                continue
            shape = MarketJobSweeper._release_leg_payment_shape(tx)
            if shape is None:
                return None
            recipient, _tx_value = shape
            if recipient != expected_provider:
                continue
            billed = escrow_release_billed_units(tx)
            if billed is None:
                return None
            if billed == required:
                return tx
        return None

    async def _adopt_bid_chain_release(self, session: AsyncSession, bid: Bid, release_tx: dict[str, Any]) -> bool:
        """Adopt a sealed ESCROW_RELEASE as the fixed-price bid's completion.

        The chain leg is settlement-signed money-moving proof, so this is
        bookkeeping adoption rather than a fresh payment decision. It closes
        the terminal state for the crash/late-settlement path: TTL expiry may
        already have fired while the release was still in flight.
        """
        tx_hash = release_tx.get("tx_hash") or release_tx.get("hash")
        if not isinstance(tx_hash, str) or not tx_hash:
            logger.warning("Released bid %s has no release tx hash in chain evidence", bid.id)
            return False
        spent = (await session.execute(select(Bid).where(Bid.tx_hash == tx_hash))).scalars().first()
        if spent is not None and spent.id != bid.id:
            logger.warning("Released bid %s cannot adopt %s: hash already settles bid %s", bid.id, tx_hash, spent.id)
            return False
        bid.status = "completed"
        bid.tx_hash = tx_hash
        bid.escrow_status = BID_ESCROW_RELEASED
        session.add(bid)

        offer = await session.get(MarketOffer, bid.offer_id)
        if offer is None:
            logger.warning("Released bid %s completed but offer %s is missing", bid.id, bid.offer_id)
            return True
        try:
            current = to_offer_status(offer.status)
            if current == OfferStatus.RESERVED:
                fsm = OfferFSM(current)
                fsm.transition(OfferStatus.IN_USE)
                current = OfferStatus.IN_USE
            if current == OfferStatus.IN_USE:
                fsm = OfferFSM(current)
                fsm.transition(OfferStatus.DELISTED)
                offer.status = "delisted"
                session.add(offer)
        except ValueError as e:
            # The payment terminal is still valid when a legacy offer row has
            # already left the reserved/in-use path; do not let bookkeeping
            # order deny money-moving chain truth.
            logger.warning("Released bid %s completed; offer %s not delisted: %s", bid.id, offer.id, e)
        logger.info("Bid %s completion adopted from sealed ESCROW_RELEASE %s", bid.id, tx_hash)
        return True

    async def _bid_reservation_hold_state(self, session: AsyncSession, bid: Bid) -> str | None:
        """Expire one stale pending bid, or return the chain state holding it."""
        # #4553: expiry is the recovery path only for a booking whose lock
        # never reached the chain. A sealed/mempool ESCROW_LOCK means money
        # is locked or in flight; an inconclusive probe is unknown, never
        # absent. A sealed release is adopted as completion instead.
        offer = await session.get(MarketOffer, bid.offer_id)
        chain_id = offer.chain_id if offer is not None else None
        chain_state = await bid_escrow_chain_state(
            self._rpc_client, bid, chain_id=chain_id, provider=offer.provider if offer is not None else None
        )
        if chain_state == ESCROW_CHAIN_RELEASED:
            try:
                release_txs = await sealed_escrow_txs_for_job(self._rpc_client, "ESCROW_RELEASE", bid.id, chain_id=chain_id)
            except Exception as e:  # noqa: BLE001
                # A state probe that just proved released must not turn a
                # follow-up transport failure into an expiry or a dead sweep.
                logger.warning("Release evidence re-probe failed for bid %s: %s", bid.id, e)
                release_txs = []
            release_tx = self._release_completion_leg(release_txs, bid, offer)
            if release_tx is not None and await self._adopt_bid_chain_release(session, bid, release_tx):
                return None
        if chain_state in {ESCROW_CHAIN_FUNDED, ESCROW_CHAIN_RELEASED, ESCROW_CHAIN_UNKNOWN}:
            logger.info(
                "Bid %s expiry deferred (expires_at=%s, escrow_chain_state=%s)",
                bid.id,
                bid.expires_at,
                chain_state,
            )
            return chain_state
        if chain_state == ESCROW_CHAIN_UNFUNDED:
            bid.escrow_status = BID_ESCROW_UNFUNDED_EXPIRED
        elif chain_state == ESCROW_CHAIN_REFUNDED:
            bid.escrow_status = BID_ESCROW_REFUNDED
        else:
            # The five-state probe contract covers every value above. An
            # unrecognized state is evidence-shape failure, not absence.
            logger.warning("Bid %s expiry deferred on unrecognized escrow chain state %r", bid.id, chain_state)
            return ESCROW_CHAIN_UNKNOWN
        bid.status = "expired"
        session.add(bid)
        logger.info("Bid %s expired terminally (expires_at=%s, escrow_chain_state=%s)", bid.id, bid.expires_at, chain_state)
        return None

    async def _stale_bids_for_expiry_scan(self, session: AsyncSession, now_naive: datetime) -> list[Bid]:
        """Return the bounded stale-bid scan batch under a rotating keyset cursor.

        Offer protection no longer depends on this batch being complete, so the
        scan can rotate safely: even a permanent funded/unknown row is probed
        and then stepped over instead of occupying the head of every later
        sweep. Rows are oldest-first inside one page, with ``id`` as the
        deterministic keyset tie-breaker. Provably terminal unfunded/refunded
        expired rows are excluded so ordinary no-lock expiries do not re-probe
        forever and crowd the batch.
        """
        stmt = (
            select(Bid)
            .where(col(Bid.expires_at).is_not(None))
            .where(col(Bid.expires_at) < now_naive)
            .where(
                or_(
                    col(Bid.status) == "pending",
                    and_(
                        col(Bid.status) == "expired",
                        col(Bid.escrow_status).is_not(None),
                        col(Bid.escrow_status).notin_(BID_ESCROW_EXPIRY_TERMINAL_STATES),
                        col(Bid.tx_hash).is_(None),
                    ),
                )
            )
        )
        if self._expiry_scan_cursor is not None:
            cursor_expires_at, cursor_bid_id = self._expiry_scan_cursor
            stmt = stmt.where(
                or_(
                    col(Bid.expires_at) > cursor_expires_at,
                    and_(col(Bid.expires_at) == cursor_expires_at, col(Bid.id) > cursor_bid_id),
                )
            )
        stmt = stmt.order_by(col(Bid.expires_at).asc(), col(Bid.id).asc()).limit(self.batch_size + 1)
        rows = list((await session.execute(stmt)).scalars().all())
        page = rows[: self.batch_size]
        if len(rows) > self.batch_size and page:
            last = page[-1]
            if last.expires_at is None:
                self._expiry_scan_cursor = None
            else:
                self._expiry_scan_cursor = (last.expires_at, last.id)
        else:
            self._expiry_scan_cursor = None
        return page

    async def _offer_ids_with_live_pending_bids(self, session: AsyncSession) -> set[str]:
        """Offers with any modern pending bid, regardless of scan-batch position.

        Batch overflow must never make an unscanned pending bid invisible to
        offer release. Legacy pre-expiry rows with both markers NULL keep the
        historical release behavior; every row that can expire through this
        lifecycle (an expires_at or an escrow marker) holds its offer until
        the bid scan resolves it.
        """
        stmt = (
            select(Bid.offer_id)
            .where(col(Bid.status) == "pending")
            .where(or_(col(Bid.escrow_status).is_not(None), col(Bid.expires_at).is_not(None)))
            .distinct()
        )
        return {str(offer_id) for offer_id in (await session.execute(stmt)).scalars().all() if offer_id is not None}

    async def _expire_stale_reservations(self, session: AsyncSession, now_naive: datetime) -> None:
        """Expire pending bids and release stale offer reservations (#1554).

        Two holds used to live forever: a ``pending`` Bid awaiting its
        on-chain payment, and a MarketOffer stuck in ``reserved``/``booked``
        after a match or booking whose follow-through never arrived. Bids
        carry ``expires_at``; offers carry ``attributes['_reserved_until']``
        (the shared model has no expires_at column — see book_offer). Offers
        in ``in_use`` run paid work and are never touched; legacy held rows
        without the marker are left alone rather than guessed at.
        """
        stale_bids = await self._stale_bids_for_expiry_scan(session, now_naive)
        for bid in stale_bids:
            await self._bid_reservation_hold_state(session, bid)
        if stale_bids:
            # Make just-written terminal expiries visible to the pending-offer
            # protection query without committing the caller's transaction.
            await session.flush()
        pending_bid_offers = await self._offer_ids_with_live_pending_bids(session)

        # Offer release itself is local metadata work. Unlike the bid scan it
        # performs no per-row chain probe, so it must scan the complete held
        # set: a bounded unordered window full of legitimately protected rows
        # would starve every release candidate behind it.
        offer_stmt = select(MarketOffer).where(col(MarketOffer.status).in_({"reserved", "booked"}))
        for offer in (await session.execute(offer_stmt)).scalars().all():
            if str(offer.id) in pending_bid_offers:
                continue
            attrs = offer.attributes or {}
            raw_until = attrs.get("_reserved_until")
            if not raw_until:
                continue
            try:
                reserved_until = datetime.fromisoformat(str(raw_until))
            except (TypeError, ValueError):
                continue
            if reserved_until.tzinfo is not None:
                reserved_until = reserved_until.replace(tzinfo=None)
            if reserved_until >= now_naive:
                continue
            # RESERVED -> AVAILABLE is a legal FSM transition; "booked" maps
            # to RESERVED so the same edge applies. Clear the marker so a
            # later re-reservation stamps a fresh deadline.
            offer.status = "available"
            new_attrs = dict(attrs)
            new_attrs.pop("_reserved_until", None)
            offer.attributes = new_attrs
            session.add(offer)
            logger.info("Offer %s reservation expired; released to available", offer.id)

    async def _expire_stale_offers(self, session: AsyncSession, now_naive: datetime) -> int:
        """Expire AVAILABLE-state offers past ``expires_at`` (#1554).

        The shared MarketOffer model gained an ``expires_at`` column; NULL
        means the listing never expires (backward compatible). Only the
        available listing lapses — booked/reserved holds keep their own
        ``_reserved_until`` deadline and in_use rows run paid work.
        AVAILABLE -> EXPIRED is a legal FSM edge.
        """
        stmt = (
            select(MarketOffer)
            .where(col(MarketOffer.expires_at).is_not(None))
            .where(col(MarketOffer.expires_at) < now_naive)
            .where(col(MarketOffer.status).in_(spellings_of(OfferStatus.AVAILABLE)))
            .limit(self.batch_size)
        )
        expired = 0
        for offer in (await session.execute(stmt)).scalars().all():
            offer.status = OfferStatus.EXPIRED.value
            session.add(offer)
            expired += 1
            logger.info("Offer %s expired (expires_at=%s)", offer.id, offer.expires_at)
        return expired

    async def _pre_settlement_chain_verdict(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        escrow_key: str,
        intended: str,
    ) -> bool:
        """#3973: adopt an already-terminal chain verdict before settling.

        A settlement attempt is only meaningful while the chain still
        holds the escrow locked. When the verdict already landed — most
        often an operator-side manual refund, or a settle this sweeper
        fired whose success answer never came back — the mirror must
        converge on the read alone. Gatekeeping the convergence behind a
        successful settle *attempt* strands rows whenever the attempt
        itself cannot even reach the node: the stuck fleet shape was a
        refund_pending row whose every refund_escrow call died on 403
        settlement auth, classed as a transient 'not yet' and deferred
        forever while the escrow sat chain-refunded the whole time.

        Read-first is also cheaper: a row the chain already settled never
        pays for a doomed settle call. The gate is the deferral marker:
        only rows that already failed to settle once take this path, so
        the healthy fast path is byte-identical to before. Locked, absent, or unreadable
        escrows return False and the settle attempt proceeds exactly as
        before — this pass only ever *adopts* terminal truth, it never
        writes anything for a live escrow. The tx-hash seal proof matches
        the past-bound path: a verdict row whose hash never sealed moved
        no value and is not adopted.
        """
        try:
            escrow = await self._rpc_client.verify_escrow(escrow_key)
        # an unreadable chain is not a verdict; settle path decides
        except Exception:  # noqa: BLE001
            return False
        if not escrow:
            return False
        state = str(escrow.get("state") or "").lower()
        if state not in {"released", "refunded"}:
            return False
        tx_hash = escrow.get("release_tx_hash") if state == "released" else escrow.get("refund_tx_hash")
        if not tx_hash:
            return False
        try:
            tx = await self._rpc_client.get_transaction(tx_hash)
        # unproven seal: not a verdict, settle path decides
        except Exception:  # noqa: BLE001
            return False
        if tx is None or not tx_sealed_for_money(tx):
            return False
        if state != intended:
            logger.warning(
                "Escrow for job %s payment %s already terminal on-chain: sweeper intended %s but "
                "the chain reports %s -- adopting the row's verdict",
                job.id,
                payment.id,
                intended,
                state,
            )
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        if not await self._adopt_escrow_verdict(session, job, payment, meta, escrow, now):
            logger.info("Concurrent writer won before pre-settlement verdict adoption for job %s", job.id)
            return False
        logger.info(
            "Escrow for job %s payment %s already %s on-chain (tx %s) -- verdict adopted without settling",
            job.id,
            payment.id,
            state,
            tx_hash,
        )
        return True

    async def _release_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
    ) -> bool:
        """Release escrow to the provider. Returns True on success."""
        # #2851: settle under the escrow's real key — ``payload["escrow_job_id"]``
        # (#2737) names an alias when the lock lives under a different id;
        # keying on job.id left alias escrows unsettleable forever. The
        # escrowed payment status is itself the binding proof: it is only
        # written after _require_locked_escrow/_alias_adoption_proven
        # verified the alias claim and lock binding.
        escrow_key = resolve_escrow_key(job)
        # #3973: the pre-read runs only for rows already in settlement deferral —
        # the stuck class. Fresh rows settle on the fast path exactly as before;
        # a manually-settled escrow is still adopted by the deterministic-refusal
        # machinery on the first attempt. What the first attempt cannot survive is
        # a refusal that never reaches the chain (settlement-auth 403, persistent
        # transport failure): those rows defer forever without ever learning the
        # verdict, so once the deferral marker exists the chain read comes first.
        if META_SETTLE_DEFERRAL_FIRST_AT in (payment.meta_data or {}) and await self._pre_settlement_chain_verdict(
            session, job, payment, escrow_key, "released"
        ):
            return True
        try:
            result = await self._fire_release(session, job, payment, escrow_key)
        except httpx.HTTPStatusError as e:
            # #3030: a deterministic refusal cannot become true by waiting —
            # confirm the escrow's real state now instead of deferring a
            # fixed answer for the whole bound. Everything else raised
            # (425 'lock not sealed', 5xx, transport, other 4xx) is a
            # 'not yet' and shares the bounded deferral.
            if e.response is not None and e.response.status_code in _DETERMINISTIC_SETTLE_REFUSAL_STATUSES:
                return await self._settlement_deterministic_refusal(
                    session, job, payment, escrow_key, "released", self._settle_refusal_detail(e)
                )
            return await self._settlement_not_yet(session, job, payment, f"{type(e).__name__}: {e}", escrow_key, "released")
        # any raised answer is a not-yet — shares the bounded deferral
        except Exception as e:  # noqa: BLE001
            return await self._settlement_not_yet(session, job, payment, f"{type(e).__name__}: {e}", escrow_key, "released")
        if result and result.get("success"):
            # #2442: a hashless success stores NULL, never "" — empty
            # string vs null made refunded rows inconsistent (#2442).
            tx_hash = result.get("tx_hash") or None
            now = datetime.now(UTC)
            meta = dict(payment.meta_data or {})
            meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
            payment_values: dict[str, Any] = {
                "status": "released",
                "transaction_hash": tx_hash,
                "released_at": now,
                "updated_at": now,
                "meta_data": meta,
            }
            # #2365: a partial release reports what actually moved to the
            # provider — record it like the settlement mixin does.
            released_amount = result.get("released_amount")
            if released_amount is not None:
                try:
                    payment_values["released_amount"] = Decimal(str(released_amount))
                except (InvalidOperation, ValueError):
                    pass
            async with session.begin_nested():
                payment_ok = await self._cas_payment_status(
                    session,
                    payment.id,
                    "escrowed",
                    payment_values,
                )
                if not payment_ok:
                    logger.info(
                        "Payment %s no longer escrowed before release terminal write for job %s",
                        payment.id,
                        job.id,
                    )
                    return False
                # #5259: the terminal write must mirror the admission the
                # release SELECT already applied — #5176 admits ruled-provider
                # jobs from EXPIRED/CANCELED, so COMPLETED-only here dropped
                # their job-row write silently: the money moved (payment row
                # released, chain released) while job.payment_status showed
                # "escrowed" forever — the money as held. The refund path's
                # CAS admits its full SELECTable state set for the same
                # reason (#2852). The ruling is re-read here, not inherited:
                # the job object in hand is the selected row.
                ruled_provider = (job.receipt or {}).get("_dispute_resolution") == "provider"
                release_from_states = frozenset({"COMPLETED", "EXPIRED", "CANCELED"}) if ruled_provider else "COMPLETED"
                job_ok = await self._cas_job_state(
                    session,
                    job.id,
                    release_from_states,
                    {
                        "state": "RELEASED",
                        "payment_status": "released",
                        "tx_hash": tx_hash,
                        "updated_at": now,
                    },
                )
                if not job_ok:
                    logger.info("Job %s left the release-admitted states before release terminal write", job.id)
                    return False
            return True

        # Falsy answers are 'not yet': a 404 means 'no escrow row on the node
        # asked' (absent, wrong node, or a lag), {success:false} is the node's
        # rolled-back retryable reply. Neither may go terminal in one pass.
        outcome = _release_not_yet_outcome(result)
        return await self._settlement_not_yet(session, job, payment, outcome, escrow_key, "released")

    async def _fire_release(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        escrow_key: str,
    ) -> dict[str, Any] | None:
        """Fire the release call — #2365: provider-attested billing releases
        the priced actual for metered jobs; the unbilled remainder returns to
        the buyer via the node's change pass. No attestation -> full lock."""
        from .market_service.billing import attested_release_amount

        billed = await attested_release_amount(session, job, payment)
        if billed is not None:
            return await self._rpc_client.release_escrow(escrow_key, {"amount": str(billed)})
        return await self._rpc_client.release_escrow(escrow_key)

    async def _refund_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
    ) -> bool:
        """Refund escrow to the buyer. Returns True on success."""
        # Same alias-aware key as release (#2851) — escrowed is the proof.
        escrow_key = resolve_escrow_key(job)
        # #3973: the pre-read runs only for rows already in settlement deferral —
        # the stuck class. Fresh rows settle on the fast path exactly as before;
        # a manually-settled escrow is still adopted by the deterministic-refusal
        # machinery on the first attempt. What the first attempt cannot survive is
        # a refusal that never reaches the chain (settlement-auth 403, persistent
        # transport failure): those rows defer forever without ever learning the
        # verdict, so once the deferral marker exists the chain read comes first.
        if META_SETTLE_DEFERRAL_FIRST_AT in (payment.meta_data or {}) and await self._pre_settlement_chain_verdict(
            session, job, payment, escrow_key, "refunded"
        ):
            return True
        try:
            result = await self._rpc_client.refund_escrow(escrow_key)
        except httpx.HTTPStatusError as e:
            # #3030: same deterministic-refusal handling as release — a
            # fixed 'no' gets one confirming read now, not a bound of retries.
            if e.response is not None and e.response.status_code in _DETERMINISTIC_SETTLE_REFUSAL_STATUSES:
                return await self._settlement_deterministic_refusal(
                    session, job, payment, escrow_key, "refunded", self._settle_refusal_detail(e)
                )
            return await self._settlement_not_yet(session, job, payment, f"{type(e).__name__}: {e}", escrow_key, "refunded")
        # any raised answer is a not-yet — shares the bounded deferral
        except Exception as e:  # noqa: BLE001
            return await self._settlement_not_yet(session, job, payment, f"{type(e).__name__}: {e}", escrow_key, "refunded")
        if result and result.get("success"):
            # #3976: the chain keys the refund leg ``refund_tx_hash`` (the
            # release leg uses ``tx_hash``) — reading only ``tx_hash`` here
            # wrote every sweeper refund with a NULL hash.
            tx_hash = result.get("refund_tx_hash") or result.get("tx_hash") or None
            now = datetime.now(UTC)
            meta = dict(payment.meta_data or {})
            meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
            async with session.begin_nested():
                payment_ok = await self._cas_payment_status(
                    session,
                    payment.id,
                    _ESCROW_HELD_PAYMENT,
                    {
                        "status": "refunded",
                        "refund_transaction_hash": tx_hash,
                        "refunded_at": now,
                        "updated_at": now,
                        "meta_data": meta,
                    },
                )
                if not payment_ok:
                    logger.info(
                        "Payment %s no longer held before refund terminal write for job %s",
                        payment.id,
                        job.id,
                    )
                    return False
                job_ok = await self._cas_job_state(
                    session,
                    job.id,
                    # #2852: COMPLETED joins — a dispute adjudicated for the
                    # buyer leaves job.state COMPLETED with a refund_pending
                    # payment; the refund select only admits it via that
                    # payment status, so escrowed+COMPLETED (release-owed)
                    # rows can never reach this write.
                    frozenset({"FAILED", "CANCELED", "EXPIRED", "COMPLETED"}),
                    {
                        "state": "REFUNDED",
                        "payment_status": "refunded",
                        "refund_tx_hash": tx_hash,
                        "error": job.error or "refunded by sweeper",
                        "updated_at": now,
                    },
                )
                if not job_ok:
                    logger.info("Job %s left refundable states before refund terminal write", job.id)
                    return False
            return True

        outcome = (
            "no escrow row on the queried node (404)"
            if result is None
            else f"rolled back by the node, retryable ({result.get('message')})"
        )
        return await self._settlement_not_yet(session, job, payment, outcome, escrow_key, "refunded")

    @staticmethod
    def _clear_deferral(payment: MarketJobPayment) -> None:
        """A definitive answer ends the deferral streak."""
        meta = dict(payment.meta_data or {})
        if meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None) is not None:
            payment.meta_data = meta

    async def _settlement_not_yet(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        outcome: str,
        contract_id: str,
        intended: str,
    ) -> bool:
        """A 'not yet' settlement answer defers, bounded by settle_max_seconds.

        Inside the bound the row stays selectable and the next sweep retries;
        the first deferral stamps ``meta_data['settle_deferral_first_at']``.
        Past the bound one ``GET /escrow/{id}`` read converts the guess into
        evidence: absent -> terminal ``settlement_failed``; a released or
        refunded row with a sealed tx hash -> adopt that verdict (reality
        wins even when the row's kind is not the ``intended`` one -- the row
        is authoritative for where the money went); anything else (still
        locked, hashless or unsealed verdict, or a failed read) -> keep
        deferring with a loud log line.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        first_at = self._deferral_first_at(meta)
        if first_at is None:
            meta[META_SETTLE_DEFERRAL_FIRST_AT] = now.isoformat()
            payment.meta_data = meta
            payment.updated_at = now
            session.add(payment)
            logger.warning(
                "Escrow settlement for job %s payment %s deferred (%s); retrying on next sweep",
                job.id,
                payment.id,
                outcome,
            )
            return False
        elapsed = (now - first_at).total_seconds()
        if elapsed <= self.settle_max_seconds:
            logger.warning(
                "Escrow settlement for job %s payment %s still deferred after %.0fs (%s)",
                job.id,
                payment.id,
                elapsed,
                outcome,
            )
            return False

        # Past the bound: one read decides -- never terminal on a guess.
        return await self._settlement_past_bound(session, job, payment, meta, outcome, contract_id, intended, now, elapsed)

    @staticmethod
    def _settle_refusal_detail(error: httpx.HTTPStatusError) -> str:
        """Log detail for a deterministic settle refusal: the status plus the
        node's ``detail`` body when it parses (#3030)."""
        status = error.response.status_code if error.response is not None else "?"
        detail = None
        if error.response is not None:
            try:
                body = error.response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                detail = body.get("detail")
        return f"HTTP {status}: {detail}" if detail else f"HTTP {status}"

    async def _settlement_deterministic_refusal(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        contract_id: str,
        intended: str,
        outcome: str,
    ) -> bool:
        """#3030: a deterministic settle refusal gets the confirming read now.

        A 400/409/422 means the node evaluated the escrow and refused on
        state or terms — retrying it every sweep cannot change the answer,
        it only defers terminal reconciliation by the whole
        ``settle_max_seconds`` bound (MARKET-SETTLE-DEFER-FOREVER-1). Run the
        same read the bound ends with, immediately: absent -> terminal
        ``settlement_failed``; a released/refunded escrow whose tx hash is
        sealed -> adopt that verdict (reality wins, same as past-bound);
        a live escrow or a failed read -> the bounded deferral continues.
        The deferral marker is still stamped so the bound bookkeeping —
        and the past-bound path if the answer later turns transient — keeps
        its elapsed clock.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        first_at = self._deferral_first_at(meta)
        if first_at is None:
            meta[META_SETTLE_DEFERRAL_FIRST_AT] = now.isoformat()
            payment.meta_data = meta
            payment.updated_at = now
            session.add(payment)
        elapsed = (now - first_at).total_seconds() if first_at is not None else 0.0
        logger.warning(
            "Escrow settlement for job %s payment %s refused deterministically (%s); confirming escrow state",
            job.id,
            payment.id,
            outcome,
        )
        escrow: dict[str, Any] | None = None
        read_error: Exception | None = None
        try:
            escrow = await self._rpc_client.verify_escrow(contract_id)
        # read error captured, deferral bookkeeping continues
        except Exception as e:  # noqa: BLE001
            read_error = e
        detail = f"settlement refused deterministically ({outcome})"
        if read_error is None and escrow is None:
            return await self._mark_settlement_failed(
                session,
                job,
                payment,
                meta,
                now,
                elapsed,
                f"{detail}; escrow confirmed absent",
                "and the escrow is confirmed absent -- marking settlement_failed",
            )
        state = escrow.get("state") if escrow is not None else None
        if read_error is None and escrow is not None and state in {"released", "refunded"}:
            return await self._settlement_verdict(session, job, payment, meta, escrow, state, intended, now, elapsed)
        if read_error is None and escrow is not None:
            # Same rule as the past-bound path: a locked-looking escrow past
            # any refusal streak is phantom only when chain truth shows no
            # sealed ESCROW_LOCK — a sealed lock keeps deferring for an
            # operator, a failed lookup is 'unknown', never 'absent'.
            phantom = await phantom_lock_check(self._rpc_client, job, contract_id)
            if phantom is True:
                return await self._mark_settlement_failed(
                    session,
                    job,
                    payment,
                    meta,
                    now,
                    elapsed,
                    f"{detail}; escrow row present but no sealed ESCROW_LOCK on chain — phantom escrow",
                    "and no sealed ESCROW_LOCK exists on chain -- marking settlement_failed",
                )
        logger.error(
            "Escrow settlement for job %s payment %s refused deterministically (%s); escrow %s -- still deferring",
            job.id,
            payment.id,
            outcome,
            f"read failed ({read_error}); cannot confirm"
            if read_error is not None
            else f"still present (state={escrow.get('state') if escrow else 'unreadable'})",
        )
        return False

    @staticmethod
    def _deferral_first_at(meta: dict[str, Any]) -> datetime | None:
        """Parse the deferral stamp; a corrupt stamp restarts the bound."""
        raw = meta.get(META_SETTLE_DEFERRAL_FIRST_AT)
        if not raw:
            return None
        try:
            first_at = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return None
        if first_at.tzinfo is None:
            first_at = first_at.replace(tzinfo=UTC)
        return first_at

    async def _settlement_past_bound(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        meta: dict[str, Any],
        outcome: str,
        contract_id: str,
        intended: str,
        now: datetime,
        elapsed: float,
    ) -> bool:
        """Past the bound: one ``GET /escrow/{id}`` read converts the guess
        into evidence -- absent -> terminal ``settlement_failed``; a
        released or refunded row with a sealed tx hash -> adopt that
        verdict; anything else -> keep deferring with a loud log line.
        """
        escrow: dict[str, Any] | None = None
        read_error: Exception | None = None
        try:
            escrow = await self._rpc_client.verify_escrow(contract_id)
        # read error captured, deferral bookkeeping continues
        except Exception as e:  # noqa: BLE001
            read_error = e
        if read_error is None and escrow is None:
            return await self._mark_settlement_failed(
                session,
                job,
                payment,
                meta,
                now,
                elapsed,
                f"settlement deferred {elapsed:.0f}s past bound ({outcome}); escrow confirmed absent",
                "and the escrow is confirmed absent -- marking settlement_failed",
            )
        state = escrow.get("state") if escrow is not None else None
        if read_error is None and escrow is not None and state in {"released", "refunded"}:
            return await self._settlement_verdict(session, job, payment, meta, escrow, state, intended, now, elapsed)
        if read_error is None and escrow is not None:
            # The row still reads locked/funded, but settlement keeps
            # answering "lock not sealed". Past the bound, chain truth
            # decides: no sealed ESCROW_LOCK means the escrow row is
            # phantom — the lock tx never landed, no money moved, and
            # deferring forever is noise (#2386).
            phantom = await phantom_lock_check(self._rpc_client, job, contract_id)
            if phantom is True:
                return await self._mark_settlement_failed(
                    session,
                    job,
                    payment,
                    meta,
                    now,
                    elapsed,
                    f"settlement deferred {elapsed:.0f}s past bound ({outcome}); "
                    "escrow row present but no sealed ESCROW_LOCK on chain — phantom escrow",
                    "and no sealed ESCROW_LOCK exists on chain -- marking settlement_failed",
                )
            if phantom is False:
                logger.error(
                    "Escrow settlement for job %s payment %s deferred %.0fs past the %ss bound "
                    "(%s); escrow still present (state=%s) but no sealed lock found -- still deferring",
                    job.id,
                    payment.id,
                    elapsed,
                    self.settle_max_seconds,
                    outcome,
                    state,
                )
                return False
        logger.error(
            "Escrow settlement for job %s payment %s deferred %.0fs past the %ss bound (%s); escrow %s -- still deferring",
            job.id,
            payment.id,
            elapsed,
            self.settle_max_seconds,
            outcome,
            f"read failed ({read_error}); cannot confirm absent"
            if read_error is not None
            else f"still present (state={escrow.get('state') if escrow else 'unreadable'})",
        )
        return False

    async def _mark_settlement_failed(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        meta: dict[str, Any],
        now: datetime,
        elapsed: float,
        job_error: str,
        log_detail: str,
    ) -> bool:
        """Terminal ``settlement_failed`` write shared by the absent-escrow
        and phantom-lock past-bound paths."""
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        async with session.begin_nested():
            if not await self._cas_payment_status(
                session,
                payment.id,
                _ESCROW_HELD_PAYMENT,
                {"status": "settlement_failed", "updated_at": now, "meta_data": meta},
            ):
                logger.info(
                    "Payment %s no longer held before settlement_failed write for job %s",
                    payment.id,
                    job.id,
                )
                return False
            await self._cas_job_state(
                session,
                job.id,
                frozenset({"QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELED", "EXPIRED"}),
                {
                    "payment_status": "settlement_failed",
                    "error": job_error,
                    "updated_at": now,
                },
            )
        logger.error(
            "Escrow settlement for job %s payment %s deferred %.0fs past the %ss bound %s",
            job.id,
            payment.id,
            elapsed,
            self.settle_max_seconds,
            log_detail,
        )
        return False

    async def _settlement_verdict(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        meta: dict[str, Any],
        escrow: dict[str, Any],
        state: str,
        intended: str,
        now: datetime,
        elapsed: float,
    ) -> bool:
        """Adopt the escrow row's released/refunded verdict once its tx hash
        is proven sealed on-chain; otherwise keep deferring."""
        tx_hash = escrow.get("release_tx_hash") if state == "released" else escrow.get("refund_tx_hash")
        if not tx_hash:
            # A verdict row without a landed hash is the S-8 dead-hash
            # shape: never adopt 'settled' from a hash that may never
            # have sealed. Defer and let an operator look.
            logger.error(
                "Escrow settlement for job %s payment %s deferred %.0fs past bound; "
                "escrow reports %s but its tx hash is empty -- still deferring",
                job.id,
                payment.id,
                elapsed,
                state,
            )
            return False
        # Non-empty is not enough: the S-8 dead-hash shape is a hash that
        # is present on the row but never sealed in a block — and a
        # failed-sealed row carries a height but moved no value (#3049).
        # Adopt only once GET /rpc/transaction/{hash} proves confirmed+height.
        tx: dict[str, Any] | None = None
        seal_error: Exception | None = None
        try:
            tx = await self._rpc_client.get_transaction(tx_hash)
        # seal error captured — unsealed reads skip, never raise
        except Exception as e:  # noqa: BLE001
            seal_error = e
        if tx is None or not tx_sealed_for_money(tx):
            logger.error(
                "Escrow settlement for job %s payment %s deferred %.0fs past bound; "
                "escrow reports %s but tx %s %s -- still deferring",
                job.id,
                payment.id,
                elapsed,
                state,
                tx_hash,
                f"lookup failed ({seal_error})"
                if seal_error is not None
                else "is not found on the chain"
                if tx is None
                else f"is present but not sealed-for-money (status={tx.get('status')!r})",
            )
            return False
        if state != intended:
            # Reality wins: the row is authoritative for where the money
            # went, so a settled escrow is adopted even when it is not the
            # kind this sweep intended -- marking it 'failed' would strand
            # a settled escrow, deferring forever is noise.
            logger.error(
                "Escrow settlement for job %s payment %s: sweeper intended %s but "
                "the escrow reports %s -- adopting the row's verdict",
                job.id,
                payment.id,
                intended,
                state,
            )
        if not await self._adopt_escrow_verdict(session, job, payment, meta, escrow, now):
            logger.info(
                "Concurrent writer won before adopting escrow verdict for job %s",
                job.id,
            )
            return False
        logger.info(
            "Escrow settlement for job %s payment %s deferred %.0fs past bound; "
            "escrow read reports %s -- adopting the verdict",
            job.id,
            payment.id,
            elapsed,
            state,
        )
        return True

    async def _adopt_escrow_verdict(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        meta: dict[str, Any],
        escrow: dict[str, Any],
        now: datetime,
        from_statuses: frozenset[str] = _ESCROW_HELD_PAYMENT,
    ) -> bool:
        """Write the escrow row's own verdict onto job and payment.

        ``from_statuses`` is the payment-status CAS set — #5076's unheld
        verdict adoption passes ``{"pending", "expired"}``; every
        settlement-path caller keeps the escrow-held default."""
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        async with session.begin_nested():
            if escrow["state"] == "released":
                tx_hash = escrow.get("release_tx_hash")
                payment_values: dict[str, Any] = {
                    "status": "released",
                    "transaction_hash": payment.transaction_hash or tx_hash,
                    "released_at": payment.released_at or now,
                    "updated_at": now,
                    "meta_data": meta,
                }
                released_amount = escrow.get("released_amount")
                if released_amount is not None:
                    try:
                        payment_values["released_amount"] = Decimal(str(released_amount))
                    except (InvalidOperation, ValueError):
                        pass
                payment_ok = await self._cas_payment_status(
                    session,
                    payment.id,
                    from_statuses,
                    payment_values,
                )
                if not payment_ok:
                    return False
                job_ok = await self._cas_job_state(
                    session,
                    job.id,
                    frozenset({"COMPLETED", "FAILED", "CANCELED", "EXPIRED"}),
                    {
                        "state": "RELEASED",
                        "payment_status": "released",
                        "tx_hash": job.tx_hash or tx_hash,
                        "updated_at": now,
                    },
                )
                if not job_ok:
                    return False
            else:
                tx_hash = escrow.get("refund_tx_hash")
                payment_values = {
                    "status": "refunded",
                    "refund_transaction_hash": payment.refund_transaction_hash or tx_hash,
                    "refunded_at": payment.refunded_at or now,
                    "updated_at": now,
                    "meta_data": meta,
                }
                refunded_amount = escrow.get("refunded_amount")
                if refunded_amount is not None:
                    try:
                        payment_values["refunded_amount"] = Decimal(str(refunded_amount))
                    except (InvalidOperation, ValueError):
                        pass
                payment_ok = await self._cas_payment_status(
                    session,
                    payment.id,
                    from_statuses,
                    payment_values,
                )
                if not payment_ok:
                    return False
                job_ok = await self._cas_job_state(
                    session,
                    job.id,
                    frozenset({"FAILED", "CANCELED", "EXPIRED", "COMPLETED"}),
                    {
                        "state": "REFUNDED",
                        "payment_status": "refunded",
                        "refund_tx_hash": job.refund_tx_hash or tx_hash,
                        "updated_at": now,
                    },
                )
                if not job_ok:
                    return False
        return True
