from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, cast

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import desc, func
from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import parse_rate_limit, rate_limit
from aitbc_shared import JobPayment

from ....auth import AdminDep  # NEW: JWT auth
from ....config import settings
from ...payments.acceptance import (
    DISPUTED,
    META_RELEASE_425_FIRST_AT,
    META_RELEASE_ATTEMPTS,
    META_RELEASE_BLOCKED_AT,
    META_RELEASE_INFLIGHT_FIRST_AT,
    SETTLEMENT_FAILED,
    max_release_425_seconds,
)
from ...payments.services.payments import PaymentService

# from ..deps import require_admin_key  # OLD: API key auth (deprecated)
from ....schemas import DisputeResolution, PruneOrphanPaymentsBody, RefundDecisionWithdrawal
from ....services import JobService, MinerService
from ....storage import get_session
from ....utils.cache import cached, get_cache_config

logger = get_logger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])

# Expected failure surface for the admin endpoints: filesystem/JSON,
# data-shape, runtime, lazy in-function imports, SQLAlchemy session errors
# and list indexing. BaseExceptions still propagate.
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
)

# Rows per keyset batch in the dispute auto-adjudication scan (#3840).
_DISPUTE_BATCH_SIZE = 500

# #3866 MEM-ADMIN-ADJUDICATE-1: bound one invocation. At most this many
# DISPUTED payments are examined per call (the scan resumes where it left
# off on the next call — adjudicated rows leave DISPUTED, skipped rows are
# re-scanned), and each result list keeps only the first
# ``_DISPUTE_RESULT_SAMPLE`` entries while the ``total_*`` counts stay exact.
_DISPUTE_SCAN_LIMIT = 1000
_DISPUTE_RESULT_SAMPLE = 100


def _disputed_payment_batch(session: Session, last_id: str) -> list[JobPayment]:
    """One keyset page of DISPUTED payments, ordered by id for stable paging.

    #5184: EVM rental payments are excluded — they settle on-chain through
    participant calls (#3070), this service can never refund them, so a
    disputed one with contradicting evidence would refuse every batch it
    heads and stall every row behind it. Their resolution is the rental
    contract's, not this batch's.
    """
    return list(
        session.execute(
            select(JobPayment)
            .where(JobPayment.status == DISPUTED, JobPayment.id > last_id, JobPayment.payment_method != "evm")
            .order_by(JobPayment.id)
            .limit(_DISPUTE_BATCH_SIZE)
        )
        .scalars()
        .all()
    )


def _jobs_by_ids(session: Session, job_ids: list[str]) -> dict[str, Any]:
    """One IN() query for a page of jobs — the batched lookup that replaced
    the per-payment ``session.get`` in auto-adjudication (#3866)."""
    from ...infrastructure.domain import Job

    return {j.id: j for j in session.execute(select(Job).where(col(Job.id).in_(job_ids))).scalars().all()}


async def _late_ruling_skip_reason(session: Session, payment: JobPayment) -> str | None:
    """#5192: re-read the payment row fresh immediately before a refund send.

    The in-memory row is the page snapshot. A batch spends most of its life
    waiting out earlier rows' refund sealing, and an operator ruling written
    in that window never reaches it — refunding here would pay the buyer
    against a ruling the operator already committed. The fresh read goes
    through a short-lived session (guaranteed to see the latest committed
    state regardless of the batch session's transaction shape) and fails
    closed: an unverifiable ruling state never sends money. Returns the skip
    reason, or None when no ruling is on record and the refund may proceed.
    """
    from ...payments.services.stuck_escrow_sweeper import _operator_ruling

    fresh_meta: dict | None = None
    read_ok = False
    try:
        from sqlmodel import Session as _FreshSession

        bind = await run_in_threadpool(session.get_bind)

        def _fresh_meta() -> dict | None:
            with _FreshSession(bind) as fresh:
                row = fresh.get(JobPayment, payment.id)
                # A row that reads back with NULL/empty meta is a verified
                # ABSENT ruling — the ruling lives in meta, so empty meta can
                # never carry one. Only a failed read is unverifiable. A row
                # that vanished mid-batch is anomalous — never verified-absent.
                if row is None:
                    return None
                return dict(row.meta_data) if row.meta_data is not None else {}

        fresh_meta = await run_in_threadpool(_fresh_meta)
        read_ok = fresh_meta is not None
    except SQLAlchemyError:
        # Any read failure means unverifiable; never guess.
        read_ok = False
    if not read_ok or fresh_meta is None:
        return "ruling re-read unavailable — refund withheld"
    if _operator_ruling(fresh_meta) is not None:
        return "operator ruling on record — the sweep drives it"
    return None


async def _store_slash_obligation(session: Session, payment: JobPayment, reason: str) -> None:
    """#5161: record the open slash obligation before money moves — the same
    durability order #5100/#5101 set for the manual ruling. A refund
    admitted-but-unsealed leaves the row skipped, and without the stored
    obligation nothing ever collects the slash once the envelope seals.
    deepcopy: a shallow copy shares the nested dict with the ORM's loaded
    value, so the plain JSON column never flags dirty."""
    import copy as _copy

    obligation_meta = _copy.deepcopy(payment.meta_data or {})
    existing = obligation_meta.get("slash_obligation")
    if isinstance(existing, dict) and existing.get("fulfilled_at"):
        return
    obligation_meta["slash_obligation"] = {
        "condition": "fraud",
        "reason": reason,
        "ruled_at": datetime.now(UTC).isoformat(),
        "fulfilled_at": None,
    }
    payment.meta_data = obligation_meta
    session.add(payment)
    await run_in_threadpool(session.commit)


async def _close_slash_obligation_if_discharged(session: Session, payment: JobPayment, slash_result: dict[str, Any]) -> None:
    """#5161: close the obligation only when the slash was submitted or no
    bond exists — a transient refusal (unconfigured authority, no wallet,
    zero amount) keeps it open for the sweep to re-fire."""
    from ...payments.services.stuck_escrow_sweeper import slash_obligation_discharged

    if not slash_obligation_discharged(slash_result):
        return
    import copy as _copy

    fulfilled_meta = _copy.deepcopy(payment.meta_data or {})
    obligation = fulfilled_meta.get("slash_obligation")
    if isinstance(obligation, dict) and not obligation.get("fulfilled_at"):
        obligation["fulfilled_at"] = datetime.now(UTC).isoformat()
        payment.meta_data = fulfilled_meta
        session.add(payment)
        await run_in_threadpool(session.commit)


def _evidence_gate(evidence: dict[str, Any] | None) -> tuple[str, str] | None:
    """The spot-check evidence gauntlet (extracted, c901).

    Returns ``(outcome, reason)`` when the evidence decides the row's fate —
    ``("skipped", reason)`` for evidence that refuses adjudication,
    ``("ignored", "")`` for the historical neither-true-nor-false
    fall-through — or ``None`` when the evidence is a genuine mismatch and
    the refund/slash path may proceed. Only a non-empty comparison that
    DIFFERS is evidence against anyone (#5178).
    """
    if not evidence:
        return "skipped", "no spot-check evidence"
    if evidence["match"] is True:
        return "skipped", "spot-check matched — manual ruling needed"
    # #5178: "could not compare" is not evidence against anyone — only a
    # non-empty comparison that DIFFERS may refund and slash. Named in the
    # answer rather than the silent ignored fall-through: the operator is
    # exactly who this row is for.
    if evidence.get("verdict") == "not_comparable" or evidence["match"] is None:
        return "skipped", "spot-check not comparable — manual ruling needed"
    if evidence["match"] is not False:
        return "ignored", ""
    return None


async def _adjudicate_one_dispute(
    session: Session,
    payment_service: Any,
    payment: JobPayment,
    jobs_by_id: dict[str, Any],
    evidence_map: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Adjudicate one DISPUTED payment from a pre-fetched page.

    Returns ``(outcome, sample_entry)`` where outcome is ``"adjudicated"``,
    ``"skipped"`` or ``"ignored"`` (evidence present but ``match`` neither
    True nor False — the historical fall-through, counted nowhere). The
    entry is the bounded-sample row the caller may append to its result
    list; adjudication side effects (refund, bond slash, commit) happen
    here exactly as the inline loop did before #3866.
    """
    from ...market.services.bond_slashing import BondSlashingService, SlashingCondition

    job = jobs_by_id.get(payment.job_id) if payment.job_id else None
    if not job:
        return "skipped", {"payment_id": payment.id, "reason": "job not found"}

    # #5177: a stored operator ruling owns the row. The batch exists for
    # rows nobody has decided; an operator who overruled a bad re-run is
    # the exact case where evidence and ruling differ, and the sweeper
    # already re-drives whatever the ruling says. A present-but-corrupt
    # ruling ("" from the helper) skips the same way — never guess which
    # side to pay. Must run before any obligation/refund logic (#5161).
    from ...payments.services.stuck_escrow_sweeper import _operator_ruling

    if _operator_ruling(payment.meta_data) is not None:
        return "skipped", {
            "payment_id": payment.id,
            "job_id": job.id,
            "reason": "operator ruling on record — the sweep drives it",
        }

    evidence = evidence_map.get(job.id)
    evidence_outcome = _evidence_gate(evidence)
    if evidence_outcome is not None:
        outcome, gate_reason = evidence_outcome
        if outcome == "ignored":
            return "ignored", {}
        return "skipped", {"payment_id": payment.id, "job_id": job.id, "reason": gate_reason}

    # Mismatch: auto-refund + slash. The gate returns None only for present
    # mismatch evidence — the None case is structurally unreachable here.
    evidence = cast(dict[str, Any], evidence)
    reason = f"Auto-adjudicated: spot-check mismatch (original={evidence['original_output_hash']}, spot={evidence['spot_output_hash']})"

    # #5192: the ruling is read fresh right before the refund is sent.
    late_skip = await _late_ruling_skip_reason(session, payment)
    if late_skip is not None:
        return "skipped", {
            "payment_id": payment.id,
            "job_id": job.id,
            "reason": late_skip,
        }

    # #4383: dispatch's full predicate — a threshold-forced or
    # COORDINATOR_BOND_REQUIRE bond has no constraint flag.
    from ..services.jobs import bond_required_for

    # #5161: the slash obligation is stored BEFORE the refund is driven —
    # the same durability order #5100/#5101 established for the manual
    # ruling. A refund admitted-but-unsealed answers "skipped" below, and
    # without the stored obligation nothing ever collects the slash once
    # the envelope seals; the sweep re-fires open obligations on refunded
    # rows until the slash is recorded. Ordering with #5192: the fresh
    # ruling re-read runs strictly BEFORE this storage — an obligation must
    # never be stored for a row an operator ruling already owns, because the
    # stored obligation outlives the skip and would drive a slash the
    # operator ruled against.
    bond_was_required = bond_required_for(job, payment)
    if bond_was_required:
        await _store_slash_obligation(session, payment, reason)

    # #5184: a refusal is a verdict on THIS row, not a fatal error for the
    # batch — a release still waiting for a block (425) or a state the
    # chain no longer allows (409) must not keep every later row from being
    # reached. Recorded as skipped with the refusal's own reason so the
    # operator sees exactly why; the row is re-examined next run, which is
    # correct for a transient 425 and harmless for a permanent one.
    try:
        settled = await payment_service.refund_payment(job.client_id, job.id, payment.id, reason=reason, is_admin=True)
    except HTTPException as e:
        return "skipped", {
            "payment_id": payment.id,
            "job_id": job.id,
            "reason": f"refund refused ({e.status_code}): {e.detail}",
        }
    if not settled:
        return "skipped", {"payment_id": payment.id, "job_id": job.id, "reason": "refund did not settle on-chain"}

    if bond_was_required:
        slash_result = await BondSlashingService(session).slash(job, SlashingCondition.FRAUD, reason)
        await _close_slash_obligation_if_discharged(session, payment, slash_result)

    job.payment_status = payment.status
    session.add(job)
    await run_in_threadpool(session.commit)

    logger.info("Auto-adjudicated dispute on job %s: spot-check mismatch → refund + slash", job.id)
    return "adjudicated", {
        "payment_id": payment.id,
        "job_id": job.id,
        "outcome": "refund",
        "bond_slashed": bond_was_required,
        "evidence": evidence,
    }


@router.post("/payments/{payment_id}/withdraw-refund-decision", summary="Withdraw a stored refund decision")
@rate_limit(rate=20, per=60)
async def withdraw_refund_decision(
    request: Request,
    payment_id: str,
    req: RefundDecisionWithdrawal,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """#5205: withdraw an operator refund decision that was refused for good.

    Without this the decision is re-driven on every sweep forever and every
    release path stays blocked — the row can never settle even when the
    refund provably cannot happen. The withdrawal is stamped INTO the
    decision (audit evidence kept — the row once carried a ruling), and
    ``active_refund_decision`` treats withdrawn decisions as inactive
    everywhere: release paths reopen and sweepers stop re-driving.

    Refused while money may still move: a payment already settled is moot,
    and a refund leg with a live hash or in-flight marker must resolve
    first — withdrawing there and releasing is the double payment.
    """
    import copy as _copy

    from ...payments.services.payments_refund import active_refund_decision

    payment = await run_in_threadpool(session.get, JobPayment, payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="payment not found")
    if payment.status in ("refunded", "released"):
        raise HTTPException(status_code=409, detail=f"the payment is already {payment.status} — nothing to withdraw")
    decision = active_refund_decision(payment.meta_data)
    if decision is None:
        raise HTTPException(status_code=409, detail="no active refund decision on this payment")
    if payment.refund_transaction_hash:
        raise HTTPException(
            status_code=409,
            detail="a refund transaction hash is recorded — the leg may still seal; let the refund-hash audit resolve it first",
        )
    meta = payment.meta_data or {}
    raw_inflight = meta.get("refund_inflight_first_at")
    if raw_inflight:
        # #5266: the mark ends. It is stamped on every accepted try, so it
        # reads "a refund leg was last admitted at T" — while the chain keeps
        # answering inflight T stays fresh and withdrawing stays refused,
        # because a leg may still seal and releasing after withdrawing is the
        # double payment. The mempool TTL is one hour: once T is older than
        # the shared bound every leg that could still seal has long dropped
        # (the same reasoning the ruling-replacement gate already applies to
        # this very mark), and locking the correction path forever is how a
        # chain-refused refund strands the escrow with no way to pay anyone.
        # An unparseable mark cannot time anything — fail closed; the next
        # accepted try rewrites it cleanly.
        bound = timedelta(seconds=max_release_425_seconds())
        now = datetime.now(UTC)
        try:
            stamped = datetime.fromisoformat(str(raw_inflight))
            if stamped.tzinfo is None:
                stamped = stamped.replace(tzinfo=UTC)
            still_waiting = now - stamped <= bound
        except (TypeError, ValueError):
            still_waiting = True
        if still_waiting:
            raise HTTPException(
                status_code=409,
                detail="a refund is in flight on-chain — withdrawing now and releasing is the double payment; let it resolve first",
            )
    new_meta = _copy.deepcopy(meta)
    now_iso = datetime.now(UTC).isoformat()
    new_meta["refund_decision"]["withdrawn_at"] = now_iso
    new_meta["refund_decision"]["withdrawn_by"] = user["sub"]
    new_meta["refund_decision"]["withdraw_reason"] = req.reason
    # #5234: a backing "refund" ruling is taken back with the decision —
    # withdrawing only the decision is a lie: the sweeper reads the RULING
    # and re-generates the refund every pass, so the operator is told the
    # refund is withdrawn while it continues, and nothing can pay the
    # provider. The ruling is stamped, not erased — the dispute evidence
    # chain survives exactly as the decision's does.
    ruling = new_meta.get("operator_ruling")
    if isinstance(ruling, dict) and ruling.get("outcome") == "refund" and not ruling.get("withdrawn_at"):
        ruling["withdrawn_at"] = now_iso
        ruling["withdrawn_by"] = user["sub"]
        ruling["withdraw_reason"] = req.reason
    payment.meta_data = new_meta
    session.add(payment)
    await run_in_threadpool(session.commit)
    logger.info("Admin %s withdrew the refund decision on payment %s: %s", user["sub"], payment_id, req.reason)
    return {
        "payment_id": payment_id,
        "withdrawn_at": new_meta["refund_decision"]["withdrawn_at"],
        "withdrawn_by": user["sub"],
        "reason": req.reason,
    }


@router.get("/debug-settings", summary="Debug settings")
@rate_limit(rate=100, per=60)
def debug_settings(request: Request, user: AdminDep) -> dict:
    def mask_keys(keys: list[str]) -> list[str]:
        return [key[:8] + "..." if len(key) > 8 else "***" for key in keys]

    return {
        "admin_api_keys": mask_keys(settings.admin_api_keys),
        "client_api_keys": mask_keys(settings.client_api_keys),
        "miner_api_keys": mask_keys(settings.miner_api_keys),
        "app_env": getattr(settings, "app_env", "unknown"),
    }


@router.post("/debug/create-test-miner", summary="Create a test miner for debugging")
@rate_limit(rate=10, per=60)
def create_test_miner(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    # OLD: admin_key: Annotated[str, Depends(require_admin_key())],
    # NEW: JWT auth with admin role
    user: AdminDep,
) -> dict[str, str]:
    """Create a test miner for debugging market sync"""
    try:
        from uuid import uuid4

        from ...infrastructure.domain import Miner

        miner_id = "debug-test-miner"
        session_token = uuid4().hex
        existing_miner = session.get(Miner, miner_id)
        if existing_miner:
            existing_miner.status = "ONLINE"
            existing_miner.last_heartbeat = datetime.now(UTC)
            existing_miner.session_token = session_token
            session.add(existing_miner)
            session.commit()
            return {"status": "updated", "miner_id": miner_id, "message": "Existing miner updated to ONLINE"}
        miner = Miner(
            id=miner_id,
            capabilities={
                "gpu_memory": 8192,
                "models": ["qwen3:8b"],
                "pricing_per_hour": "0.5",
                "gpu": "RTX 4090",
                "gpu_memory_gb": 8192,
                "gpu_count": 1,
                "cuda_version": "12.0",
                "supported_models": ["qwen3:8b"],
            },
            concurrency=1,
            region="test-region",
            session_token=session_token,
            status="ONLINE",
            inflight=0,
            last_heartbeat=datetime.now(UTC),
        )
        session.add(miner)
        session.commit()
        session.refresh(miner)
        logger.info("Created test miner: %s", miner_id)
        return {
            "status": "created",
            "miner_id": miner_id,
            "session_token": session_token,
            "message": "Test miner created successfully",
        }
    except _OPS_ERRORS:
        logger.error("Failed to create test miner")
        raise HTTPException(status_code=500, detail="Failed to create test miner") from None


@router.get("/stats", summary="Get coordinator stats")
@rate_limit(*parse_rate_limit(settings.rate_limit_admin_stats))
@cached(**get_cache_config("job_list"))
def get_stats(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    # OLD: api_key: str = Header(default=None, alias="X-Api-Key")
    # NEW: JWT auth with admin role
    user: AdminDep,
) -> dict[str, int]:
    logger.debug("JWT auth validation successful for admin: %s", user["sub"])
    JobService(session)
    from sqlmodel import func, select

    from ...infrastructure.domain import Job

    total_jobs = session.execute(select(func.count()).select_from(Job)).scalar_one()
    active_jobs = session.execute(
        select(func.count()).select_from(Job).where(col(Job.state).in_(["QUEUED", "RUNNING"]))
    ).scalar_one()
    miner_service = MinerService(session)
    miners = miner_service.list_records()
    avg_job_duration = sum(miner.average_job_duration_ms for miner in miners if miner.average_job_duration_ms) / max(
        len(miners), 1
    )
    return {
        "total_jobs": int(total_jobs or 0),
        "active_jobs": int(active_jobs or 0),
        "online_miners": miner_service.online_count(),
        "avg_miner_job_duration_ms": int(round(avg_job_duration)),
    }


@router.get("/jobs", summary="List jobs")
@rate_limit(rate=100, per=60)
def list_jobs(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    # OLD: admin_key: Annotated[str, Depends(require_admin_key())],
    # NEW: JWT auth with admin role
    user: AdminDep,
) -> dict[str, list[dict]]:
    from ...infrastructure.domain import Job
    from ..services.jobs import _JOB_LIST_DEFER_OPTIONS

    # #3864: this view only reads scalar columns — defer the megabyte-class
    # Job JSON blobs so the page query does not materialize them.
    jobs = (
        session.execute(
            select(Job).options(*_JOB_LIST_DEFER_OPTIONS).order_by(desc(Job.requested_at)).limit(100)  # type: ignore[arg-type]
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "job_id": job.id,
                "state": job.state,
                "client_id": job.client_id,
                "assigned_miner_id": job.assigned_miner_id,
                "requested_at": job.requested_at.isoformat(),
            }
            for job in jobs
        ]
    }


@router.get("/miners", summary="List miners")
@rate_limit(rate=100, per=60)
def list_miners(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    # OLD: admin_key: Annotated[str, Depends(require_admin_key())],
    # NEW: JWT auth with admin role
    user: AdminDep,
) -> dict[str, list[dict]]:
    from sqlmodel import select

    from ...infrastructure.domain import Miner

    # Bounded: the fleet miner count is small, but the endpoint must not load
    # an unbounded table if it ever grows (#3840 MEM-COORD-SQL-ALL-1).
    miners = session.execute(select(Miner).order_by(Miner.id).limit(1000)).scalars().all()
    miner_list = [
        {
            "miner_id": miner.id,
            "status": miner.status,
            "inflight": miner.inflight,
            "concurrency": miner.concurrency,
            "region": miner.region,
            # #2537: the miner CLI merges partial capability updates onto
            # this record — without it a PUT would have to resend (or
            # wipe) fields the caller never mentioned.
            "capabilities": miner.capabilities,
            "last_heartbeat": miner.last_heartbeat.isoformat(),
            "average_job_duration_ms": miner.average_job_duration_ms,
            "jobs_completed": miner.jobs_completed,
            "jobs_failed": miner.jobs_failed,
            "last_receipt_id": miner.last_receipt_id,
        }
        for miner in miners
    ]
    return {"items": miner_list}


@router.get("/status", summary="Get system status", response_model=None)
@rate_limit(rate=100, per=60)
def get_system_status(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    # OLD: admin_key: Annotated[str, Depends(require_admin_key())],
    # NEW: JWT auth with admin role
    user: AdminDep,
) -> dict[str, Any]:
    """Get comprehensive system status for admin dashboard"""
    try:
        JobService(session)
        from sqlmodel import func, select

        from ...infrastructure.domain import Job

        total_jobs = session.execute(select(func.count()).select_from(Job)).scalar_one()
        active_jobs = session.execute(
            select(func.count()).select_from(Job).where(col(Job.state).in_(["QUEUED", "RUNNING"]))
        ).scalar_one()
        completed_jobs = session.execute(select(func.count()).select_from(Job).where(Job.state == "COMPLETED")).scalar_one()
        failed_jobs = session.execute(select(func.count()).select_from(Job).where(Job.state == "FAILED")).scalar_one()
        miner_service = MinerService(session)
        miners = miner_service.list_records()
        online_miners = miner_service.online_count()
        avg_job_duration = sum(miner.average_job_duration_ms for miner in miners if miner.average_job_duration_ms) / max(
            len(miners), 1
        )
        import sys

        import psutil

        system_info = {
            "cpu_percent": psutil.cpu_percent(interval=1),
            "memory_percent": psutil.virtual_memory().percent,
            "disk_percent": psutil.disk_usage("/").percent,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        return {
            "jobs": {
                "total": int(total_jobs or 0),
                "active": int(active_jobs or 0),
                "completed": int(completed_jobs or 0),
                "failed": int(failed_jobs or 0),
            },
            "miners": {
                "total": len(miners),
                "online": online_miners,
                "offline": len(miners) - online_miners,
                "avg_job_duration_ms": int(round(avg_job_duration)),
            },
            "system": system_info,
            "status": "healthy" if online_miners > 0 else "degraded",
        }
    except _OPS_ERRORS:
        logger.error("Failed to get system status")
        return {"status": "error", "error": "Failed to get system status"}


# ============================================================================
# MIGRATION NOTES: API Key to JWT Auth
# ============================================================================
#
# Migration completed: 2025-01-XX
#
# Changes made:
# 1. Import change:
#    OLD: from ..deps import require_admin_key
#    NEW: from ....auth import AdminDep
#
# 2. Dependency changes:
#    - create_test_miner: admin_key -> user: AdminDep
#    - get_stats: api_key header -> user: AdminDep
#    - list_jobs: admin_key -> user: AdminDep
#    - list_miners: admin_key -> user: AdminDep
#    - get_system_status: admin_key -> user: AdminDep
#
# 3. Routes NOT migrated (kept as-is):
#    - /debug-settings: Public endpoint (no auth)
#    - /test-key: REMOVED 2026-10-17 — an unauthenticated endpoint returning
#      401/200 on whether a presented key is a real admin key is a key-validity
#      oracle (repo-review F7).
#
# 4. JWT benefits:
#    - user["sub"]: Admin user ID
#    - user["role"]: Role verification (admin)
#    - user["exp"]: Token expiration
#    - Centralized auth via security matrix
#
# 5. Client code change:
#    OLD: headers = {"X-Api-Key": "your-api-key"}
#    NEW: headers = {"Authorization": f"Bearer {token}"}
#
# ============================================================================


# The release markers double as in-flight evidence for a 'release' ruling; the
# refund side stamps its own (#5183). A marker younger than the mempool-TTL
# bound means the transaction is plausibly still waiting; older means it almost
# certainly dropped and the operator's correction must not stay locked out.
_INFLIGHT_KEYS = {
    "release": (META_RELEASE_INFLIGHT_FIRST_AT, META_RELEASE_425_FIRST_AT),
    "refund": ("refund_inflight_first_at",),
}


def _fresh_inflight_marker(meta: dict[str, Any], keys: tuple[str, ...], now: datetime) -> str | None:
    bound = timedelta(seconds=max_release_425_seconds())
    for key in keys:
        raw = meta.get(key)
        if not raw:
            continue
        try:
            stamped = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            continue
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=UTC)
        if now - stamped <= bound:
            return key
    return None


def ruling_replacement_verdict(
    meta: dict[str, Any] | None,
    *,
    requested: str,
    sealed_releases: set[str],
    sealed_refunds: set[str],
) -> str | None:
    """Why a ruling must be refused, or None when it may proceed (#5183).

    The chain's final state is out of the operator's hands entirely: once a
    release or refund has sealed, any ruling is fiction — the reconciler
    adopts the chain's answer onto the record, and a contradictory ruling
    stored meanwhile would only be evidence noise.

    Replacing a ruling while ITS settlement is in flight is the audit's
    attack: the first transaction wins the chain race and the record then
    carries a ruling the operator never meant to make. Re-issuing the same
    ruling is the documented retry path and stays open, and replacing a
    ruling whose drive definitively failed — no fresh in-flight evidence —
    stays open too: that is the correction path, not the attack.
    """
    if sealed_releases or sealed_refunds:
        return (
            "the chain has already settled this escrow; no ruling can change that — "
            "the reconciler adopts the chain's answer onto the record"
        )
    meta = meta if isinstance(meta, dict) else {}
    ruling = meta.get("operator_ruling")
    if not isinstance(ruling, dict):
        return None
    existing = ruling.get("outcome")
    if existing == requested or existing not in _INFLIGHT_KEYS:
        return None
    key = _fresh_inflight_marker(meta, _INFLIGHT_KEYS[existing], datetime.now(UTC))
    if key is not None:
        return (
            f"the {existing} ruling's settlement is in flight; replacing it now races the transaction "
            "already waiting — the first one sealed wins and the record would contradict the chain"
        )
    return None


async def _slash_after_buyer_ruling(session: Session, job: Any, payment: JobPayment, req: DisputeResolution) -> None:
    """The post-settlement bond slash of the dispute-resolution route (extracted, c901).

    G5/D1: this is the only place a dispute slashes a bond — an operator has
    ruled against the provider and the refund has actually settled. Slashing
    before the settlement check would burn the bond for a refund that never
    happened, and the ruling stays re-issuable on a 502, so the order
    matters — this helper runs strictly after the settlement gate.
    """
    from ..services.jobs import bond_required_for

    # #4383: dispatch's full predicate — threshold-forced and
    # COORDINATOR_BOND_REQUIRE bonds carry no constraint flag.
    if req.outcome != "refund" or not bond_required_for(job, payment):
        return
    from ...market.services.bond_slashing import BondSlashingService, SlashingCondition

    slash_result = await BondSlashingService(session).slash(job, SlashingCondition.FRAUD, req.reason)
    # #5161: the obligation discharges only when the slash was submitted
    # (the slash service's own durable pending row reconciles from here,
    # #4429) or no bond exists — a transient refusal (unconfigured
    # authority, miner without a wallet, zero amount) leaves it open for
    # the sweep to re-fire.
    await _close_slash_obligation_if_discharged(session, payment, slash_result)


@router.post("/disputes/{job_id}/resolve", summary="Resolve a disputed job payment")
@rate_limit(rate=20, per=60)
async def resolve_dispute(
    request: Request,
    job_id: str,
    req: DisputeResolution,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """Settle a payment the customer rejected, in either direction (G3).

    This is the only path that moves a disputed escrow. It lives under /v1/admin so
    the security matrix restricts it to an operator or arbiter: neither the customer
    who rejected the work nor the provider who did it can rule on their own dispute.

    The refund and release calls are made in the customer's name, which keeps
    PaymentService's ownership check doing its job rather than adding a bypass to it.
    """
    service = JobService(session)
    try:
        job = await run_in_threadpool(service.get_job, job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="job not found") from None
    payment = await run_in_threadpool(session.get, JobPayment, job.payment_id) if job.payment_id else None
    if not payment or payment.status != DISPUTED:
        raise HTTPException(
            status_code=409,
            detail=f"job has no disputed payment to resolve (payment_status={payment.status if payment else job.payment_status})",
        )
    # #5183: refuse a ruling the chain has already overtaken, and refuse to
    # REPLACE a ruling while that ruling's settlement is in flight — the
    # first transaction sent wins the chain race, and replacing mid-flight is
    # how the record ends up carrying a ruling the operator never meant to
    # make. An unreachable node degrades the probe to the record's own
    # in-flight evidence: the settlement drive POSTs to the same node, so a
    # ruling issued during the outage cannot move money in this call either.
    from ...payments.services.settlement_reconciler import SettlementReconciler

    rpc = settings.blockchain_rpc_url.rstrip("/")
    async with httpx.AsyncClient(timeout=10.0) as probe_client:
        sealed_releases = await SettlementReconciler._sealed_settlement_hashes(probe_client, rpc, job_id, "ESCROW_RELEASE")
        sealed_refunds = await SettlementReconciler._sealed_settlement_hashes(probe_client, rpc, job_id, "ESCROW_REFUND")
    refusal = ruling_replacement_verdict(
        dict(payment.meta_data or {}),
        requested=req.outcome,
        sealed_releases=sealed_releases or set(),
        sealed_refunds=sealed_refunds or set(),
    )
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)
    # #5100: persist the ruling BEFORE driving the settlement. The drive does
    # not always finish synchronously — an admitted-but-unsealed leg answers
    # 502 with the payment still disputed — and an unstored ruling meant the
    # stuck-escrow sweeper later auto-refunded the exact side the operator
    # ruled against once the in-flight envelope dropped. The stored ruling is
    # what the sweeper re-drives. Durability order matters: the ruling must be
    # committed before money moves, or a crash between seal and write loses it.
    ruling_meta = dict(payment.meta_data or {})
    ruling_meta["operator_ruling"] = {
        "outcome": req.outcome,
        "reason": req.reason,
        "ruled_at": datetime.now(UTC).isoformat(),
        "ruled_by": user["sub"],
    }
    # #5101: a buyer-won dispute carries a slash obligation from the moment it
    # is ruled. The slash must follow the refund's settlement wherever the
    # settlement lands — a refund that does not settle in this call still owes
    # the bond, and without the stored obligation nothing ever collects it.
    from ..services.jobs import bond_required_for

    if req.outcome == "refund" and bond_required_for(job, payment):
        existing_obligation = ruling_meta.get("slash_obligation")
        if not (isinstance(existing_obligation, dict) and existing_obligation.get("fulfilled_at")):
            ruling_meta["slash_obligation"] = {
                "condition": "fraud",
                "reason": req.reason,
                "ruled_at": ruling_meta["operator_ruling"]["ruled_at"],
                "fulfilled_at": None,
            }
    payment.meta_data = ruling_meta
    session.add(payment)
    await run_in_threadpool(session.commit)
    # #5234 case 2: a release ruling over a stored ACTIVE refund decision
    # cannot drive anything — release_payment refuses before sending, and
    # the generic 502 "did not settle on-chain" sends the operator searching
    # in the wrong place. Name the real blocker and the way out.
    if req.outcome == "release":
        from ...payments.services.payments_refund import active_refund_decision

        if active_refund_decision(payment.meta_data) is not None:
            raise HTTPException(
                status_code=409,
                detail="a stored operator refund decision still owns this payment — withdraw it first "
                "(POST /v1/admin/payments/{payment_id}/withdraw-refund-decision); "
                "the release ruling is stored and re-drives once the decision is withdrawn",
            )
    payment_service = PaymentService(session)
    if req.outcome == "refund":
        settled = await payment_service.refund_payment(job.client_id, job.id, job.payment_id, reason=req.reason, is_admin=True)
        resolved_status = "refunded"
    else:
        settled = await payment_service.release_payment(job.client_id, job.id, job.payment_id, reason=req.reason)
        resolved_status = "released"
    if not settled:
        # Left disputed: the escrow is still funded and the ruling can be re-issued.
        raise HTTPException(
            status_code=502, detail="the " + req.outcome + " did not settle on-chain; the payment stays disputed"
        )
    await _slash_after_buyer_ruling(session, job, payment, req)
    # A-1: surface spot-check evidence in the resolution response so the
    # operator can see the automatic re-execution result alongside their ruling.
    from ...payments.services.payments import PaymentService as _PS

    evidence = await run_in_threadpool(_PS(session).get_dispute_evidence, job.id)
    job.payment_status = payment.status
    session.add(job)
    await run_in_threadpool(session.commit)
    logger.info("Admin %s resolved the dispute on job %s as %s: %s", user["sub"], job.id, req.outcome, req.reason)
    return {
        "job_id": job.id,
        "payment_id": job.payment_id,
        "outcome": req.outcome,
        "payment_status": resolved_status,
        "resolved_at": datetime.now(UTC).isoformat(),
        "spot_check_evidence": evidence,
    }


@router.post("/disputes/auto-adjudicate", summary="Auto-adjudicate disputes with spot-check evidence (S-3)")
@rate_limit(rate=5, per=60)
async def auto_adjudicate_disputes(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """Auto-resolve disputes where spot-check evidence proves a mismatch (S-3).

    Scans all DISPUTED payments for completed spot-check results. When the
    spot-check shows a mismatch (the re-execution produced different output),
    the dispute is auto-refunded and the provider's bond is slashed — the
    evidence is deterministic and the operator's judgment adds nothing.

    Disputes without spot-check evidence (non-deterministic jobs, or
    spot-checks still running) are left for manual resolution via
    /disputes/{{job_id}}/resolve.

    Returns a summary of what was adjudicated.

    Bounded per invocation (#3866 MEM-ADMIN-ADJUDICATE-1): at most a fixed
    number of payments are examined per call — when the cap is hit
    ``truncated`` is true and ``scanned`` reports how far the scan got;
    call again to continue (adjudicated rows leave DISPUTED, skipped rows
    are re-scanned). ``adjudicated``/``skipped`` carry only a bounded
    sample of entries each — a response-shape narrowing — while
    ``total_adjudicated``/``total_skipped`` remain exact counts.
    """
    from sqlmodel import select
    from ...payments.acceptance import DISPUTED
    from ...payments.services.payments import PaymentService

    payment_service = PaymentService(session)

    # Find all disputed payments. Keyset pagination (#3840 MEM-COORD-SQL-ALL-1):
    # adjudication moves rows out of DISPUTED, so offset paging would skip
    # rows; ``id > last_id`` stays correct either way, and each batch bounds
    # the rows held in memory at once.
    # #5184: the count matches what the batch scans — EVM rental payments
    # never enter the query, so they are not counted here either; a
    # mismatch between the two numbers would read as phantom truncation.
    total_disputed = await run_in_threadpool(
        lambda: session.execute(
            select(func.count())
            .select_from(JobPayment)
            .where(JobPayment.status == DISPUTED, JobPayment.payment_method != "evm")
        ).scalar_one()
    )

    adjudicated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    adjudicated_total = 0
    skipped_total = 0
    scanned = 0

    last_id = ""
    while scanned < _DISPUTE_SCAN_LIMIT:
        batch = await run_in_threadpool(_disputed_payment_batch, session, last_id)
        if not batch:
            break
        last_id = batch[-1].id

        # Batch the per-row lookups (#3866): one IN() query for the jobs and
        # one for the completed shadow jobs replaces the previous
        # session.get + get_dispute_evidence pair per payment.
        job_ids = list(dict.fromkeys(p.job_id for p in batch if p.job_id))
        jobs_by_id: dict[str, Any] = await run_in_threadpool(_jobs_by_ids, session, job_ids) if job_ids else {}
        evidence_map = await run_in_threadpool(payment_service.get_dispute_evidence_map, list(jobs_by_id))

        for payment in batch:
            if scanned >= _DISPUTE_SCAN_LIMIT:
                break
            scanned += 1
            outcome, entry = await _adjudicate_one_dispute(session, payment_service, payment, jobs_by_id, evidence_map)
            if outcome == "adjudicated":
                adjudicated_total += 1
                if len(adjudicated) < _DISPUTE_RESULT_SAMPLE:
                    adjudicated.append(entry)
            elif outcome == "skipped":
                skipped_total += 1
                if len(skipped) < _DISPUTE_RESULT_SAMPLE:
                    skipped.append(entry)

        if scanned >= _DISPUTE_SCAN_LIMIT:
            break

    return {
        "adjudicated": adjudicated,
        "skipped": skipped,
        "total_disputed": total_disputed,
        "total_adjudicated": adjudicated_total,
        "total_skipped": skipped_total,
        "scanned": scanned,
        "truncated": scanned >= _DISPUTE_SCAN_LIMIT,
    }


@router.post("/payments/prune-orphans", summary="Mark displaced job_payments siblings as terminal bookkeeping")
@rate_limit(rate=10, per=60)
async def prune_orphan_payments(
    request: Request,
    body: PruneOrphanPaymentsBody,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """Terminal-mark ``job_payments`` rows that are not ``job.payment_id``.

    Dry-run by default. Requires the canonical payment and on-chain escrow to
    already be terminal (released/refunded, or void for settlement_failed).
    Never touches the canonical row or chain state.
    """
    from aitbc.network import AsyncAITBCHTTPClient

    from ....config import settings
    from ...payments.services.orphan_payment_pruner import OrphanPaymentPruner
    from ...payments.services.payments_helpers import _lookup_escrow_record

    dry_run = not body.execute
    if body.scan_all and body.job_ids:
        raise HTTPException(status_code=400, detail="pass job_ids or scan_all, not both")
    if not body.scan_all and not body.job_ids:
        raise HTTPException(status_code=400, detail="job_ids or scan_all required")
    try:
        if body.scan_all:
            probe = OrphanPaymentPruner(session)
            job_ids = await run_in_threadpool(probe._job_ids_with_multiple_payments, body.limit)
        else:
            job_ids = list(dict.fromkeys(body.job_ids or []))

        escrows: dict[str, dict[str, Any] | None] = {}

        async def _load_escrows(ids: list[str]) -> None:
            if not ids:
                return
            rpc_url = settings.blockchain_rpc_url.rstrip("/")
            async with AsyncAITBCHTTPClient(timeout=15, api_key=settings.blockchain_rpc_api_key) as client:
                for jid in ids:
                    try:
                        escrows[jid] = await _lookup_escrow_record(rpc_url, client, jid)
                    except _OPS_ERRORS:
                        escrows[jid] = None

        await _load_escrows(job_ids)

        def _lookup(job_id: str) -> dict[str, Any] | None:
            return escrows.get(job_id)

        pruner = OrphanPaymentPruner(session, escrow_lookup=_lookup)
        result = await run_in_threadpool(
            pruner.prune,
            job_ids=job_ids,
            scan_all=False,
            limit=body.limit,
            dry_run=dry_run,
            marked_by=str(user.get("sub") or ""),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    logger.info(
        "Admin %s prune-orphan-payments dry_run=%s actions=%s",
        user.get("sub"),
        dry_run,
        len(result.actions),
    )
    return result.to_dict()


@router.post("/payments/{job_id}/retry-release", summary="Reset and retry a terminally blocked escrow release")
@rate_limit(rate=20, per=60)
async def retry_release(
    request: Request,
    job_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """Give a `settlement_failed` payment back to the release path.

    `release_payment` stops retrying a held payment after
    `COORDINATOR_RELEASE_MAX_ATTEMPTS` failed attempts and marks it
    `settlement_failed`, which takes it out of every sweeper's candidate set.
    That is intentional -- a release that never settles needs a human, not a
    faster retry loop -- but once the blocker is fixed (job state corrected,
    receipt attested, RPC back up) there must be a way back. This route clears
    the attempt counter, moves the payment back to `escrowed`, and tries the
    release once immediately so the operator gets the answer now instead of at
    the next sweep. On failure the counter is simply at 1 again and the normal
    sweeper cadence resumes; on repeated failure the payment returns to
    `settlement_failed` after the same bound.

    The escrow itself never moved -- this only re-arms the release path. A
    refund for the customer remains possible in either state.
    """
    service = JobService(session)
    try:
        job = await run_in_threadpool(service.get_job, job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="job not found") from None
    payment = await run_in_threadpool(session.get, JobPayment, job.payment_id) if job.payment_id else None
    if not payment or payment.status != SETTLEMENT_FAILED:
        raise HTTPException(
            status_code=409,
            detail=f"job has no terminally blocked release (payment_status={payment.status if payment else job.payment_status})",
        )
    meta = dict(payment.meta_data or {})
    # #5185: a stored refund ruling owns the row — re-arming the release
    # would pay the provider against the operator's recorded decision.
    # Refuse and name the refund command; a 'release' ruling (or none) is
    # exactly the case this route exists for.
    from ...payments.services.stuck_escrow_sweeper import _operator_ruling

    ruling = _operator_ruling(meta)
    if ruling == "refund":
        raise HTTPException(
            status_code=409,
            detail="stored operator ruling is a refund — use POST /v1/payments/{payment_id}/refund "
            "(the operator refund command); a release would pay the provider against the ruling",
        )
    attempts = int(meta.pop(META_RELEASE_ATTEMPTS, 0) or 0)
    meta.pop(META_RELEASE_BLOCKED_AT, None)
    payment.meta_data = meta
    payment.status = "escrowed"
    payment.updated_at = datetime.now(UTC)
    job.payment_status = "escrowed"
    session.add(payment)
    session.add(job)
    await run_in_threadpool(session.commit)
    payment_service = PaymentService(session)
    settled = await payment_service.release_payment(
        job.client_id, job.id, job.payment_id, reason="Operator retry after terminal settlement failure"
    )
    if not settled:
        raise HTTPException(
            status_code=502,
            detail="release still did not settle on-chain; payment is escrowed again with the counter restarted",
        )
    logger.info("Admin %s reset and released the terminally blocked payment on job %s", user["sub"], job.id)
    return {
        "job_id": job.id,
        "payment_id": job.payment_id,
        "payment_status": payment.status,
        "cleared_attempts": attempts,
        "released_at": datetime.now(UTC).isoformat(),
    }


# --- Background sweeper visibility -------------------------------------------
#
# The sweepers are started as run_forever coroutines in main.py and, until this
# endpoint, were reachable from nowhere: BackgroundTaskManager.get_task_status()
# existed but no router called it, so "is the stuck-escrow sweeper actually
# running, and with what batch size" could only be answered by reading journald.


def _sweeper_specs() -> list[tuple[str, Any, Any, str]]:
    """(task name, enabled predicate, class, purpose) for each managed sweeper.

    Imported lazily and per-call, the same way main.py starts them, so that a
    sweeper module failing to import degrades this one row instead of the whole
    admin router.
    """
    from ...infrastructure.services.miner_uptime_sampler import MinerUptimeSampler
    from ...infrastructure.services.miner_uptime_sampler import sampler_enabled as uptime_sampler_enabled
    from ...infrastructure.services.stale_job_reaper import StaleJobReaper
    from ...infrastructure.services.stale_job_reaper import reaper_enabled as stale_job_enabled
    from ...infrastructure.services.stale_miner_reaper import StaleMinerReaper
    from ...infrastructure.services.stale_miner_reaper import reaper_enabled as stale_miner_enabled
    from ...market.services.bond_slash_sweeper import BondSlashSweeper
    from ...market.services.bond_slash_sweeper import sweeper_enabled as bond_slash_enabled
    from ...payments.services.acceptance_sweeper import AcceptanceSweeper
    from ...payments.services.acceptance_sweeper import sweeper_enabled as acceptance_enabled
    from ...payments.services.settlement_reconciler import SettlementReconciler, reconciler_enabled
    from ...payments.services.stuck_escrow_sweeper import (
        StuckEscrowSweeper,
        StrandedEscrowRefundSweeper,
        stranded_escrow_refund_sweeper_enabled,
        stuck_escrow_sweeper_enabled,
    )
    from ...payments.services.zk_refund_sweeper import ZkRefundSweeper, zk_refund_sweeper_enabled

    return [
        (
            "escrow_settlement_reconciler",
            reconciler_enabled,
            SettlementReconciler,
            "Re-drive escrow releases that completed but never settled on-chain",
        ),
        (
            "zk_refund_sweeper",
            zk_refund_sweeper_enabled,
            ZkRefundSweeper,
            "Park escrow for jobs whose ZK receipt could not be verified (operator review, no auto-refund)",
        ),
        (
            "acceptance_window_sweeper",
            acceptance_enabled,
            AcceptanceSweeper,
            "Release escrow once the customer acceptance window expires",
        ),
        (
            "stuck_escrow_sweeper",
            stuck_escrow_sweeper_enabled,
            StuckEscrowSweeper,
            "Refund escrow stuck in canceled, failed, expired or unresolved-disputed states",
        ),
        (
            "stranded_escrow_refund_sweeper",
            stranded_escrow_refund_sweeper_enabled,
            StrandedEscrowRefundSweeper,
            "Refund failed payments whose escrow lock sealed after the payment failure",
        ),
        (
            "bond_slash_sweeper",
            bond_slash_enabled,
            BondSlashSweeper,
            "Slash provider bonds when a slashing condition is detected",
        ),
        (
            "stale_miner_reaper",
            stale_miner_enabled,
            StaleMinerReaper,
            "Mark miners whose last heartbeat is stale as OFFLINE",
        ),
        (
            "stale_job_reaper",
            stale_job_enabled,
            StaleJobReaper,
            "Expire abandoned QUEUED/RUNNING jobs whose TTL passed or whose miner went dark",
        ),
        (
            "miner_uptime_sampler",
            uptime_sampler_enabled,
            MinerUptimeSampler,
            "Record per-miner availability samples for reputation uptime",
        ),
    ]


def _extra_config(name: str) -> dict[str, Any]:
    """Settings a sweeper reads but does not store on itself.

    The acceptance sweeper is the case that matters: its most consequential
    knob is the window length, which lives in the acceptance module and gates
    whether the sweeper runs at all, so omitting it would leave the row looking
    fully described while hiding the setting an operator actually asks about.
    """
    if name == "acceptance_window_sweeper":
        from ...payments.acceptance import default_window_seconds, max_window_seconds

        return {
            "acceptance_window_seconds": default_window_seconds(),
            "acceptance_window_max_seconds": max_window_seconds(),
        }
    return {}


def _sweeper_config(factory: Any) -> dict[str, Any]:
    """Read a sweeper's effective settings off a throwaway instance.

    Every sweeper resolves its own env vars in __init__ and stores them as plain
    public attributes, so constructing one is how you learn what the running
    task is actually using. Construction is side-effect free - it reads the
    environment and builds a session factory; it opens no session and, in the
    zk escrow case, creates the file lock object without acquiring it.
    """
    try:
        instance = factory()
    except _OPS_ERRORS as exc:  # pragma: no cover - defensive
        logger.warning("Could not read sweeper config for %s: %s", factory, exc)
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {
        name: value
        for name, value in sorted(vars(instance).items())
        if not name.startswith("_") and isinstance(value, int | float | str | bool)
    }


def collect_sweeper_report() -> dict[str, Any]:
    """Build the sweeper report. Split out from the route so it can be tested
    without standing up the app, and so the route stays a thin wrapper."""
    from ....core.lifecycle import get_task_manager
    from ....core.sweeper_leader import ROLE_LEADER, ROLE_STANDBY, get_leader_lock

    statuses = get_task_manager().get_task_status()
    leader = get_leader_lock()
    standby = leader.role == ROLE_STANDBY
    leader_pid = leader.leader_pid() if leader.role in (ROLE_LEADER, ROLE_STANDBY) else None
    standby_status = (
        f"standby (sweeper leader pid {leader_pid})" if leader_pid else "standby (another worker holds the sweeper lock)"
    )

    sweepers: list[dict[str, Any]] = []
    for name, is_enabled, factory, purpose in _sweeper_specs():
        try:
            enabled = bool(is_enabled())
        except _OPS_ERRORS as exc:  # pragma: no cover - defensive
            logger.warning("Could not evaluate enable flag for %s: %s", name, exc)
            enabled = False
        # A run_forever task that is enabled but absent from the registry was
        # never started; one that is present but not "running" has finished,
        # which for a forever-loop means it crashed out.
        status = statuses.get(name, "not started") if enabled else "disabled"
        # A standby worker starts no sweepers: another worker on this host
        # holds the leader lock and runs them (#769), so absence is expected.
        on_standby = standby and enabled and name not in statuses
        if on_standby:
            status = standby_status
        sweepers.append(
            {
                "name": name,
                "purpose": purpose,
                "enabled": enabled,
                "status": status,
                "healthy": (not enabled) or on_standby or status == "running",
                "config": _sweeper_config(factory) | _extra_config(name),
            }
        )

    known = {entry["name"] for entry in sweepers}
    other_tasks = [{"name": name, "status": status} for name, status in sorted(statuses.items()) if name not in known]

    return {
        "process": "coordinator-api",
        # One worker per host runs the sweepers (#769). sweeper_role is
        # leader, standby, unguarded (lock unusable), disabled (flag off) or
        # pending (startup has not decided yet).
        "leader": leader.runs_sweepers,
        "sweeper_role": leader.role,
        "leader_pid": leader_pid,
        "sweepers": sweepers,
        "degraded": sorted(entry["name"] for entry in sweepers if not entry["healthy"]),
        # Other managed background tasks, so this endpoint never hides one.
        "other_tasks": other_tasks,
        # Runs in the market service, a separate process with its own task
        # registry, so this coordinator cannot see its status. Listed to keep
        # the absence deliberate rather than looking like an omission.
        "external_sweepers": [
            {
                "name": "ipfs_rental_sweeper",
                "process": "market-service",
                "purpose": "Expire IPFS rentals past their grace period",
                "status": "not visible from this process",
            }
        ],
        "checked_at": datetime.now(UTC).isoformat(),
    }


@router.get("/sweepers", summary="List background sweeper tasks, their status and configuration")
@rate_limit(rate=60, per=60)
def list_sweepers(request: Request, user: AdminDep) -> dict[str, Any]:
    """Report every background sweeper this coordinator manages.

    Read-only: it reports what the tasks are doing, it does not start, stop or
    trigger them.

    `status` distinguishes three things that look alike from outside:
    `disabled` means the enable flag is off and no task was ever started,
    `running` means the task is alive, and anything else (`not started`,
    `error: ...`, `cancelled`, `completed`) on an *enabled* sweeper means it
    should be running and is not - a run_forever coroutine that has finished
    has crashed out of its loop.

    Only one worker per host runs the sweepers (`leader`, `sweeper_role`).
    A request served by a standby worker shows each enabled sweeper as
    `standby (sweeper leader pid N)`, which is healthy: the leader runs it.

    `config` is each sweeper's effective settings, read off a fresh instance,
    so it reflects the environment this process was started with rather than
    the documented defaults.
    """
    return collect_sweeper_report()
