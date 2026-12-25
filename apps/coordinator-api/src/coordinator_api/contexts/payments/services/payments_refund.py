"""Escrow refund: on-chain refund submission and state reconciliation"""

from __future__ import annotations

import httpx

from aitbc_shared import JobPayment, PaymentEscrow
from datetime import UTC, datetime

from fastapi import HTTPException, status
from starlette.concurrency import run_in_threadpool
from sqlmodel import col, select, update
from sqlalchemy import func
from sqlalchemy.engine import Engine
from typing import cast


from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import NetworkError
from aitbc.network import AsyncAITBCHTTPClient

from ....custom_types import JobState
from ...infrastructure.domain.job import Job
from ..acceptance import (
    HELD_STATES,
    REFUNDABLE_STATES,
)

from .payments_helpers import (
    _ops_error_types,
    _chain_settlement_inflight,
    _find_http_status_error,
    _lookup_chain_lock,
    _lookup_chain_refund,
    _reject_evm_coordinator_settlement,
)

from .payments_core import PaymentCoreMixin

logger = get_logger(__name__)


class RefundInflight:
    """The chain admitted the refund leg but it has not sealed yet (#5110).

    Carries the chain's inflight payload so the refund route can answer 202
    truthfully. Deliberately **falsy**: for every money-movement caller
    (sweepers, admin adjudication, the dispute resolver) an unsealed leg is
    "not settled yet" — exactly the semantics the pre-#5110 plain ``False``
    carried — so legacy truthiness checks keep working unchanged, while the
    route can ``isinstance``-detect it and answer 202 with the hash instead
    of a memoized 400.
    """

    def __init__(self, job_id: str, payload: dict) -> None:
        self.job_id = job_id
        self.payload = payload

    def __bool__(self) -> bool:
        return False


# Result payload ``status`` values that report the job produced no usable
# output. The miner posts ``{"status": "failed", "error": ...}`` through the
# /result endpoint; storing that payload must not count as delivery for the
# refund gate (#2244).
_FAILED_RESULT_STATUSES = frozenset({"failed", "failure", "error"})

# Keys of the miner result body (``JobSubmitResultBody``) that carry usable
# client output. A failure marker alongside one of these is a partial result
# and still counts as delivered.
_RESULT_OUTPUT_KEYS = ("output", "result", "response", "text", "transcription", "stdout")


def active_refund_decision(meta: dict | None) -> dict | None:
    """#5205: the stored operator refund decision that still owns the row —
    a dict without ``withdrawn_at``. The withdraw mechanism keeps the
    decision as audit evidence, so readers everywhere must go through this
    helper rather than key-checking ``refund_decision`` directly."""
    decision = (meta or {}).get("refund_decision")
    if isinstance(decision, dict) and not decision.get("withdrawn_at"):
        return decision
    return None


async def finish_refund_decision(session, job, payment, decision: dict) -> str:
    """#5205: re-drive a decided refund; returns the counts key for the
    outcome — shared by the acceptance sweeper and the settlement
    reconciler so both finish the refund the same way.

    True means the refund is recorded (settled or adopted); the
    RefundInflight sentinel and a definitive refusal both leave the row
    held — the money moving nowhere is the correct error side, and the
    next pass tries again. Extracted from the acceptance sweeper.
    """
    from .payments import PaymentService

    _OPS = _ops_error_types()
    try:
        refunded = await PaymentService(session).refund_payment(
            job.client_id,
            job.id,
            payment.id,
            str(decision.get("reason") or "refund decided"),
            is_admin=True,
        )
    except _OPS as e:
        logger.error("Refund-decision re-drive raised for job %s: %s", job.id, e)
        return "failed"
    if refunded is True:
        logger.info("Finished the decided refund for job %s", job.id)
        return "refunded"
    logger.warning(
        "Could not finish the decided refund for job %s (%s); retrying next sweep",
        job.id,
        "deferred" if isinstance(refunded, RefundInflight) else "failed",
    )
    return "deferred" if isinstance(refunded, RefundInflight) else "failed"


def _is_failure_result(result: dict) -> bool:
    """True when a stored result payload reports failure with no usable output."""
    has_output = any(result.get(key) for key in _RESULT_OUTPUT_KEYS)
    if has_output:
        return False
    status_value = result.get("status")
    if isinstance(status_value, str) and status_value.strip().lower() in _FAILED_RESULT_STATUSES:
        return True
    # An error-only report (``{"error": ...}`` with no status field) carries no
    # output the client can use either.
    return bool(result.get("error"))


def _result_is_delivered(job: Job) -> bool:
    """Whether the job's stored result counts as delivered output.

    A miner-reported failure is stored as ``{"status": "failed", "error": ...}``
    and delivers nothing the client can use; treating any truthy
    ``job.result`` as delivery blocked the customer's own refund on exactly
    those jobs (#2244). A failure marker that rode along with real output
    (partial result) still counts as delivered — the anti-double-spend gate
    errs toward blocking.
    """
    result = job.result
    if isinstance(result, dict) and _is_failure_result(result):
        return False
    if result:
        return True
    return job.state == JobState.completed


def _is_market_host_rail(job: Job, payment: JobPayment | None = None) -> bool:
    """#2970/#5137: whether the job row is a market-host escrow rail.

    Hosted IPFS rentals register a coordinator row carrying
    ``payload.source == "market_host"`` purely as the accounting mirror of
    the escrow lock; the row is excluded from miner dispatch, so it never
    carries a result and the delivery gate can never fire for it.

    #5137: the informal ``source`` marker is client-shaped and can simply
    be left out — the recognition that cannot be omitted is the
    ``market_job_id`` binding. The funding validation refuses a
    ``payment_data.market_job_id`` the job payload does not declare, and
    the server-side lock rebuild binds the buyer signature to the same
    field, so a coordinator-funded rental escrow exists only with the
    binding present in the job payload AND the payment meta. A lock
    submitted outside the funding flow creates no payment row at all, so
    every row reachable here carries the evidence when the rental is real.
    """
    payload = job.payload or {}
    if payload.get("source") == "market_host":
        return True
    if payload.get("market_job_id"):
        return True
    if payment is not None:
        meta = payment.meta_data
        if isinstance(meta, dict) and meta.get("market_job_id"):
            return True
    return False


def _guard_self_serve_refund(job: Job, payment: JobPayment, *, is_admin: bool) -> None:
    """Raise 403 where a non-operator money-moving refund must not execute.

    Two independent refusals: the market_host rail gate (#5077 — settlement
    of these rows is market-owned end-to-end, and a coordinator-side refund
    corrupts the market's accounting at ANY delivery state) and the
    delivery gate (refunding after delivery or in a non-escrowed held state
    is an arbiter call). The already-refunded reconcile pass moves no money
    and stays open for both, as does the operator admin path.
    """
    if not is_admin and payment.status != "refunded" and _is_market_host_rail(job, payment):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "market host rentals settle through the market: cancel the market job "
                "or open a dispute there; refunds at this stage need an operator"
            ),
        )
    delivered = _result_is_delivered(job)
    if not is_admin and payment.status != "refunded" and (payment.status != "escrowed" or delivered):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="the result has been delivered or is under dispute; refunds at this stage need an operator",
        )


def _upstream_error_detail(status_error: httpx.HTTPStatusError) -> str | None:
    """Best-effort extraction of the node's ``detail`` message."""
    try:
        body = status_error.response.json()
    except ValueError:
        return None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail[:300]
    return None


class PaymentRefundMixin(PaymentCoreMixin):
    """Mixin: payment service methods (split from payments.py; pure code motion)."""

    def _cancel_live_job_for_refund(self, job: Job, *, allow_completed: bool) -> None:
        """#3067: transition a live job terminal BEFORE the chain refund.

        The chain refund is irreversible; the local cancel must land first so
        a miner result submission that already passed its RUNNING check loses
        its completion CAS instead of overwriting CANCELED back to COMPLETED
        and delivering unpaid work. QUEUED/RUNNING → CANCELED is a conditional
        UPDATE — the same discipline the miner side now uses, so exactly one
        of {refund, completion} wins. A job that completed with delivered
        output in the gap closes the self-serve refund window; admin refunds
        are deliberate and proceed.
        """
        # Independent commit on its own connection: the cancel must be durable
        # BEFORE the chain refund, and it must not fold into a later session
        # commit that could carry unrelated writes.
        engine = cast(Engine, self.session.get_bind())
        with engine.begin() as conn:
            conn.execute(
                update(Job)
                .where(
                    col(Job.id) == job.id,
                    col(Job.state).in_((JobState.queued.value, JobState.running.value)),
                )
                .values(
                    state=JobState.canceled.value,
                    error=func.coalesce(col(Job.error), "job canceled: escrow refunded"),
                )
            )
        self.session.refresh(job)
        if job.state == JobState.completed and _result_is_delivered(job) and not allow_completed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="the result has been delivered or is under dispute; refunds at this stage need an operator",
            )

    def _mark_refunded(
        self,
        payment: JobPayment,
        job: Job,
        payment_id: str,
        refund_tx_hash: str | None,
    ) -> bool:
        # #1797: CAS the refund mark — a concurrent release that already
        # settled the row must not be overwritten by a stale refund write.
        # "refunded" is allowed through: the reconcile path re-marks an
        # already-refunded row to repair its hash cache, and the write is
        # idempotent there.
        now = datetime.now(UTC)
        won = self._cas_payment_transition(
            payment_id,
            REFUNDABLE_STATES | {"refunded"},
            {
                "status": "refunded",
                "refunded_at": now,
                "updated_at": now,
                "refund_transaction_hash": refund_tx_hash,
            },
        )
        if not won:
            self.session.rollback()
            logger.warning("Refund mark for payment %s lost the status CAS; row already moved", payment_id)
            return False
        self.session.refresh(payment)
        job.payment_status = payment.status
        # A refunded escrow will never pay out, so a job that is still live
        # must die with it — otherwise the assigned miner's later submission
        # passes the assignment/running checks, stores a result nobody paid
        # for, and the client keeps the output for free.
        if job.state in {JobState.queued, JobState.running}:
            job.state = JobState.canceled
            job.error = job.error or "job canceled: escrow refunded"
        self.session.add(job)
        escrow = self.session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment_id)).scalars().first()
        if escrow:
            escrow.is_refunded = True
            escrow.is_active = False
            escrow.refunded_at = datetime.now(UTC)
        self.session.commit()
        return True

    async def _fetch_escrow_state(self, client: AsyncAITBCHTTPClient, job_id: str) -> tuple[str | None, bool]:
        """Return (on-chain escrow state, escrow-missing) for the job."""
        try:
            escrow_info = await client.get(f"{self.blockchain_rpc_url}/rpc/escrow/{job_id}")
            return (escrow_info.get("state") if isinstance(escrow_info, dict) else None), False
        except NetworkError as e:
            cause = e.__cause__
            if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code == 404:
                return None, True
            logger.error("Could not fetch escrow state for %s: %s", job_id, e)
            raise

    async def _reconcile_refund_state(
        self,
        client: AsyncAITBCHTTPClient,
        payment: JobPayment,
        job: Job,
        payment_id: str,
        job_id: str,
    ) -> bool | None:
        """Resolve a refund against the on-chain escrow state.

        Returns True when the refund was recorded locally (unbacked or already
        refunded on-chain), False when the escrow settled and cannot refund, and
        None when a real refund transaction still has to be submitted.
        """
        # Check whether the on-chain escrow is already in a final state.
        escrow_state, escrow_not_found = await self._fetch_escrow_state(client, job_id)

        # H1: unbacked escrow guard. A payment row may be 'escrowed' but the
        # ESCROW_LOCK transaction was never persisted on-chain. No funds moved,
        # so the safe recovery is to mark it refunded and stop retrying.
        # The correct check is whether an ESCROW_LOCK tx exists on-chain, not
        # whether the payment has been released (transaction_hash is a release hash).
        # Only run this for held states; a 'pending' payment has no lock by construction.
        if (
            payment.status in HELD_STATES
            and escrow_not_found
            and not await _lookup_chain_lock(self.blockchain_rpc_url, client, job_id)
        ):
            logger.warning(
                "Escrow for job %s not found on-chain and payment %s has no lock tx; "
                "treating as unbacked escrow and marking refunded",
                job_id,
                payment_id,
            )
            marked = await run_in_threadpool(self._mark_refunded, payment, job, payment_id, None)
            if marked:
                logger.info("Marked unbacked payment %s as refunded for job %s", payment_id, job_id)
            return marked

        if escrow_state == "refunded":
            # B-residue: do not trust a pre-5b0455921 local SHA-256 string.
            # Only accept the DB marker when the same hash is visible on-chain.
            chain_refund_hash = await _lookup_chain_refund(self.blockchain_rpc_url, client, job_id)
            if chain_refund_hash:
                marked = await run_in_threadpool(self._mark_refunded, payment, job, payment_id, chain_refund_hash)
                if marked:
                    logger.info("Marked payment %s as refunded (escrow already refunded) for job %s", payment_id, job_id)
                return marked
            # No on-chain refund exists yet; fall through to submit a real one.

        if escrow_state in {"released", "expired"}:
            logger.error("Escrow for job %s is in %s state, cannot refund", job_id, escrow_state)
            return False
        return None

    def _stamp_refund_inflight(self, payment_id: str) -> None:
        """Record that a refund leg was admitted-but-unsealed (#5183).

        Latest-at semantics (#5266): every accepted try renews the mark. A
        re-drive after the first leg dropped is a NEW waiting leg, and a
        first-at stamp would let it count as old at once — the ruling could
        be replaced and the decision withdrawn while that second refund is
        still plausibly waiting, the exact race the mark exists to prevent.
        While the chain keeps answering admitted-but-unsealed the mark stays
        fresh and both gates correctly read a refund as in flight; once the
        chain refuses for good the mark finally ages past the mempool-TTL
        bound and the correction paths open. Meta-only write by id,
        deliberately not status-gated: the row is mid-drive and the CAS
        belongs to the settlement write, not to this evidence.
        """
        payment = self.session.get(JobPayment, payment_id)
        if payment is None:
            return
        meta = dict(payment.meta_data or {})
        meta["refund_inflight_first_at"] = datetime.now(UTC).isoformat()
        self.session.execute(
            update(JobPayment)
            .where(col(JobPayment.id) == payment_id)
            .values(meta_data=meta, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        self.session.commit()

    async def _submit_refund(
        self,
        client: AsyncAITBCHTTPClient,
        payment: JobPayment,
        job: Job,
        payment_id: str,
        job_id: str,
        reason: str,
    ) -> bool | RefundInflight:
        # V23-47: refund is an escrow contract operation, not a wallet endpoint.
        try:
            refund_data = await client.post(
                f"{self.blockchain_rpc_url}/rpc/escrow/{job_id}/refund",
                json={"reason": reason},
                headers=self._settlement_headers(),
            )
            # An admitted-but-unsealed leg (#4861 inflight, HTTP 202) is a
            # normal pending-seal state, not a failure — ERROR here fired
            # AITBCJournalErrors on routine refunds (#4920). Since #5110 the
            # answer is the RefundInflight sentinel so the route can tell a
            # waiting leg apart from a definitive refusal and answer 202.
            if _chain_settlement_inflight(refund_data):
                logger.warning(
                    "Blockchain escrow refund for %s admitted but not yet sealed: %s",
                    job_id,
                    refund_data.get("message"),
                )
                await run_in_threadpool(self._stamp_refund_inflight, payment_id)
                return RefundInflight(job_id, dict(refund_data))
            if not refund_data or not refund_data.get("success"):
                logger.error("Blockchain escrow refund failed for %s: %s", job_id, refund_data)
                return False
            marked = await run_in_threadpool(
                self._mark_refunded,
                payment,
                job,
                payment_id,
                refund_data.get("refund_tx_hash") or refund_data.get("transaction_hash"),
            )
            if marked:
                logger.info("Refunded payment %s for job %s", payment_id, job_id)
            return marked
        except NetworkError as e:
            # #2198: an upstream refusal must reach the client as a refusal,
            # not an unhandled 500. 425 = the escrow lock is not sealed yet —
            # retryable, so propagate the status and the node's detail.
            status_error = _find_http_status_error(e)
            if status_error is not None:
                code = status_error.response.status_code
                detail = _upstream_error_detail(status_error) or "escrow settlement refused the refund"
                if code == 425:
                    logger.info("Escrow refund for job %s refused: lock not yet sealed (HTTP 425)", job_id)
                    raise HTTPException(status_code=425, detail=detail) from e
                if 400 <= code < 500:
                    raise HTTPException(status_code=code, detail=detail) from e
                # #2270: a 5xx refusal still carries the node's reason (e.g. the
                # settlement authority's float cannot cover the refund) — surface
                # it instead of the generic retry hint alone.
                upstream_detail = _upstream_error_detail(status_error)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=(
                        f"escrow settlement upstream error: {upstream_detail}; the refund can be retried"
                        if upstream_detail
                        else "escrow settlement upstream error; the refund can be retried"
                    ),
                ) from e
            logger.error("Failed to submit refund transaction: %s", e)
            raise

    def _record_refund_decision(self, payment: JobPayment, reason: str, client_id: str, is_admin: bool) -> None:
        """#5160: stamp the refund decision into the payment meta before the
        chain send. First write wins — a re-drive repeats the same decision
        and the original timestamp is the evidence. deepcopy: a shallow copy
        shares the nested dict with the ORM's loaded value and the plain JSON
        column never flags dirty."""
        import copy as _copy

        meta = _copy.deepcopy(payment.meta_data or {})
        existing = meta.get("refund_decision")
        if isinstance(existing, dict) and not existing.get("withdrawn_at"):
            # #5160: first write wins while the decision is LIVE — a re-drive
            # repeats the same ruling and the original timestamp is the evidence.
            return
        if isinstance(existing, dict):
            # #5230: a WITHDRAWN decision is not a ruling any more — the #5205
            # withdrawal deliberately un-owns the row, so a decision taken
            # again afterwards must land. The tombstone still blocks here
            # pre-fix because the guard keyed on dict-ness alone: the second
            # ruling vanished, no active decision owned the row, and the
            # release paths paid the provider over the operator's live call.
            # The withdrawn ruling is archived, not erased — the evidence
            # chain survives the overwrite.
            meta.setdefault("refund_decision_superseded", []).append(existing)
        meta["refund_decision"] = {
            "reason": reason,
            "decided_at": datetime.now(UTC).isoformat(),
            "decided_by": client_id,
            "is_admin": is_admin,
        }
        payment.meta_data = meta
        self.session.add(payment)
        self.session.commit()  # ratchet: unawaited-async

    async def refund_payment(
        self, client_id: str, job_id: str, payment_id: str, reason: str, *, is_admin: bool = False
    ) -> bool | RefundInflight:
        """Refund payment to client.

        Returns True when the refund is recorded, False on a definitive
        refusal, and the falsy RefundInflight sentinel when the chain
        admitted the leg but it has not sealed (#5110) — truthiness callers
        read the sentinel as 'not settled yet', the route isinstance-detects
        it for the 202 answer.
        """
        payment = await run_in_threadpool(self.session.get, JobPayment, payment_id)
        if payment is None or payment.job_id != job_id:
            return False
        if is_admin:
            job = await run_in_threadpool(self.session.get, Job, payment.job_id)
            if job is None:
                return False
        else:
            job = await run_in_threadpool(self._require_owned_job, payment.job_id, client_id)
        # #3070 CRIT-2: an EVM rental payment has no coordinator escrow to
        # refund — settlement is participant-only on-chain (a disputed
        # agreement is exactly the case a naive refund path would wrongly
        # try to claw back). 409 for every EVM row, admin included.
        _reject_evm_coordinator_settlement(payment)
        # B-residue: already-refunded rows may carry a pre-5b0455921 local hash.
        # Fix the denormalised cache, but continue so the chain can return the
        # authoritative on-chain hash.
        if payment.status == "refunded":
            if job.payment_status != "refunded":
                job.payment_status = "refunded"
                self.session.add(job)
                await run_in_threadpool(self.session.commit)
        # G3: a held or disputed payment is still refundable; the escrow never moved.
        # B-residue: already-refunded rows are allowed through so stale hashes can
        # be reconciled against the real on-chain transaction.
        # A payment that was never escrowed cannot be refunded; gating on escrowed_at
        # rather than status prevents the audit invariant from being broken by pending
        # or otherwise non-escrowed rows.
        elif payment.escrowed_at is None or payment.status not in REFUNDABLE_STATES:
            return False
        # A client's refund window ends at delivery: while the payment is held
        # and no usable result exists the client may still pull out, but once
        # output is delivered (pending_acceptance), contested (disputed) or a
        # release has been attempted (settlement_failed), refunding is an
        # arbiter call. A stored failure payload (``{"status": "failed",
        # "error": ...}``) is not delivery — the client received nothing of
        # value and keeps the self-serve refund (#2244).
        # Without this gate a client could collect the result and refund the
        # escrow afterwards — keeping the work and the money.
        # #5077: the rail gate and the delivery gate live in one guard —
        # a market_host rail's settlement belongs to the market end-to-end,
        # and a coordinator-side refund corrupts the market's accounting at
        # ANY delivery state (post-confirmation it claws back payment for
        # delivered service — the auditor's repro; pre-delivery it strands
        # the market job payment and the rental token keeps being served).
        _guard_self_serve_refund(job, payment, is_admin=is_admin)
        try:
            # Resolve via the facade module: tests patch ``payments.AsyncAITBCHTTPClient``.
            from . import payments as _pm

            client = _pm.AsyncAITBCHTTPClient(timeout=30.0, api_key=self.blockchain_rpc_api_key)
            reconciled = await self._reconcile_refund_state(client, payment, job, payment_id, job_id)
            if reconciled is not None:
                return reconciled
            # #3067: cancel a live job BEFORE any chain refund — the refund is
            # irreversible and a miner completion that already passed its
            # state check must lose its CAS, not overwrite CANCELED. The cancel
            # only needs to precede a real refund submission; running it ahead
            # of reconcile also 403'd already-refunded rows whose job had
            # delivered output (#3084).
            await run_in_threadpool(self._cancel_live_job_for_refund, job, allow_completed=is_admin)
            # #5160: record the DECISION before the send — the same
            # durability order resolve_dispute runs with operator_ruling.
            # An admitted-but-dropped leg otherwise leaves no trace, and the
            # acceptance sweeper would release the escrow to the provider
            # once the window ends, as if nobody had acted.
            await run_in_threadpool(self._record_refund_decision, payment, reason, client_id, is_admin)
            return await self._submit_refund(client, payment, job, payment_id, job_id, reason)
        except _ops_error_types() as e:
            logger.error("Error refunding payment: %s", e)
            raise
