"""Escrow release: acceptance window, disputes, release attempts, settlement"""

from __future__ import annotations


from aitbc_shared import JobPayment, PaymentEscrow
from datetime import UTC, datetime
from typing import Any, cast

from starlette.concurrency import run_in_threadpool
from sqlmodel import col, select, update


from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import NetworkError
from aitbc.network import AsyncAITBCHTTPClient

from ....custom_types import JobState
from ...infrastructure.domain.job import Job
from ...market.domain.gpu_market import GPURegistry, GPUBooking
from ..acceptance import (
    DISPUTED,
    HELD_STATES,
    META_DISPUTE_REASON,
    META_DISPUTED_AT,
    META_RELEASE_425_FIRST_AT,
    META_RELEASE_INFLIGHT_FIRST_AT,
    META_RELEASE_ATTEMPTS,
    META_RELEASE_BLOCKED_AT,
    PENDING_ACCEPTANCE,
    SETTLEMENT_FAILED,
    deadline_from,
    deadline_passed,
    max_release_425_seconds,
    max_release_attempts,
    opened_window,
)

from .payments_helpers import (
    _ops_error_types,
    _chain_settlement_inflight,
    _computation_is_correct,
    _find_http_status_error,
    _parse_settled_at,
    _reject_evm_coordinator_settlement,
    get_receipt_of_record,
)

from .payments_core import PaymentCoreMixin

logger = get_logger(__name__)


# #5099: return sentinel for an admitted-but-unsealed release leg. The mutation
# is in flight exactly once and a retry dedups to the same hash — a "not yet",
# not a failure, so the caller restores the attempt budget within a time bound
# instead of burning the cap on chain congestion alone.
class _ReleaseInflight:
    """Sentinel type for the admitted-but-unsealed release answer (#5099)."""


_RELEASE_INFLIGHT = _ReleaseInflight()


class PaymentReleaseMixin(PaymentCoreMixin):
    """Mixin: payment service methods (split from payments.py; pure code motion)."""

    def open_acceptance_window(self, job_id: str, payment_id: str, window_seconds: int) -> datetime | None:
        """Hold a completed job's escrow for the customer to review it (G3).

        Returns the deadline the hold expires at, or None when there is nothing to
        hold -- no such payment, or one that is not escrowed -- so the caller can
        report a settlement failure rather than assume the money is waiting.

        The escrow itself is untouched: the funds stay locked on-chain exactly as
        they were, and only the coordinator's view of what happens next changes.
        """
        payment = self.session.get(JobPayment, payment_id)
        if payment is None or payment.job_id != job_id or payment.status != "escrowed":
            return None
        now = datetime.now(UTC)
        new_meta = opened_window(payment.meta_data, window_seconds, now=now)
        # #1797: CAS the hold — two concurrent opens both read "escrowed";
        # only the writer whose UPDATE lands gets the window.
        won = self._cas_payment_transition(
            payment_id,
            {"escrowed"},
            {"status": PENDING_ACCEPTANCE, "meta_data": new_meta, "updated_at": now},
        )
        if not won:
            self.session.rollback()
            return None
        job = self.session.get(Job, job_id)
        if job is not None:
            job.payment_status = PENDING_ACCEPTANCE
            self.session.add(job)
        self.session.commit()
        self.session.refresh(payment)
        deadline = deadline_from(new_meta)
        logger.info("Payment %s held for acceptance on job %s until %s", payment_id, job_id, deadline)
        return deadline

    @staticmethod
    def dispute_gate_refusal(meta: dict[str, Any] | None, now: datetime | None = None) -> str | None:
        """Why a dispute is refused although the payment still awaits acceptance (#5183).

        None means no gate objection — the ordinary in-window dispute proceeds.
        The deadline check deliberately shares the sweeper's own semantics: a
        held payment carrying no readable deadline is treated as expired there,
        so it is treated as expired here rather than dispute-able.
        """
        if deadline_passed(meta, now):
            return "the review time has ended"
        if isinstance(meta, dict) and (meta.get(META_RELEASE_INFLIGHT_FIRST_AT) or meta.get(META_RELEASE_425_FIRST_AT)):
            return "a release of this payment is already in flight"
        return None

    def dispute_payment(self, client_id: str, job_id: str, payment_id: str, reason: str) -> bool:
        """Record a customer's rejection of the result (G3).

        The escrow deliberately stays locked. Refunding on the customer's word alone
        would be the mirror image of the problem an acceptance window exists to fix --
        one party settling in its own favour -- so an operator or arbiter rules on it.

        A-1 (Option B): when a dispute is filed, automatically schedule a spot-check
        re-execution so the dispute resolver has evidence rather than only the
        customer's word. The spot-check is best-effort — if the job is not
        deterministic or no eligible miner exists, the dispute still proceeds
        without it and the operator rules manually as before.
        """
        payment = self.session.get(JobPayment, payment_id)
        if payment is None or payment.job_id != job_id:
            return False
        self._require_owned_job(payment.job_id, client_id)
        if payment.status != PENDING_ACCEPTANCE:
            return False
        now = datetime.now(UTC)
        # #5183: the rejection right expires with the review window and while a
        # release is in flight. Past the deadline the sweeper may release at any
        # moment, so a dispute accepted then is inherently racy — and once a
        # release leg is admitted the provider's money is already on its way.
        # Either way the buyer would be told a dispute is open although the
        # payment can no longer be governed by it.
        if self.dispute_gate_refusal(payment.meta_data, now=now) is not None:
            return False
        meta = dict(payment.meta_data or {})
        meta[META_DISPUTE_REASON] = reason
        meta[META_DISPUTED_AT] = now.isoformat()
        # #1797: CAS the dispute — a second concurrent dispute (or a release
        # that already moved the row) makes rowcount 0 and loses.
        won = self._cas_payment_transition(
            payment_id,
            {PENDING_ACCEPTANCE},
            {"status": DISPUTED, "meta_data": meta, "updated_at": now},
        )
        if not won:
            self.session.rollback()
            return False
        job = self._require_owned_job(payment.job_id, client_id)
        job.payment_status = DISPUTED
        self.session.add(job)
        self.session.commit()
        self.session.refresh(payment)
        logger.info("Payment %s disputed on job %s: %s", payment_id, job_id, reason)
        # A-1: best-effort spot-check re-execution for dispute evidence.
        try:
            from ...infrastructure.services.spot_check import SpotCheckService

            spot = SpotCheckService(self.session).schedule_if_eligible(job)
            if spot is not None:
                logger.info("Scheduled spot-check %s for disputed job %s", spot.id, job.id)
        except _ops_error_types() as e:
            logger.warning("Spot-check scheduling failed for disputed job %s: %s", job.id, e)
        return True

    @staticmethod
    def _evidence_from_shadow(job_id: str, shadow: Job | None) -> dict[str, Any] | None:
        """Extract spot-check evidence from a shadow job row (#3866 shared by
        the single-job and batch evidence lookups)."""
        if not shadow:
            return None
        shadow_constraints = shadow.constraints or {}
        if not shadow_constraints.get("shadow_mode"):
            return None

        result = shadow_constraints.get("spot_check_result")
        if not result or not isinstance(result, dict):
            return None

        # Verify the record is actually for this shadow job and the original.
        if result.get("spot_check_job_id") != shadow.id:
            return None
        if result.get("original_job_id") != job_id:
            return None

        verdict = result.get("verdict")
        if verdict is None:
            # #5206: records stored before #5178 carry no verdict — only
            # match, false also when one output was empty. Judge them by the
            # stored lengths (present since the feature's first day): a zero
            # length means no comparison ever happened, and missing lengths
            # can prove nothing either — both fail closed toward the
            # operator, never against the provider.
            lengths = (result.get("original_output_length"), result.get("spot_output_length"))
            if 0 in lengths or not all(isinstance(x, int) for x in lengths):
                verdict = "not_comparable"
        return {
            "match": result.get("match"),
            "verdict": verdict,
            "original_output_hash": result.get("original_output_hash"),
            "spot_output_hash": result.get("spot_output_hash"),
            "original_output_length": result.get("original_output_length"),
            "spot_output_length": result.get("spot_output_length"),
            "spot_check_job_id": result.get("spot_check_job_id"),
            "completed_at": result.get("completed_at"),
        }

    def get_dispute_evidence(self, job_id: str) -> dict[str, Any] | None:
        """Return spot-check evidence for a disputed job, if any (A-1 / S-3).

        Called by the dispute resolver to surface automatic re-execution
        results alongside the operator's manual ruling.

        The evidence is read from the completed, server-created shadow job
        (``spot_check_for`` points to the original). Client-supplied values on
        the original job's ``constraints`` are never trusted, so forged
        ``spot_check_result`` records cannot drive refunds or bond slashing.
        """
        job = self.session.get(Job, job_id)
        if job is None:
            return None

        # Find the completed shadow re-run created by SpotCheckService.
        shadow = (
            self.session.execute(
                select(Job)
                .where(Job.constraints["spot_check_for"].as_string() == job.id)
                .where(Job.state == "COMPLETED")
                .order_by(Job.requested_at.desc())  # type: ignore[attr-defined]
            )
            .scalars()
            .first()
        )
        return self._evidence_from_shadow(job.id, shadow)

    def get_dispute_evidence_map(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Batched ``get_dispute_evidence`` (#3866 MEM-ADMIN-ADJUDICATE-1).

        One shadow-job query covers the whole id set instead of one query per
        job. Returns ``{job_id: evidence}`` only for jobs that have usable
        evidence; callers treat a missing key exactly like a ``None`` from
        ``get_dispute_evidence``. Like the single-job path, only completed,
        server-created shadow jobs whose ``spot_check_result`` verifies
        against this shadow and the original are trusted.
        """
        if not job_ids:
            return {}

        # Latest completed shadow per original job: order globally by
        # requested_at desc and keep the first shadow seen for each
        # ``spot_check_for`` — the same row the single-job query's
        # ``.first()`` would pick.
        shadows = (
            self.session.execute(
                select(Job)
                .where(Job.constraints["spot_check_for"].as_string().in_(job_ids))
                .where(Job.state == "COMPLETED")
                .order_by(Job.requested_at.desc())  # type: ignore[attr-defined]
            )
            .scalars()
            .all()
        )
        wanted = set(job_ids)
        latest_shadow: dict[str, Job] = {}
        for shadow in shadows:
            original_id = (shadow.constraints or {}).get("spot_check_for")
            if original_id in wanted and original_id not in latest_shadow:
                latest_shadow[original_id] = shadow

        evidence: dict[str, dict[str, Any]] = {}
        for job_id in wanted:
            entry = self._evidence_from_shadow(job_id, latest_shadow.get(job_id))
            if entry is not None:
                evidence[job_id] = entry
        return evidence

    def _get_receipt_of_record(self, job: Job | None) -> dict[str, Any] | None:
        """Return the canonical receipt for a job.

        The ``Job`` row's ``receipt`` JSON may lag the ``jobreceipt`` table (JSON
        ``MutableDict`` does not always track in-place updates, and the row may be
        written before ZK fields are added). Prefer ``JobReceipt.payload`` when a
        ``receipt_id`` is present; fall back to the denormalised ``Job.receipt``.
        """
        return get_receipt_of_record(self.session, job)

    def _release_attempts_exhausted(
        self,
        payment: JobPayment,
        job_id: str,
        payment_id: str,
        meta: dict[str, Any],
        attempts: int,
    ) -> bool:
        """Move the payment to settlement_failed once release retries hit the bound."""
        if attempts < max_release_attempts():
            return False
        now = datetime.now(UTC)
        meta[META_RELEASE_BLOCKED_AT] = now.isoformat()
        # #1797: CAS — the terminal write must not clobber a row a concurrent
        # op already settled. Losing means the release stops either way.
        won = self._cas_payment_transition(
            payment_id,
            HELD_STATES,
            {"status": SETTLEMENT_FAILED, "meta_data": meta, "updated_at": now},
        )
        if not won:
            self.session.rollback()
            return True
        stuck_job = self.session.get(Job, job_id)
        if stuck_job is not None:
            stuck_job.payment_status = SETTLEMENT_FAILED
            self.session.add(stuck_job)
        self.session.commit()
        logger.critical(
            "Escrow release for job %s payment %s failed %s times; marking settlement_failed "
            "and stopping automatic retries (refund and the admin retry route still work)",
            job_id,
            payment_id,
            attempts,
        )
        return True

    def _release_deferral_within_bound(
        self,
        meta: dict[str, Any],
        job_id: str,
        payment_id: str,
        marker_key: str,
        now: datetime | None = None,
    ) -> bool:
        """Whether a 'not yet' deferral streak may still restore the budget.

        Stamps the first deferral into ``marker_key`` on first sight so a
        streak that never ends cannot suspend the attempt cap forever: inside
        the bound this returns True and the caller restores the spent attempt;
        past it this logs an error naming the job and payment and returns
        False so the normal attempt cap applies and the payment can still go
        terminal.
        """
        now = now or datetime.now(UTC)
        first_at: datetime | None = None
        raw = meta.get(marker_key)
        if raw is not None:
            try:
                first_at = datetime.fromisoformat(str(raw))
                if first_at.tzinfo is None:
                    first_at = first_at.replace(tzinfo=UTC)
            except (TypeError, ValueError):
                # A marker that can no longer be parsed cannot be trusted to
                # time the streak either. Restamping `now` here would turn a
                # corrupted clock into a fresh bound (fail-open); the attempt
                # stays spent instead and the corrupt value is kept in meta
                # as evidence rather than silently rewritten.
                logger.error(
                    "Escrow release for job %s payment %s carries an unparseable "
                    "deferral marker %s=%r; the streak cannot be timed, so the "
                    "release attempt stays spent",
                    job_id,
                    payment_id,
                    marker_key,
                    raw,
                )
                return False
        if first_at is None:
            first_at = now
            meta[marker_key] = now.isoformat()
        elapsed = (now - first_at).total_seconds()
        limit = max_release_425_seconds()
        if elapsed <= limit:
            return True
        logger.error(
            "Escrow release for job %s payment %s deferred under %s "
            "for %.0fs -- past the %ss bound; the release attempt stays spent "
            "and the normal attempt cap now applies",
            job_id,
            payment_id,
            marker_key,
            elapsed,
            limit,
        )
        return False

    def _release_425_within_bound(
        self,
        meta: dict[str, Any],
        job_id: str,
        payment_id: str,
        now: datetime | None = None,
    ) -> bool:
        """The 425 'lock not sealed yet' deferral streak, against the shared bound."""
        return self._release_deferral_within_bound(meta, job_id, payment_id, META_RELEASE_425_FIRST_AT, now)

    def _release_inflight_within_bound(
        self,
        meta: dict[str, Any],
        job_id: str,
        payment_id: str,
        now: datetime | None = None,
    ) -> bool:
        """The inflight 'admitted, awaiting seal' deferral streak, against the shared bound.

        Same bound as 425 deliberately: the mempool TTL is one hour, so an
        envelope still unsealed after six hours is dropped, not slow -- the
        normal cap applies and the payment can still reach terminal.
        """
        return self._release_deferral_within_bound(meta, job_id, payment_id, META_RELEASE_INFLIGHT_FIRST_AT, now)

    async def _persist_deferral_meta(
        self,
        payment: JobPayment,
        payment_id: str,
        meta: dict[str, Any],
    ) -> None:
        """CAS-write the deferral meta while the row is held, then commit.

        #1797: the CAS arbiter — only write the meta while the row is still
        held; a settled row keeps its own meta. #1824: the deferral exits
        return without any other commit, so an uncommitted write here would
        silently drop the restored attempt count and the streak marker — the
        bound's clock would never start.
        """
        await run_in_threadpool(
            self._cas_payment_transition,
            payment_id,
            HELD_STATES,
            {"meta_data": meta, "updated_at": datetime.now(UTC)},
        )
        await run_in_threadpool(self.session.commit)
        await run_in_threadpool(self.session.refresh, payment)

    async def _release_deferral_exit(
        self,
        submitted: Any,
        payment: JobPayment,
        job_id: str,
        payment_id: str,
        meta: dict[str, Any],
        attempts: int,
    ) -> bool:
        """True when the chain answer was a 'not yet' deferral, fully handled.

        Both deferral kinds restore the attempt budget within their streak's
        time bound — burning the cap on a not-yet is how chain congestion alone
        used to strand a payment terminally (#5099):

        - 425 'lock not yet sealed': the lock tx has not landed. Time-bounded
          so a dropped lock cannot suspend the cap forever.
        - inflight (admitted but unsealed, #4491): the mutation is in flight
          exactly once and a retry dedups to the same hash. The answer also
          proves the lock sealed, so any 425 streak in progress ends here.
        """
        if submitted is None:
            if self._release_425_within_bound(meta, job_id, payment_id):
                meta[META_RELEASE_ATTEMPTS] = attempts
            await self._persist_deferral_meta(payment, payment_id, meta)
            return True
        if isinstance(submitted, _ReleaseInflight):
            if self._release_inflight_within_bound(meta, job_id, payment_id):
                meta[META_RELEASE_ATTEMPTS] = attempts
            meta.pop(META_RELEASE_425_FIRST_AT, None)
            await self._persist_deferral_meta(payment, payment_id, meta)
            return True
        return False

    def _build_release_body(self, reason: str | None, payment: JobPayment, job: Job | None) -> dict[str, Any]:
        release_body: dict[str, Any] = {"reason": reason or "Job completed successfully"}
        meta = payment.meta_data or {}
        if meta.get("energy_is_protected"):
            release_body["energy_is_protected"] = True
            release_body["energy_quote"] = meta.get("energy_quote")
            release_body["energy_quote_digest"] = meta.get("energy_quote_digest")
        # #687: hand the signed receipt of record to the node so the release can
        # seal its RECEIPT_CLAIM — the claim tx carries the record, so apply
        # materialises the receipt row deterministically on every node.
        if job is not None:
            receipt = self._get_receipt_of_record(job)
            if receipt and receipt.get("receipt_id"):
                release_body["receipt"] = receipt
        return release_body

    def _record_release_outcome(
        self,
        payment: JobPayment,
        job: Job,
        payment_id: str,
        job_id: str,
        release_data: dict[str, Any],
    ) -> bool:
        # S-10: a release answer carrying no settlement hash is a claim without
        # proof -- stamping "released" here is what produced a false-paid row
        # for a job the chain never settled. Mark the payment settlement_failed
        # instead: it leaves every sweeper's held set (no automatic re-release)
        # but stays inside REFUNDABLE_STATES, so the manual refund path and the
        # admin retry-release route still reach it. The attempt was already
        # counted by release_payment -- unlike a 425 deferral, this answer is
        # definitive and is not refunded from the retry budget.
        # #1797: the attempt bump and any 425 marker writes went through bulk
        # UPDATEs (synchronize_session=False), so the ORM object is stale —
        # reload before merging meta or the refresh would drop them.
        self.session.refresh(payment)
        tx_hash = release_data.get("tx_hash") or release_data.get("transaction_hash")
        if not tx_hash:
            meta = dict(payment.meta_data or {})
            meta[META_RELEASE_BLOCKED_AT] = datetime.now(UTC).isoformat()
            now = datetime.now(UTC)
            won = self._cas_payment_transition(
                payment_id,
                HELD_STATES,
                {"status": SETTLEMENT_FAILED, "meta_data": meta, "updated_at": now},
            )
            if not won:
                self.session.rollback()
                return False
            if job is not None:
                job.payment_status = SETTLEMENT_FAILED
                self.session.add(job)
            self.session.commit()
            logger.critical(
                "Escrow release for job %s payment %s returned no settlement hash; "
                "marked settlement_failed -- verify the chain before any manual settle",
                job_id,
                payment_id,
            )
            return False
        # Prefer the settlement time the chain reports. On a reconciliation
        # retry that is the original settlement, not this retry, so the payment
        # keeps the time the provider was actually paid.
        settled_at = _parse_settled_at(release_data.get("released_at")) or datetime.now(UTC)
        now = datetime.now(UTC)
        # #1797: CAS the terminal write — a concurrent refund/dispute that
        # already moved the row makes rowcount 0 and this outcome is dropped.
        won = self._cas_payment_transition(
            payment_id,
            HELD_STATES,
            {
                "status": "released",
                "released_at": settled_at,
                "updated_at": now,
                "transaction_hash": tx_hash,
            },
        )
        if not won:
            self.session.rollback()
            logger.warning(
                "Release outcome for job %s payment %s lost the status CAS; the row already moved -- chain says tx %s",
                job_id,
                payment_id,
                tx_hash,
            )
            return False
        self.session.refresh(payment)
        payment.released_at = settled_at
        payment.updated_at = now
        if job is not None:
            job.payment_status = "released"
            self.session.add(job)
        escrow = self.session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment_id)).scalars().first()
        if escrow:
            escrow.is_released = True
            escrow.released_at = settled_at
        self._release_gpu_if_rental(job)
        self.session.commit()
        logger.info("Released payment %s for job %s", payment_id, job_id)
        return True

    async def _submit_release(
        self,
        client: AsyncAITBCHTTPClient,
        payment: JobPayment,
        job: Job,
        payment_id: str,
        job_id: str,
        reason: str | None,
    ) -> bool | None | _ReleaseInflight:
        """Submit the on-chain release. Returns True settled, False failed on a
        definitive non-425 answer, None when the node answered 425 'lock not
        sealed yet' -- a 'not yet', not a failure -- and the _RELEASE_INFLIGHT
        sentinel when the leg was admitted but has not sealed (#4491): also a
        'not yet', since the mutation is in flight exactly once and retrying
        only dedups to the same hash. Transport errors and
        ambiguous post-send failures (no response received) are re-raised so
        the caller can keep the 425-deferral marker: an unreachable node says
        nothing about the lock, so it must not end the deferral streak."""
        try:
            release_body = await run_in_threadpool(self._build_release_body, reason, payment, job)
            release_data = await client.post(
                f"{self.blockchain_rpc_url}/rpc/escrow/{job_id}/release",
                json=release_body,
                headers=self._settlement_headers(),
            )
            # An admitted-but-unsealed leg (#4491 inflight, HTTP 202) is a
            # normal pending-seal state, not a failure: the mutation is in
            # flight exactly once and a retry dedups to the same hash.
            # ERROR here fires AITBCJournalErrors on every routine release
            # (#4920); WARNING keeps it visible without paging anyone.
            if _chain_settlement_inflight(release_data):
                logger.warning(
                    "Escrow release for job %s admitted but not yet sealed (%s); payment %s stays escrowed",
                    job_id,
                    release_data.get("message"),
                    payment_id,
                )
                return _RELEASE_INFLIGHT
            # The RPC reports success only once the ESCROW_RELEASE transaction is
            # accepted on-chain. Leave the payment escrowed otherwise, so it can be
            # retried rather than recorded as paid with no settlement behind it.
            if release_data.get("success") is False or release_data.get("settlement_status") == "unsettled":
                logger.error(
                    "Escrow release for job %s was not settled on-chain (%s); payment %s stays escrowed",
                    job_id,
                    release_data.get("message"),
                    payment_id,
                )
                return False
            # A response claiming settlement without a hash is a claim without
            # proof (S-10): _record_release_outcome records it as
            # settlement_failed, never released, and returns False.
            return await run_in_threadpool(self._record_release_outcome, payment, job, payment_id, job_id, release_data)
        except NetworkError as e:
            status_error = _find_http_status_error(e)
            if status_error is not None and status_error.response.status_code == 425:
                logger.info(
                    "Escrow release for job %s refused: lock not yet sealed (HTTP 425); payment %s stays escrowed",
                    job_id,
                    payment_id,
                )
                return None
            if status_error is not None:
                logger.error("Failed to release payment: %s", e)
                return False
            # No response was received -- a transport failure or an ambiguous
            # post-send error. Re-raise: the caller clears the 425-deferral
            # marker only on a definitive answer, and this error is none.
            raise

    def _end_425_streak(self, payment_id: str, meta: dict[str, Any]) -> None:
        """End the 425-deferral streak on a definitive non-425 outcome.

        The marker anchors the bound's clock only while 425s actually keep
        arriving. A guard refusal or a definitive submit answer ends the
        streak locally, so leaving the marker would let stale time poison
        the next streak -- the first 425 after the blocker clears would
        measure elapsed from the old stamp and count as instantly
        past-bound. Transport errors and raised exceptions are *no* answer
        and deliberately do not come through here.
        """
        inflight_gone = meta.pop(META_RELEASE_INFLIGHT_FIRST_AT, None) is not None
        if meta.pop(META_RELEASE_425_FIRST_AT, None) is not None or inflight_gone:
            # #1797: meta-only write by id — deliberately NOT status-gated:
            # this runs after the outcome write, so the row is often already
            # terminal (released/settlement_failed) and the stale deferral
            # marker still has to come off.
            self.session.execute(
                update(JobPayment)
                .where(col(JobPayment.id) == payment_id)
                .values(meta_data=meta, updated_at=datetime.now(UTC))
                .execution_options(synchronize_session=False)
            )
            self.session.commit()

    async def _claim_release_attempt(
        self,
        payment: JobPayment,
        job_id: str,
        payment_id: str,
    ) -> tuple[dict[str, Any], int] | None:
        """Count one release attempt under the status CAS (#1797).

        Returns ``(meta, attempts)`` when the attempt was claimed, or None
        when the retry bound moved the payment to settlement_failed or a
        concurrent op already took the row out of the held set."""
        meta = dict(payment.meta_data or {})
        attempts = int(meta.get(META_RELEASE_ATTEMPTS) or 0)
        if await run_in_threadpool(self._release_attempts_exhausted, payment, job_id, payment_id, meta, attempts):
            return None
        meta[META_RELEASE_ATTEMPTS] = attempts + 1
        # The bump must not land on a row that already left the held set
        # (released/refunded by a concurrent op).
        won = await run_in_threadpool(
            self._cas_payment_transition,
            payment_id,
            HELD_STATES,
            {"meta_data": meta, "updated_at": datetime.now(UTC)},
        )
        if not won:
            await run_in_threadpool(self.session.rollback)
            return None
        # #1824: the CAS UPDATE is uncommitted work, and every non-settling
        # exit below (guard refusal, 425 deferral, transport error) returns
        # without committing -- without this the attempt bump rolls back with
        # the session and META_RELEASE_ATTEMPTS never persists, leaving the
        # retry bound and the 425 window unreachable. Commit the claim now so
        # the attempt is durable no matter which exit the release takes.
        await run_in_threadpool(self.session.commit)
        # The bulk UPDATE bypassed the ORM — reload so later readers (and the
        # 425-marker bookkeeping) see the attempt count that landed.
        await run_in_threadpool(self.session.refresh, payment)
        return meta, attempts

    async def release_payment(self, client_id: str, job_id: str, payment_id: str, reason: str | None = None) -> bool:
        """Release payment from escrow to miner using the blockchain escrow contract."""
        payment = await run_in_threadpool(self.session.get, JobPayment, payment_id)
        if payment is None or payment.job_id != job_id:
            return False
        await run_in_threadpool(self._require_owned_job, payment.job_id, client_id)
        # #3070 CRIT-2: an EVM rental payment has no coordinator escrow to
        # release — settlement is participant-only on-chain. 409 before the
        # state check so even a `disputed` EVM row cannot reach the escrow
        # release path.
        _reject_evm_coordinator_settlement(payment)
        # G3: "pending_acceptance" and "disputed" are escrowed money under another
        # name -- the funds are still locked -- so a release from either is the same
        # on-chain operation. Anything outside HELD_STATES has already settled.
        if payment.status not in HELD_STATES:
            return False
        # #5205: a stored operator refund decision owns the row — the money is
        # the buyer's by ruling, and every way of releasing must respect it,
        # not just the acceptance sweeper. Refuse BEFORE the attempt budget is
        # claimed: a decision-blocked release is not a release failure and must
        # not walk the row toward settlement_failed. The operator withdraws a
        # decision refused for good through the admin route; withdrawn
        # decisions are inactive here by construction.
        from .payments_refund import active_refund_decision

        if active_refund_decision(payment.meta_data) is not None:
            logger.error(
                "Escrow release blocked for job %s payment %s: an operator refund decision is stored — finish the refund or withdraw the decision",
                job_id,
                payment_id,
            )
            return False
        # A held payment that keeps failing release is retried by every sweeper at
        # every interval forever. Count attempts in meta_data (reassigned, not
        # mutated -- the column is plain JSON) and, past the bound, move the
        # payment to `settlement_failed` so no automatic path picks it up again.
        # The escrow stays funded and refundable; an operator resets the counter
        # through the admin retry-release route once the blocker is fixed.
        claimed = await self._claim_release_attempt(payment, job_id, payment_id)
        if claimed is None:
            return False
        meta, attempts = claimed
        job = await run_in_threadpool(self.session.get, Job, job_id)
        if job is None:
            logger.error("Escrow release blocked for job %s: job not found", job_id)
            await run_in_threadpool(self._end_425_streak, payment_id, meta)
            return False
        if job.state != JobState.completed.value:
            logger.error(
                "Escrow release blocked for job %s payment %s: job state is %s, expected %s",
                job_id,
                payment_id,
                job.state,
                JobState.completed.value,
            )
            await run_in_threadpool(self._end_425_streak, payment_id, meta)
            return False
        receipt = await run_in_threadpool(self._get_receipt_of_record, job)
        if not _computation_is_correct(receipt, job):
            logger.error(
                "Escrow release blocked for job %s payment %s: computation not attested (zk_status=%s, computation_correct=%s)",
                job_id,
                payment_id,
                receipt.get("zk_status") if receipt else None,
                receipt.get("computation_correct") if receipt else None,
            )
            await run_in_threadpool(self._end_425_streak, payment_id, meta)
            return False
        try:
            # Resolve via the facade module: tests patch ``payments.AsyncAITBCHTTPClient``.
            from . import payments as _pm

            client = _pm.AsyncAITBCHTTPClient(timeout=30.0, api_key=self.blockchain_rpc_api_key)
            submitted = await self._submit_release(client, payment, job, payment_id, job_id, reason)
            # A 'not yet' deferral (425 lock-unsealed, or inflight admitted-but-
            # unsealed) restores the attempt budget within its streak bound and
            # exits False — see _release_deferral_exit for the full contract.
            if await self._release_deferral_exit(submitted, payment, job_id, payment_id, meta, attempts):
                return False
            # True or False: both are definitive answers (False can only be an
            # HTTP answer that was not 425 -- transport errors re-raise below),
            # so the deferral streak is over and the marker is cleared. Read
            # the ORM copy: _record_release_outcome may have just merged
            # reinvest keys into it that the local `meta` does not have.
            await run_in_threadpool(self._end_425_streak, payment_id, dict(payment.meta_data or {}))
            # Past the deferral exit the answer is definitive — True or False.
            return cast(bool, submitted)
        except _ops_error_types() as e:
            # No definitive outcome (transport failure, ambiguous post-send
            # error): the attempt already counted, but the 425-deferral marker
            # must survive -- an unreachable node is not proof the streak
            # ended, and clearing the marker would restart the bound's clock.
            logger.error("Error releasing payment: %s", e)
            return False

    def _release_gpu_if_rental(self, job: Job) -> None:
        """Mark a rented GPU and its booking as completed/finished when payment is released.

        This is intentionally idempotent: repeated releases only update rows if the
        job is a GPU rental and the booking is still active.
        """
        payload = job.payload or {}
        if payload.get("type") != "gpu_compute":
            return
        gpu_id = payload.get("gpu_id")
        if not gpu_id:
            return
        gpu = self.session.get(GPURegistry, gpu_id)
        if gpu and gpu.status == "booked":
            gpu.status = "available"
            self.session.add(gpu)
        booking = (
            self.session.execute(select(GPUBooking).where(GPUBooking.job_id == job.id, GPUBooking.status == "active").limit(1))
            .scalars()
            .first()
        )
        if booking:
            booking.status = "completed"
            booking.end_time = datetime.now(UTC)
            self.session.add(booking)
