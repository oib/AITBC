from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError, NetworkError
from aitbc.network import AITBCHTTPClient
from aitbc_shared import JobPayment
from aitbc.rate_limiting import parse_rate_limit, rate_limit

from ....auth import AdminOrClientDep
from ....config import settings
from ...market.offer_quote import OfferLookupFailed, OfferQuote, OfferUnavailable, resolve_offer
from ...payments.acceptance import (
    HELD_STATES,
    META_RELEASE_ATTEMPTS,
    META_RELEASE_BLOCKED_AT,
    PENDING_ACCEPTANCE,
    SETTLEMENT_FAILED,
)
from ...payments.operations import begin_operation, complete_operation, fail_operation, record_rejection
from ...payments.provider_binding import same_address
from ...payments.services.payments import PaymentService, _computation_is_correct, _zk_required_for_constraints
from ...zk_applications.services import model_registry
from ....custom_types import JobState, job_state_filter_help, parse_job_state_filter
from ....schemas import JobCreate, JobPaymentCreate, JobRejection, JobResult, JobView
from ....services import JobService
from ..services.jobs import _MAX_INFLIGHT_JOBS_PER_CLIENT, _gpu_compute_duration_error
from ....storage import get_session


logger = get_logger(__name__)
router = APIRouter(tags=["client"])

# #2402: in-request reconcile window for the accept-triggered release. The
# first "did not settle" answer is usually seal latency; a few spaced
# idempotent retries resolve it before the caller sees a 502.
_ACCEPT_RELEASE_RETRIES = max(0, int(os.getenv("ACCEPT_RELEASE_RETRIES", "3")))
_ACCEPT_RELEASE_POLL_SECONDS = max(0.0, float(os.getenv("ACCEPT_RELEASE_POLL_SECONDS", "4")))

# Expected failure surface for the client job/accept routes: filesystem/JSON,
# data-shape, runtime, SQLAlchemy session errors, lazy imports inside the
# payment/offer helpers, the aitbc error hierarchy (chain RPC clients
# re-raise RateLimitError / CircuitBreakerOpenError unwrapped) and
# HTTPException -- PaymentService raises it for ownership/validation
# failures and the escrow-creation arm below has always converted those to
# payment_status="skipped", so it must stay in the tuple to keep money-path
# semantics identical. The submit/accept wrappers keep their explicit
# ``except HTTPException`` arms ahead of this tuple, so recorded rejections
# still win. BaseExceptions still propagate.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    SQLAlchemyError,
    AITBCError,
    HTTPException,
)

# G1: whether a priced job must name the offer it was bought against. Off by default
# because the GPU purchase path and existing clients still price jobs directly; an
# operator who wants every paid job to trace back to a published quote turns it on.
_OFFER_REQUIRE = os.getenv("COORDINATOR_REQUIRE_OFFER", "false").lower() == "true"

# PAYMENT-FLOOR-WEDGE-1 (#3125): the payment API refuses amounts below
# 0.0001 AITBC (the JobPaymentCreate/PaymentRequest validators), so a job
# created under that floor can never secure its escrow — it would sit
# pending until TTL with no path to execution. The submit path refuses it
# symmetrically. Checked after offer resolution because _apply_offer_quote
# injects quote.total via model_copy, which bypasses schema validators.
_MIN_JOB_PAYMENT_AMOUNT = Decimal("0.0001")


async def _apply_offer_quote(req: JobCreate) -> tuple[JobCreate, OfferQuote | None]:
    """Bind a submission to the market offer it names, or leave it untouched.

    Returns the request to actually submit -- its price and payee taken from the offer
    -- along with the quote, which the payment records so a settlement can later be
    checked against what was advertised.

    This runs before the job is created, so a submission that disagrees with the offer
    is refused outright rather than leaving a queued job behind it.

    Raises:
        HTTPException: 400 when the offer cannot be bought or the submission
            contradicts it, 503 when the offer registry could not be asked.
    """
    if not req.offer_id:
        if _OFFER_REQUIRE and req.payment_amount and req.payment_amount > 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="a priced job must name the offer_id it was bought against",
            )
        return req, None

    try:
        quote = await resolve_offer(req.offer_id, req.offer_quantity)
    except OfferUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OfferLookupFailed as exc:
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Internal server error") from exc

    # The offer decides who is paid. A caller may still name a provider, but only to
    # say the same thing: silently preferring the offer would hide a client bug whose
    # end state is money locked to the wrong wallet.
    if req.provider_address and not same_address(req.provider_address, quote.provider_address):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"provider_address {req.provider_address} disagrees with offer "
                f"{quote.offer_id}, which is sold by {quote.provider_address}"
            ),
        )

    # And the offer decides the price. Under-funding leaves the provider short; over-
    # funding is no kindness either, because release pays out the whole escrow.
    if req.payment_amount is not None and req.payment_amount != quote.total:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"payment_amount {req.payment_amount} does not match the quote for offer {quote.offer_id}: {quote.describe()}"
            ),
        )

    logger.info("Job priced against offer %s: %s payable to %s", quote.offer_id, quote.describe(), quote.provider_address)
    return req.model_copy(update={"payment_amount": quote.total, "provider_address": quote.provider_address}), quote


@router.post("/jobs", response_model=JobView, status_code=status.HTTP_201_CREATED, summary="Submit a job")
@rate_limit(*parse_rate_limit(settings.rate_limit_jobs_submit))
async def submit_job(
    req: JobCreate,
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> Any:
    # CLI-IDEMPOTENCY-1: an Idempotency-Key binds a retried submission to one
    # durable outcome — a gateway 502 after the job landed replays the recorded
    # JobView instead of creating a duplicate. allow_adopt=True: the worst case
    # of a crashed attempt is a duplicate queued job (the pre-ledger behavior),
    # which beats pinning the key on a permanent 409 for a non-financial write.
    key, attempt, early = await begin_operation(
        request,
        "submit_job",
        {"client_id": user["sub"], "body": req.model_dump(mode="python")},
        allow_adopt=True,
    )
    if early is not None:
        return early
    try:
        view = await _submit_job_impl(req, session, user)
    except HTTPException as e:
        await record_rejection(key, attempt, e.status_code, {"detail": e.detail})
        raise
    except _OPS_ERRORS as e:
        await fail_operation(key, attempt, type(e).__name__)
        raise
    await complete_operation(key, attempt, view.model_dump(mode="json"), response_status=201)
    return view


def _require_payment_floor(req: JobCreate) -> None:
    """Refuse a priced job below the payment API's minimum (#3125).

    A positive ``payment_amount`` under 0.0001 AITBC can never be paid —
    ``JobPaymentCreate`` rejects it — so the job would wedge pending until
    TTL. ``None``/non-positive amounts stay untouched: they are the
    unpriced path the market quote flow relies on.
    """
    amount = req.payment_amount
    if amount is not None and Decimal("0") < amount < _MIN_JOB_PAYMENT_AMOUNT:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"payment_amount {amount} is below the minimum payable amount of {_MIN_JOB_PAYMENT_AMOUNT} AITBC",
        )


def _require_priced_gpu_compute(req: JobCreate) -> None:
    """Refuse a gpu_compute job that carries no usable price.

    A gpu_compute job holds a miner worker slot for its whole duration. An
    unpriced one never reaches the escrowed state, so nothing pays for the slot
    it occupies (MINER-GPU-COMPUTE-DURATION-UNCAPPED-1, #805). JobCreate's own
    Decimal validation already refuses NaN and infinity. The market quote
    path creates its job unpriced on purpose and prices it at purchase, so the
    check lives on the public submit route only.
    """
    if (req.payload or {}).get("type") != "gpu_compute":
        return
    amount = req.payment_amount
    if amount is None or amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="a gpu_compute job needs a positive finite payment_amount",
        )
    # #2490: the duration is buyer-controlled and drives claim/rental
    # deadline math — refuse non-finite or above-cap values here so the
    # job never exists; stored legacy rows are clamped in
    # _payload_duration_seconds instead.
    duration_error = _gpu_compute_duration_error(req.payload or {})
    if duration_error is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=duration_error,
        )


def _require_zk_circuit_model(req: JobCreate) -> None:
    """Refuse a ZK-required job whose model has no registered circuit (#2951).

    The miner can only produce a ``receipt_model`` proof for a circuit in
    ``model_registry``. Before this check such a job was accepted, escrowed,
    dispatched and executed — and only then failed ``zk_status=unsupported_model``
    into a refund, leaving the provider unpaid. The registry is known before any
    escrow moves, so the submission is refused instead. This covers the explicit
    ``zk_proof_required`` constraint, ``COORDINATOR_ZK_REQUIRE``, and the
    high-value threshold via ``req.payment_amount``.
    """
    constraints = req.constraints.model_dump(mode="json") if req.constraints else {}
    if not _zk_required_for_constraints(constraints, req.payment_amount):
        return
    model_id = model_registry.resolve_model_id_from_parts(req.payload, constraints, None)
    if model_id and model_registry.get_model(model_id) is not None:
        return
    named = f"model {model_id!r}" if model_id else "no model"
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            f"ZK proof required but the job names {named} with no registered circuit; "
            "use a circuit-registered model (e.g. linear-1) or drop --zk-proof-required"
        ),
    )


async def _submit_job_impl(
    req: JobCreate,
    session: Session,
    user: AdminOrClientDep,
) -> JobView:
    req, quote = await _apply_offer_quote(req)
    _require_payment_floor(req)
    _require_priced_gpu_compute(req)
    _require_zk_circuit_model(req)

    service = JobService(session)
    job = await run_in_threadpool(
        service.create_job, user["sub"], req, ttl_cap=settings.job_ttl_seconds, enforce_inflight_cap=True
    )
    if req.payment_amount and req.payment_amount > 0:
        if req.buyer_lock_signature:
            # One-step submission: the client has already signed the ESCROW_LOCK tx.
            try:
                payment_service = PaymentService(session)
                payment_create = JobPaymentCreate(
                    job_id=job.id,
                    amount=req.payment_amount,
                    currency=req.payment_currency,
                    payment_method="aitbc_token",
                    buyer_address=req.buyer_address,
                    provider_address=req.provider_address,
                    buyer_lock_signature=req.buyer_lock_signature,
                    buyer_lock_nonce=req.buyer_lock_nonce,
                    buyer_lock_fee=req.buyer_lock_fee,
                    offer_id=quote.offer_id if quote else None,
                    offer_unit_price=quote.unit_price if quote else None,
                    offer_price_unit=quote.price_unit if quote else None,
                    offer_quantity=quote.quantity if quote else None,
                )
                # V23-46: create_payment(client_id, job_id, payment_data). Passing (job.id,
                # payment_create) made client_id=job.id, job_id=payment_create, and left
                # payment_data unfilled -- a TypeError, swallowed by the except below.
                payment = await payment_service.create_payment(user["sub"], job.id, payment_create)
                job.payment_id = payment.id
                job.payment_status = payment.status
                await run_in_threadpool(session.commit)
                await run_in_threadpool(session.refresh, job)
                logger.info("Payment created for job %s: %s", job.id, payment.id)
            except _OPS_ERRORS as e:
                # Rollback any partial payment changes before marking as skipped.
                # This prevents orphaned payment records from a partially-successful create_payment.
                await run_in_threadpool(session.rollback)
                await run_in_threadpool(session.refresh, job)
                # The job is still created so the client can retry the escrow against it,
                # but it will not be dispatched while payment_status is "skipped" (G4).
                logger.warning(
                    "Payment creation failed for job %s; it will not be dispatched until payment is secured: %s",
                    job.id,
                    e,
                )
                job.payment_status = "skipped"
                await run_in_threadpool(session.commit)
                await run_in_threadpool(session.refresh, job)
        else:
            # Two-step submission: the job is created with quoted terms but no escrow yet.
            # The client must call POST /v1/payments with a signed ESCROW_LOCK to secure it.
            logger.info(
                "Job %s created without escrow lock; call POST /v1/payments with buyer_lock_signature to dispatch",
                job.id,
            )
    return service.to_view(job)  # type: ignore[no-any-return]


# Declared above the parameterized routes below on purpose. Starlette matches in
# declaration order, so moving this back down makes it unreachable -- the request
# binds the literal segment as the path parameter instead, and the caller gets a
# plausible-looking answer from the wrong handler rather than a routing error.
# Pinned by tests/security/test_no_unreachable_routes.py.
@router.get("/jobs/history", summary="Get job history")
@rate_limit(rate=200, per=60)
# JOBS-LIST-CACHE-1 (#806): no @cached — the list is client-scoped and cheap, and a job
# created after a cached list stayed invisible for the TTL. Same for /jobs below.
def get_job_history(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = None,
    job_type: str | None = None,
    from_time: str | None = None,
    to_time: str | None = None,
) -> dict:
    """Get job history with time range filtering"""
    service = JobService(session)
    filters = {}
    if status:
        # `status` here is the query parameter (shadowing fastapi.status), so
        # the status code is the literal HTTP 400.
        try:
            state = parse_job_state_filter(status)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"invalid status filter {status!r} ({job_state_filter_help()})",
            ) from None
        if state is not None:
            filters["state"] = state
    if job_type:
        filters["job_type"] = job_type  # type: ignore[assignment]
    try:
        # #3864: list_job_entries/to_list_views keep the megabyte-class Job
        # JSON columns out of the page query; payload/result are narrowed
        # (detail endpoint GET /v1/jobs/{id} still returns them in full).
        entries = service.list_job_entries(client_id=user["sub"], limit=limit, offset=offset, **filters)
        total = service.count_jobs(client_id=user["sub"], **filters)
        return {
            "items": service.to_list_views(entries),
            "total": total,
            "has_more": offset + len(entries) < total,
            "limit": limit,
            "offset": offset,
            "from_time": from_time,
            "to_time": to_time,
        }
    except _OPS_ERRORS:
        return {
            "items": [],
            "total": 0,
            "limit": limit,
            "offset": offset,
            "from_time": from_time,
            "to_time": to_time,
            "error": "Failed to list jobs",
        }


@router.get("/jobs/inflight", summary="Get the caller's queued+running job count and cap")
@rate_limit(rate=200, per=60)
def get_jobs_inflight(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> dict:
    """Headroom check for the per-client inflight cap (#2453).

    ``inflight`` counts the caller's QUEUED+RUNNING jobs — the same set
    ``COORDINATOR_MAX_INFLIGHT_JOBS_PER_CLIENT`` bounds on submit;
    ``cap`` is the configured limit so clients can compute headroom
    without provoking a 429.
    """
    service = JobService(session)
    return {
        "inflight": service.inflight_count(client_id=user["sub"]),
        "cap": _MAX_INFLIGHT_JOBS_PER_CLIENT,
    }


@router.get("/jobs/{job_id}", response_model=JobView, summary="Get job status")
@rate_limit(rate=200, per=60)
def get_job(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> JobView:
    service = JobService(session)
    try:
        job = service.get_job(job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    return service.to_view(job)  # type: ignore[no-any-return]


@router.get("/jobs/{job_id}/result", response_model=JobResult, summary="Get job result")
@rate_limit(rate=200, per=60)
def get_job_result(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> JobResult:
    service = JobService(session)
    try:
        job = service.get_job(job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    if job.state not in {JobState.completed, JobState.failed, JobState.canceled, JobState.expired}:
        raise HTTPException(status_code=status.HTTP_425_TOO_EARLY, detail="job not ready") from None
    if job.result is None and job.receipt is None:
        # A terminal job without a result or receipt will never produce one —
        # 425 ("retry later") would be a lie. 409 names the terminal state so
        # callers stop polling instead of treating it as transient (#2207).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"job {job.state} has no result",
        ) from None
    return service.to_result(job)  # type: ignore[no-any-return]


@router.post("/jobs/{job_id}/cancel", response_model=JobView, summary="Cancel job")
@rate_limit(rate=50, per=60)
def cancel_job(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> JobView:
    service = JobService(session)
    try:
        job = service.get_job(job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    if job.state not in {JobState.queued, JobState.running}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="job not cancelable") from None
    job = service.cancel_job(job)
    return service.to_view(job)  # type: ignore[no-any-return]


@router.get("/jobs/{job_id}/receipt", summary="Get latest signed receipt")
@rate_limit(rate=200, per=60)
def get_job_receipt(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> dict:
    service = JobService(session)
    try:
        job = service.get_job(job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    if not job.receipt:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="receipt not available") from None
    return job.receipt  # type: ignore[no-any-return]


@router.get("/jobs/{job_id}/receipts", summary="List signed receipts")
@rate_limit(rate=200, per=60)
def list_job_receipts(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> dict:
    service = JobService(session)
    receipts = service.list_receipts(job_id, client_id=user["sub"])
    return {"items": [row.payload for row in receipts]}


@router.get("/jobs", summary="List jobs with filtering")
@rate_limit(rate=200, per=60)
def list_jobs(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = None,
    job_type: str | None = None,
) -> dict:
    """List jobs with optional filtering by status and type"""
    service = JobService(session)
    filters = {}
    if status:
        # `status` here is the query parameter (shadowing fastapi.status), so
        # the status code is the literal HTTP 400.
        try:
            state = parse_job_state_filter(status)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"invalid status filter {status!r} ({job_state_filter_help()})",
            ) from None
        if state is not None:
            filters["state"] = state
    if job_type:
        filters["job_type"] = job_type  # type: ignore[assignment]
    # #3864: blob-free list projection — see /jobs/history above.
    entries = service.list_job_entries(client_id=user["sub"], limit=limit, offset=offset, **filters)
    total = service.count_jobs(client_id=user["sub"], **filters)
    return {
        "items": service.to_list_views(entries),
        "total": total,
        "has_more": offset + len(entries) < total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/blocks", summary="Get blockchain blocks")
@rate_limit(rate=200, per=60)
def get_blocks(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """Get recent blockchain blocks"""
    try:
        client = AITBCHTTPClient(timeout=5.0)
        try:
            blocks_data = client.get(
                f"{settings.blockchain_rpc_url}/rpc/blocks-range", params={"start": offset, "end": offset + limit}
            )
            return {
                "blocks": blocks_data.get("blocks", []),
                "total": blocks_data.get("total", 0),
                "limit": limit,
                "offset": offset,
            }
        except NetworkError as e:
            logger.error("Failed to fetch blocks: %s", e)
            return {"blocks": [], "total": 0, "limit": limit, "offset": offset, "error": "Failed to fetch blocks"}
    except _OPS_ERRORS:
        return {"blocks": [], "total": 0, "limit": limit, "offset": offset, "error": "Failed to fetch blocks"}


@router.post("/jobs/{job_id}/accept", response_model=JobView, summary="Accept a result and release payment")
@rate_limit(rate=50, per=60)
async def accept_job(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> Any:
    """Release the held escrow now, without waiting for the window to expire (G3).

    Accepting is the customer's own decision to pay, so it is the one release path
    that needs no timer and no arbiter. The Idempotency-Key ledger
    (CLI-IDEMPOTENCY-1) makes a CLI retry after a gateway blip replay the
    recorded outcome instead of racing a second release.
    """
    key, attempt, early = await begin_operation(
        request,
        "accept_job",
        {"client_id": user["sub"], "job_id": job_id},
        allow_adopt=False,
    )
    if early is not None:
        return early
    try:
        view = await _accept_job_impl(job_id, session, user)
    except HTTPException as e:
        await record_rejection(key, attempt, e.status_code, {"detail": e.detail})
        raise
    except _OPS_ERRORS as e:
        await fail_operation(key, attempt, type(e).__name__)
        raise
    await complete_operation(key, attempt, view.model_dump(mode="json"))
    return view


async def _reconcile_release(
    payment_service: PaymentService,
    job: Any,
    session: Session,
    client_id: str,
) -> bool:
    """#2402/#2462: bounded reconcile for a release that answered "did not
    settle". "Did not settle" is usually seal latency or a lost submit
    response, not a dead release — the first call's tx can still be in the
    mempool sealing now. Re-run the idempotent release a few times: the
    node's sealed+mempool dedup hands back the in-flight hash instead of
    double-submitting, so each retry is also the reconciliation the manual
    second `ai accept` used to perform.

    Stop early when the row leaves the held set — settlement_failed is
    definitive and retrying cannot help it. "released" is the one non-held
    state that is a *success*: a concurrent accept retry or the acceptance
    sweeper can settle the escrow while this loop is still polling, and
    answering 502 for a released payment is a false failure (#2462).
    """
    for _ in range(_ACCEPT_RELEASE_RETRIES):
        await asyncio.sleep(_ACCEPT_RELEASE_POLL_SECONDS)
        current = await run_in_threadpool(session.get, JobPayment, job.payment_id)
        if current is not None and current.status == "released":
            return True
        if current is None or current.status not in HELD_STATES:
            return False
        if await payment_service.release_payment(client_id, job.id, job.payment_id, reason="Customer accepted the result"):
            return True
    return False


async def _accept_job_impl(
    job_id: str,
    session: Session,
    user: AdminOrClientDep,
) -> JobView:
    service = JobService(session)
    try:
        job = await run_in_threadpool(service.get_job, job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    payment = await run_in_threadpool(session.get, JobPayment, job.payment_id) if job.payment_id else None
    if not payment or payment.status not in (PENDING_ACCEPTANCE, SETTLEMENT_FAILED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"job has no payment awaiting acceptance (payment_status={payment.status if payment else job.payment_status})",
        )
    payment = await run_in_threadpool(session.get, JobPayment, job.payment_id)
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="payment not found")
    if payment.status == SETTLEMENT_FAILED:
        # #4728: a terminally blocked release is re-armable by the customer's own
        # accept — the same re-arm POST /admin/payments/{id}/retry-release performs,
        # but the accept itself is the deliberate human action that re-drives it.
        # Accept can only move money toward the provider, never back to the buyer,
        # so there is no collect-and-refund vector. The CAS makes a concurrent
        # admin retry or refund that already moved the row win instead of being
        # clobbered. On a still-failing release the row lands back in a held state
        # with a fresh attempt budget and the normal sweeper cadence resumes.
        payment_service = PaymentService(session)
        meta = dict(payment.meta_data or {})
        meta.pop(META_RELEASE_ATTEMPTS, None)
        meta.pop(META_RELEASE_BLOCKED_AT, None)
        won = await run_in_threadpool(
            payment_service._cas_payment_transition,
            job.payment_id,
            {SETTLEMENT_FAILED},
            {"status": "escrowed", "meta_data": meta, "updated_at": datetime.now(UTC)},
        )
        if not won:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="payment moved while re-arming the release; retry accept",
            )
        job.payment_status = "escrowed"
        session.add(job)
        await run_in_threadpool(session.commit)
        payment.status = "escrowed"
    receipt = await run_in_threadpool(PaymentService(session)._get_receipt_of_record, job)
    if not _computation_is_correct(receipt, job):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="job result did not pass the computation-correctness check; acceptance blocked",
        )

    payment_service = PaymentService(session)
    released = await payment_service.release_payment(
        user["sub"], job.id, job.payment_id, reason="Customer accepted the result"
    )
    if not released:
        released = await _reconcile_release(payment_service, job, session, user["sub"])
    if not released:
        # The payment stays held, so the sweeper retries it when the window expires
        # rather than leaving the provider unpaid on a transient chain failure.
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="the escrow release did not settle on-chain; the payment stays held and will be retried",
        )
    job.payment_status = payment.status
    session.add(job)
    await run_in_threadpool(session.commit)
    await run_in_threadpool(session.refresh, job)
    logger.info("Client %s accepted job %s; released payment %s", user["sub"], job.id, job.payment_id)
    return service.to_view(job)  # type: ignore[no-any-return]


@router.post("/jobs/{job_id}/reject", response_model=JobView, summary="Reject a result and open a dispute")
@rate_limit(rate=50, per=60)
async def reject_job(
    request: Request,
    job_id: str,
    req: JobRejection,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> JobView:
    """Refuse the delivered result. The escrow stays locked pending a ruling (G3).

    Rejecting does not refund on its own. A customer who could take the money back
    unilaterally would be the mirror of the provider releasing it unilaterally, which
    is the imbalance the acceptance window exists to remove -- so the payment moves to
    "disputed" and an operator or arbiter settles it either way.

    For the same reason it does not slash the provider's bond. A rejection is a claim,
    not a finding: the customer has asserted the result is bad, and nobody has yet
    checked. Burning half a bond on that assertion would hand the buyer a punishment
    the seller has no symmetric answer to, which is the exact power this endpoint was
    written to withhold. The fraud slash belongs to the refund branch of
    POST /v1/admin/disputes/{job_id}/resolve, where an operator has actually ruled.
    """
    service = JobService(session)
    try:
        job = await run_in_threadpool(service.get_job, job_id, client_id=user["sub"])
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found") from None
    payment = await run_in_threadpool(session.get, JobPayment, job.payment_id) if job.payment_id else None
    if not payment or payment.status != PENDING_ACCEPTANCE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"job has no payment awaiting acceptance (payment_status={payment.status if payment else job.payment_status})",
        )
    if not await run_in_threadpool(PaymentService(session).dispute_payment, user["sub"], job.id, job.payment_id, req.reason):
        # #5183: a gate refusal is not a transient failure — the buyer deserves
        # the reason (window ended / release in flight) rather than a bare 409.
        gate = PaymentService.dispute_gate_refusal(payment.meta_data if payment else None)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"payment could not be disputed: {gate}" if gate else "payment could not be disputed",
        )
    job.payment_status = payment.status
    session.add(job)
    await run_in_threadpool(session.commit)
    await run_in_threadpool(session.refresh, job)
    logger.info("Client %s rejected job %s: %s", user["sub"], job.id, req.reason)
    return service.to_view(job)  # type: ignore[no-any-return]
