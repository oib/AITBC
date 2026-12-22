from __future__ import annotations

import json
import math
import os

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import and_, exists, func, not_, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import defer
from sqlmodel import Session, col, select, update

from fastapi import HTTPException, status

from aitbc.aitbc_logging import get_logger
from aitbc.market.job_routing import (
    MARKET_IPFS_ESCROW_RAIL_JOB_ID_FIELD,
    MARKET_IPFS_ESCROW_RAIL_SOURCE,
    MARKET_IPFS_ESCROW_RAIL_TYPE,
)
from aitbc_shared import JobPayment

from ....schemas import AssignedJob, Constraints, JobCreate, JobResult, JobView
from ...payments.acceptance import deadline_from
from ...payments.provider_binding import miner_wallet_address, same_address
from ...payments.services.payments import PaymentService, _zk_required_for_constraints
from ...zk_applications.services import model_registry
from ..domain import Job, JobReceipt, Miner, effective_concurrency
from ..domain.user import User
from ...reputation.domain.reputation import AgentReputation
from ....contexts.market.domain.provider_bond import (
    _default_bond_min_amount,
    default_bond_coverage_seconds,
    is_provider_eligible,
    longest_appeal_window_seconds,
    reconcile_provider_bond,
)
from ....utils.client_resolver import resolve_client
from ....custom_types import JobState

logger = get_logger(__name__)

# Expected failure surface for the job dispatch/execute helpers:
# filesystem/JSON, data-shape (incl. pydantic ValidationError, a ValueError),
# runtime (incl. ArithmeticError/OverflowError from unbounded duration
# math on legacy rows, #2490), SQLAlchemy session errors, the lazy
# GPURegistry import inside
# _provider_binding_blocks_dispatch, and list indexing. BaseExceptions
# still propagate; business-logic ValueErrors are still re-raised after
# the FAILED transition in execute_job.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    ArithmeticError,
    RuntimeError,
    ImportError,
    SQLAlchemyError,
    InvalidOperation,
)

# G3: these keys are server-only; clients must not be able to set them at job
# creation, or they could forge spot-check evidence and trigger auto-adjudication.
_SERVER_ONLY_CONSTRAINT_KEYS = frozenset({"shadow_mode", "spot_check_for", "spot_check_result"})

# P2.3: high-value jobs require an active/locked provider performance bond.
_BOND_THRESHOLD_AIT = Decimal(os.getenv("COORDINATOR_BOND_HIGH_VALUE_THRESHOLD", "10"))
_BOND_REQUIRE = os.getenv("COORDINATOR_BOND_REQUIRE", "false").lower() == "true"

# G5: miners that have not heartbeated recently should not block dispatch for
# currently active miners. The heartbeat interval is typically 15s; allow a
# generous 5-minute window before treating a miner as stale for dispatch decisions.
_MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS = int(os.getenv("COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS", "300"))

# R12-07-RESOURCE-EXHAUSTION-1: unpriced jobs dispatch without payment, so a
# single submitter could otherwise fill the queue with free GPU work. Bound
# the non-terminal jobs one client may hold at once.
_MAX_INFLIGHT_JOBS_PER_CLIENT = int(os.getenv("COORDINATOR_MAX_INFLIGHT_JOBS_PER_CLIENT", "50"))


def _market_ipfs_escrow_rail_clause():
    """SQL form of ``aitbc.market.job_routing.is_market_ipfs_escrow_rail``.

    #2970: market IPFS rentals create a coordinator row only to carry escrow
    #and payment state; the provider's ``ipfs_pinning_sweeper`` owns the paid
    #hosting lifecycle. Excluding the rail in SQL keeps it out of the bounded
    #dispatch scan and the per-client inflight cap, not just out of the
    #per-candidate claim path.
    """
    return and_(
        Job.payload["type"].as_string() == MARKET_IPFS_ESCROW_RAIL_TYPE,
        Job.payload["source"].as_string() == MARKET_IPFS_ESCROW_RAIL_SOURCE,
        func.coalesce(Job.payload[MARKET_IPFS_ESCROW_RAIL_JOB_ID_FIELD].as_string(), "") != "",
    )


def _begin_inflight_cap_scope(session: Session) -> None:
    """Dialect-specific writer serialization for count-then-insert cap checks (#2001).

    PostgreSQL serializes on ``SELECT … FOR UPDATE`` of the client user row;
    SQLite drops ``FOR UPDATE``, so we take the file write lock up front with
    ``BEGIN IMMEDIATE`` (same pattern as agent coin-request registration).
    """
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _lock_client_for_inflight_cap(session: Session, client_id: str) -> None:
    row = session.exec(select(User).where(User.id == client_id).with_for_update()).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Client not found: {client_id}",
        )


def bond_required_for(job: Job, payment: JobPayment | None = None) -> bool:
    """Return True if the job requires a performance bond check."""
    constraints = Constraints.from_record(job.constraints) if isinstance(job.constraints, dict) else Constraints()
    if constraints.bond_required:
        return True
    if _BOND_REQUIRE:
        return True
    if payment is not None and _BOND_THRESHOLD_AIT >= 0:
        return payment.amount >= _BOND_THRESHOLD_AIT
    if job.payment_amount is not None and _BOND_THRESHOLD_AIT >= 0:
        return job.payment_amount >= _BOND_THRESHOLD_AIT
    return False


def bond_required_for_job(session: Session, job: Job) -> bool:
    """``bond_required_for`` plus the persisted payment row (#4383).

    Slash/sweep/adjudication callers only hold the job; the payment lookup
    keeps the threshold path identical to the dispatch-time decision.
    """
    payment = session.get(JobPayment, job.payment_id) if job.payment_id else None
    return bond_required_for(job, payment)


# G4: a job whose escrow never locked must not be handed to a miner. The
# market purchase path already refused this case -- market_gpu.py checks
# for "failed"/"skipped" before it returns a job id -- but POST /v1/jobs did not,
# so an escrow failure there was recorded as payment_status="skipped" and the job
# stayed dispatchable. A provider then burned GPU time for work nobody paid for.
#
# The allowlist is deliberate. "escrowed" is the state the rest of the payment
# path treats as funds-locked: settlement_reconciler queries it, and miner.py will
# only release from it. "confirmed" is written only by the gated EVM funding path
# once the buyer's on-chain rental is verified funded (#3070 CRIT-2): the money
# is committed on-chain, so the job must dispatch — settlement is reconciled
# on-chain by EvmSettlementSweeper, not via coordinator escrow. Anything else --
# pending, skipped, failed, released, refunded, disputed, or a state added
# later -- fails closed.
_PAYMENT_DISPATCHABLE_STATES = frozenset({"escrowed", "confirmed"})
_PAYMENT_REQUIRE = os.getenv("COORDINATOR_REQUIRE_PAYMENT", "true").lower() == "true"


def _payment_blocks_dispatch(job: Job, payment: JobPayment | None = None) -> str | None:
    """Return why a job must not be dispatched, or None if it may run.

    ``payment_status`` is authoritative on ``JobPayment``; the denormalised
    ``Job.payment_status`` is used only as a cache when no payment row is loaded.
    """
    if not _PAYMENT_REQUIRE:
        return None
    if payment is not None:
        payment_status = (payment.status or "").strip().lower()
    else:
        payment_status = (job.payment_status or "").strip().lower()
    if not payment_status:
        if payment is not None and payment.amount > 0:
            return "job is priced but carries no payment record"
        if job.payment_amount is not None and job.payment_amount > 0:
            return "job is priced but carries no payment record"
        return None
    if payment_status in _PAYMENT_DISPATCHABLE_STATES:
        return None
    return f"payment not secured (payment_status={payment_status})"


def _close_unfunded_payment_on_expiry(session: Session, job: Job) -> None:
    """#4910: an expired job's never-escrowed payment must not read ``pending`` forever.

    ``pending`` means the escrow lock was never submitted — no funds moved,
    so the honest close is ``failed``, the same terminal the escrow-error
    path uses. A ``pending`` row already carrying ``escrow_lock_tx_hash``
    has a lock in flight and belongs to the settlement path, not this
    close; ``escrowed``+ rows hold funds and belong to StuckEscrowSweeper's
    refund path. The CAS on ``status == "pending"`` lets a concurrent
    funding transition win. ``job.payment_status`` is the denormalised
    cache — keep it in step with the row.
    """
    payment = session.get(JobPayment, job.payment_id) if job.payment_id else None
    if payment is None:
        payment = session.exec(select(JobPayment).where(JobPayment.job_id == job.id)).first()
    if payment is None or (payment.status or "").strip().lower() != "pending":
        return
    meta = payment.meta_data if isinstance(payment.meta_data, dict) else {}
    if meta.get("escrow_lock_tx_hash") or meta.get("escrow_tx_hash"):
        return
    won = session.execute(
        update(JobPayment)
        .where(col(JobPayment.id) == payment.id, col(JobPayment.status) == "pending")
        .values(status="failed", updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    if getattr(won, "rowcount", 0) != 1:
        session.refresh(payment)
        return
    job.payment_status = "failed"
    logger.info("Closed unfunded payment %s — job %s expired before escrow", payment.id, job.id)


# G2: an escrow names its payee before any miner is chosen, and the chain pays that
# address and no other -- rpc/escrow/{job_id}/release settles to the contract's
# agent_address, and the release call cannot redirect it. Assignment is therefore the
# only point where the payee and the worker can be tied together. Without this a buyer
# could name their own address as the provider, let a real miner do the work, and take
# the money back when the job completed.
_PROVIDER_BINDING_REQUIRE = os.getenv("COORDINATOR_REQUIRE_PROVIDER_BINDING", "true").lower() == "true"


def _provider_binding_blocks_dispatch(
    session: Session, job: Job, miner: Miner, payment: JobPayment | None = None
) -> str | None:
    """Return why this miner must not take this job, or None if it may.

    Only payments in a dispatchable state (``escrowed``/``confirmed`` —
    #3070 made confirmed EVM rentals dispatchable) carry a payee to
    protect. Unpriced work has none, and every other payment state is
    already refused by :func:`_payment_blocks_dispatch`.
    """
    if not _PROVIDER_BINDING_REQUIRE:
        return None
    payment = payment if payment is not None else (session.get(JobPayment, job.payment_id) if job.payment_id else None)
    if not job.payment_id or payment is None or payment.status not in _PAYMENT_DISPATCHABLE_STATES:
        return None
    provider = (payment.meta_data or {}).get("provider_address")
    if not provider:
        return "the escrow records no provider address to pay"
    wallet = miner_wallet_address(miner)
    if not wallet:
        return f"miner {miner.id} registered no wallet_address, so it cannot be the escrow provider"
    if not same_address(wallet, provider):
        return f"miner {miner.id} wallet {wallet} is not the escrow provider {provider}"
    # §4.7: for protected fixed-duration GPU rentals, the miner must own the
    # quoted GPU resource. Without this check a protected job could be
    # dispatched to a miner that does not have the resource the energy quote
    # was priced against, defeating the floor binding.
    if job.protected and job.resource_id:
        from ...market.domain.gpu_market import GPURegistry

        gpu = session.exec(
            select(GPURegistry).where(
                GPURegistry.miner_id == miner.id,
                GPURegistry.resource_id == job.resource_id,
            )
        ).first()
        if gpu is None:
            return f"miner {miner.id} does not own protected resource {job.resource_id}"
    return None


def _spot_check_exclusion_reason(constraints: dict[str, Any], miner: Miner) -> str | None:
    """#4409: why this miner must not claim a spot-check shadow job, or None.

    A shadow re-run exists to catch a dishonest *original* result — but a
    mismatching shadow output becomes dispute evidence for auto-adjudicate
    (refund + FRAUD slash). The original provider could claim the shadow
    and force a 'match' that hides its own bad output; the buyer could
    claim it and force a 'mismatch' that slashes an honest provider.
    ``spot_check_exclude_miner_ids`` binds the conflicting account ids
    (provider's assigned miner + the client's login); ``spot_check_exclude_wallets``
    binds every payout address they declared, which also catches the same
    party running a second miner account. A party using an undeclared
    wallet is not identifiable and stays claimable.
    """
    if not (constraints.get("spot_check_for") or constraints.get("shadow_mode")):
        return None
    if miner.id in (constraints.get("spot_check_exclude_miner_ids") or []):
        return "spot-check shadow excludes the original provider/client miner account"
    wallet = miner_wallet_address(miner)
    if wallet:
        for excluded in constraints.get("spot_check_exclude_wallets") or []:
            if same_address(wallet, excluded):
                return "spot-check shadow excludes the original provider/client payout wallet"
    return None


def _zk_model_blocks_dispatch(job: Job, payment: JobPayment | None = None) -> str | None:
    """Return why a ZK-required job must not be dispatched, or None if it may.

    #2951: the proof gate in ``miner._attach_zk_proof`` can only resolve
    ``unsupported_model`` *after* the miner has run the job, which leaves the
    provider unpaid and the customer refunded. The coordinator knows the
    circuit registry up front, so a job whose ZK requirement combines with a
    model that has no registered circuit is refused here instead of burning
    miner compute. This is the dispatch-side backstop; the submit route
    refuses the same combination before an escrow exists.
    """
    amount = payment.amount if payment is not None else job.payment_amount
    constraints = job.constraints if isinstance(job.constraints, dict) else None
    if not _zk_required_for_constraints(constraints, amount):
        return None
    model_id = model_registry.resolve_model_id(job, None)
    if model_id and model_registry.get_model(model_id) is not None:
        return None
    return f"ZK proof required but model {model_id!r} has no registered circuit"


def _to_utc(dt: datetime | None) -> datetime | None:
    """Make a datetime timezone-aware for comparison; SQLite returns naive datetimes."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


# #2306: a gpu_compute rental's expires_at is a *queue* deadline measured from
# request time — escrow seal-wait plus dispatch delay eat into it, so a job
# that starts RUNNING late can hit expires_at mid-rental and the sweeper
# refunds the buyer while the provider works unpaid. On claim we extend
# expires_at to cover the remaining rental plus submission slack; QUEUED
# expiry is unchanged (a stale rental still must not dispatch).
_GPU_COMPUTE_CLAIM_SLACK_SECONDS = int(os.getenv("COORDINATOR_GPU_JOB_CLAIM_SLACK_SECONDS", "900"))

# #2317: the RUNNING-side counterpart of the claim slack. A gpu_compute
# rental's hard cutoff is ``started_at + purchased duration + slack`` —
# measured from when the job entered RUNNING, not from request or claim
# response time, so a miner restart cannot restart the rental clock.
_GPU_COMPUTE_RENTAL_SLACK_SECONDS = int(
    os.getenv("COORDINATOR_GPU_JOB_RENTAL_SLACK_SECONDS", str(_GPU_COMPUTE_CLAIM_SLACK_SECONDS))
)

# #2490: the payload duration is buyer-controlled and feeds timedelta() in
# the claim path — an unbounded value overflows datetime arithmetic
# (poison-pilling every acquire_next_job poll) or pushes expires_at decades
# out, producing an immortal RUNNING rental that outlives the job TTL
# backstop. Bound it to the same ceiling the miner enforces for execution
# (GPU_COMPUTE_MAX_SECONDS, default 3600) via a coordinator-side setting.
_GPU_COMPUTE_MAX_DURATION_SECONDS = max(1, int(os.getenv("COORDINATOR_GPU_JOB_MAX_DURATION_SECONDS", "3600")))


def _bond_coverage_for_job(job) -> float:
    """#5044: seconds the performance bond must still be locked for this job —
    its explicit duration when set, else the configured max job duration, plus
    the longest slash-appeal window."""
    duration = job.duration_seconds if job.duration_seconds and job.duration_seconds > 0 else None
    if duration is None:
        return float(default_bond_coverage_seconds())
    return float(duration + longest_appeal_window_seconds())


def _raw_payload_duration_seconds(payload: dict[str, Any]) -> float | None:
    """Uncapped rental seconds from a payload, or None when unparseable.

    Non-finite floats (nan/inf) pass through untouched — the submit-side
    validator rejects them while the deadline math treats them as absent.
    """
    raw = payload.get("duration_seconds")
    if raw is None:
        raw = (payload.get("duration_hours") or 0) * 3600
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _gpu_compute_duration_error(payload: dict[str, Any]) -> str | None:
    """Submit-side rejection reason for an out-of-bounds gpu_compute duration."""
    value = _raw_payload_duration_seconds(payload)
    if value is None:
        return None
    if not math.isfinite(value):
        return "gpu_compute duration must be a finite number of seconds"
    if value > _GPU_COMPUTE_MAX_DURATION_SECONDS:
        return f"gpu_compute duration exceeds the maximum of {_GPU_COMPUTE_MAX_DURATION_SECONDS} seconds"
    return None


def _payload_duration_seconds(payload: dict[str, Any]) -> float:
    """Rental seconds from a job payload: ``duration_seconds`` or ``duration_hours``.

    Sanitised for the deadline math (#2490): unparseable and non-finite
    values read as 0 (no extension), and finite values clamp to
    ``_GPU_COMPUTE_MAX_DURATION_SECONDS`` so rows stored before the
    submit-side bound existed can neither overflow ``timedelta`` nor
    stretch a rental past the job TTL.
    """
    value = _raw_payload_duration_seconds(payload)
    if value is None or not math.isfinite(value):
        return 0.0
    return min(value, _GPU_COMPUTE_MAX_DURATION_SECONDS)


def _gpu_compute_claim_expiry(job: Job) -> datetime | None:
    """Return the extended expires_at for a claimed gpu_compute job, or None.

    Covers the payload's rental duration measured from claim time, plus a
    fixed slack for result submission. Returns None for non-gpu_compute
    payloads, missing/invalid durations, or when the existing expires_at
    already reaches further — the extension only ever pushes expiry out,
    never shortens it.
    """
    payload = job.payload or {}
    if payload.get("type") != "gpu_compute":
        return None
    duration_seconds = _payload_duration_seconds(payload)
    if duration_seconds <= 0:
        return None
    extended = datetime.now(UTC) + timedelta(seconds=int(duration_seconds) + _GPU_COMPUTE_CLAIM_SLACK_SECONDS)
    existing = _to_utc(job.expires_at)
    if existing is not None and existing >= extended:
        return None
    return extended


def _gpu_compute_rental_deadline(job: Job) -> datetime | None:
    """#2317: the RUNNING gpu_compute cutoff — ``started_at + duration + slack``.

    This is the deadline that actually bounds a live rental: ``expires_at``
    is a queue/submission deadline that reconcile may legitimately push past
    it. Returns None for non-gpu_compute payloads, missing/invalid durations,
    or rows claimed before ``started_at`` existed — callers then keep the
    plain ``expires_at`` behaviour.
    """
    payload = job.payload or {}
    if payload.get("type") != "gpu_compute":
        return None
    duration_seconds = _payload_duration_seconds(payload)
    started_at = _to_utc(job.started_at)
    if duration_seconds <= 0 or started_at is None:
        return None
    return started_at + timedelta(seconds=int(duration_seconds) + _GPU_COMPUTE_RENTAL_SLACK_SECONDS)


def _expiry_deadline(job: Job) -> datetime | None:
    """The timestamp past which a QUEUED/RUNNING job is expired.

    RUNNING gpu_compute rentals are bounded by their rental deadline, not by
    ``expires_at`` — the queue deadline may legitimately sit inside the
    purchased window while the rental is still live (#2317).
    """
    if job.state == "RUNNING":
        rental_deadline = _gpu_compute_rental_deadline(job)
        if rental_deadline is not None:
            return rental_deadline
    return _to_utc(job.expires_at)


def _assigned_gpu_compute_info(job: Job) -> dict[str, Any] | None:
    """#2317: rental-window fields for the miner's dispatch shape.

    Lets a restarted miner hold only the *remaining* purchased seconds
    instead of re-holding the full duration. ``started_at``/``rental_deadline``
    are None on rows claimed before the column existed — the miner then falls
    back to its previous expires_at behaviour.
    """
    payload = job.payload or {}
    if payload.get("type") != "gpu_compute":
        return None
    duration_seconds = _payload_duration_seconds(payload)
    if duration_seconds <= 0:
        return None
    started_at = _to_utc(job.started_at)
    deadline = _gpu_compute_rental_deadline(job)
    return {
        "started_at": started_at.timestamp() if started_at is not None else None,
        "duration_seconds": duration_seconds,
        "rental_deadline": deadline.timestamp() if deadline is not None else None,
    }


def _claim_update_values(job: Job, miner: Miner) -> dict[str, Any]:
    """Column values for the QUEUED→RUNNING claim CAS, incl. #2306 expiry extension."""
    now = datetime.now(UTC)
    values: dict[str, Any] = {"state": "RUNNING", "assigned_miner_id": miner.id, "started_at": now}
    expiry = _gpu_compute_claim_expiry(job)
    if expiry is not None:
        values["expires_at"] = expiry
    return values


def _offer_binding_allows(job: Job, miner: Miner) -> bool:
    """D3: G1 binds the offer to a specific provider. A job quoted against one
    provider's offer must not be satisfied by another miner, even if that
    miner's general capabilities happen to match the customer's constraints.
    """
    if not job.offer_id:
        return True
    if not job.provider_address:
        logger.info("Job %s (offer %s) has no quoted provider; refusing dispatch", job.id, job.offer_id)
        return False
    wallet = miner_wallet_address(miner)
    if not wallet or not same_address(wallet, job.provider_address):
        logger.info(
            "Job %s (offer %s) is bound to provider %s; miner %s does not match",
            job.id,
            job.offer_id,
            job.provider_address,
            miner.id,
        )
        return False
    return True


def _gpu_constraint_reason(constraints: Constraints, capabilities: dict[str, Any]) -> str | None:
    """First gpu constraint ``capabilities`` fails, or None (#4162)."""
    gpu_specs = capabilities.get("gpus", []) or []
    has_gpu = bool(gpu_specs)
    if constraints.gpu:
        if not has_gpu:
            return f"required gpu '{constraints.gpu}' but miner reports no GPUs"
        names = [gpu.get("name") for gpu in gpu_specs]
        if constraints.gpu not in names:
            return f"required gpu '{constraints.gpu}' not in miner GPUs {names}"
    if constraints.min_vram_gb:
        # Use decimal GB (1000 MB/GB) rather than binary GiB so marketing
        # memory values (e.g. 16 GB) do not reject cards that report a few
        # MiB less than 16 * 1024 (e.g. 16380 MiB for a 16 GB RTX 4060 Ti).
        required_mb = constraints.min_vram_gb * 1000
        if not any((gpu.get("memory_mb") or 0) >= required_mb for gpu in gpu_specs):
            return f"min_vram_gb {constraints.min_vram_gb} exceeds every miner GPU's memory"
    return None


def _gpu_constraints_met(constraints: Constraints, capabilities: dict[str, Any]) -> bool:
    return _gpu_constraint_reason(constraints, capabilities) is None


def _runtime_constraint_reason(constraints: Constraints, capabilities: dict[str, Any]) -> str | None:
    """First runtime constraint ``capabilities`` fails, or None (#4162)."""
    if constraints.cuda:
        cuda_info = capabilities.get("cuda")
        if not cuda_info or constraints.cuda not in str(cuda_info):
            return f"required cuda '{constraints.cuda}' not in miner capabilities"
    if constraints.models:
        available_models = capabilities.get("models", [])
        missing_models = sorted(set(constraints.models) - set(available_models))
        if missing_models:
            return f"required models {missing_models} not in miner capabilities"
    if constraints.max_price is not None:
        price = capabilities.get("price")
        if price is None:
            return "job sets max_price but miner reports no price"
        try:
            price_value = Decimal(str(price))
        except (TypeError, ValueError, InvalidOperation):
            return f"miner price {price!r} is not numeric"
        if price_value > Decimal(str(constraints.max_price)):
            return f"miner price {price_value} exceeds max_price {constraints.max_price}"
    return None


def _runtime_constraints_met(constraints: Constraints, capabilities: dict[str, Any]) -> bool:
    return _runtime_constraint_reason(constraints, capabilities) is None


# #3864 MEM-JOB-BLOB-MATERIALIZE-1: the list endpoints (/v1/jobs,
# /v1/jobs/history, POST /v1/miners/{id}/jobs, miner earnings) used to pull
# full Job rows — including the megabyte-class JSON columns payload/result/
# receipt/constraints/energy_quote_snapshot, caller-controlled up to the
# 10 MiB body cap — for up to 200 rows per call. List views keep every
# JobView field a list consumer can use by deferring the blob columns and
# extracting the handful of scalars views read in SQL. Detail endpoints
# (GET /v1/jobs/{id}, submit/accept/cancel responses, miner dispatch) still
# load full rows through get_job/to_view/list_jobs.
# (the ignores below: sqlmodel types these Mapped columns as their python
# dict type, which defer()'s stub rejects — same workaround as the
# queued-job scan's blob_defers)
_JOB_LIST_DEFER_OPTIONS = (
    defer(Job.payload),  # type: ignore[arg-type]
    defer(Job.result),  # type: ignore[arg-type]
    defer(Job.receipt),  # type: ignore[arg-type]
    defer(Job.constraints),  # type: ignore[arg-type]
    defer(Job.energy_quote_snapshot),  # type: ignore[arg-type]
)


def _job_json_text(column: Any, key: str) -> Any:
    """``column[key].as_string()`` with an untyped hop.

    SQLModel exposes the JSON columns to mypy as their python types —
    ``dict``/``dict | None`` — which rejects ``__getitem__`` even though the
    mapped JSON comparator supports path extraction at runtime. The seven
    list-view extras built from this are inlined into ``list_job_entries``'
    select: mypy cannot expand a starred tuple constant into select()'s
    overloads.
    """
    return column[key].as_string()


@dataclass
class JobListEntry:
    """One list-endpoint row: the Job entity (blob columns deferred) plus the
    scalar JSON fields ``to_list_views`` surfaces in place of the documents."""

    job: Job
    payload_type: str | None = None
    payload_model: str | None = None
    zk_status: str | None = None
    zk_proof: dict[str, Any] | None = None


class JobService:
    def __init__(self, session: Session):
        self.session = session
        self.payment_service = PaymentService(session)

    @staticmethod
    def _apply_payment_terms(job: Job, req: JobCreate, payment_hold: bool) -> None:
        # S25-CURRENCY-DROP-DECISION-1 (#4695): payment terms — amount, token,
        # and status — persist only with a committed amount. An unpaid job
        # deliberately carries no currency: JobCreate.payment_currency always
        # has a schema default, but persisting it without an amount would
        # display a currency for a job that settles nothing. A later
        # POST /v1/payments backfills amount+token (test_payments_refund).
        if req.payment_amount and req.payment_amount > 0:
            job.payment_amount = req.payment_amount
            job.payment_token = req.payment_currency
            job.payment_status = "pending"
        elif payment_hold:
            # #2000: committed non-dispatchable until a payment secures it — the
            # caller prices the job after this commit (the quote needs the id),
            # so an unpriced row must never be pickable in between.
            job.payment_status = "pending"

    def create_job(
        self,
        client_id: str,
        req: JobCreate,
        *,
        ttl_cap: int | None = None,
        enforce_inflight_cap: bool = False,
        payment_hold: bool = False,
    ) -> Job:
        # ``ttl_cap`` bounds client-supplied TTLs on the public submit path.
        # Internal callers (market_gpu bookings, services.py renders) pass
        # server-computed TTLs and leave it None — capping them broke paid
        # GPU bookings and long renders (Validator FAIL on #1948).
        # ``enforce_inflight_cap`` guards public ClientDep surfaces (#1972, #1993):
        # ``/jobs`` submit, services.py renders, and ``/market/gpu/quote``. Paid
        # purchase bookings that open a fresh job still omit it so a capped quote
        # job does not block the funded purchase path.
        ttl = max(req.ttl_seconds, 1)
        if ttl_cap is not None:
            ttl = min(ttl, max(ttl_cap, 1))
        now = datetime.now(UTC)
        if enforce_inflight_cap:
            _begin_inflight_cap_scope(self.session)
        try:
            resolved_client_id, client_ref = resolve_client(self.session, client_id, auto_create=True)
        except ValueError as e:
            # Unresolvable caller identity is a caller error, not a server
            # fault — arbitrary JWT subs must not 500 job submission (#1340).
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
        if enforce_inflight_cap:
            # #2001: serialize cap checks per client — count-then-insert without a row
            # lock allowed concurrent submits to overshoot the limit.
            _lock_client_for_inflight_cap(self.session, resolved_client_id)
            inflight = self.session.execute(
                select(func.count())
                .select_from(Job)
                .where(
                    col(Job.client_id) == resolved_client_id,
                    col(Job.state).in_(("QUEUED", "RUNNING")),
                    not_(_market_ipfs_escrow_rail_clause()),
                )
            ).scalar_one()
            if inflight >= _MAX_INFLIGHT_JOBS_PER_CLIENT:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(f"client already holds {inflight} queued or running jobs (limit {_MAX_INFLIGHT_JOBS_PER_CLIENT})"),
                )
        # G3: drop any server-only keys the client may have tried to smuggle in.
        raw_constraints = (
            req.constraints.model_dump(mode="json") if hasattr(req.constraints, "model_dump") else dict(req.constraints)
        )
        for key in _SERVER_ONLY_CONSTRAINT_KEYS:
            raw_constraints.pop(key, None)
        job = Job(
            client_id=resolved_client_id,
            client_ref=client_ref,
            state="QUEUED",
            payload=req.payload,
            constraints=raw_constraints,
            ttl_seconds=ttl,
            requested_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        self._apply_payment_terms(job, req, payment_hold)
        # G1/D3: a job bought against an offer is bound to that offer's provider,
        # not just to the price. Keep the quoted terms on the job so dispatch
        # matching can consult them without a payment lookup.
        if req.offer_id:
            job.offer_id = req.offer_id
        if req.provider_address:
            job.provider_address = req.provider_address
        self.session.add(job)
        self.session.commit()
        self.session.refresh(job)
        return job

    def _resolve_client_id(self, client_id: str | None) -> str | None:
        if not client_id:
            return None
        try:
            resolved, _ = resolve_client(self.session, client_id, auto_create=False)
            return resolved
        except ValueError:
            return client_id

    def get_job(self, job_id: str, client_id: str | None = None) -> Job:
        query = select(Job).where(Job.id == job_id)
        if client_id:
            query = query.where(Job.client_id == self._resolve_client_id(client_id))
        job = self.session.execute(query).scalar_one_or_none()
        if not job:
            raise KeyError("job not found")
        return self._ensure_not_expired(job)

    def list_receipts(self, job_id: str, client_id: str | None = None) -> list[JobReceipt]:
        self.get_job(job_id, client_id=client_id)
        return list(self.session.execute(select(JobReceipt).where(JobReceipt.job_id == job_id)).scalars().all())

    def _job_filter_clauses(
        self,
        client_id: str | None,
        assigned_miner_id: str | None,
        filters: dict[str, Any],
        *,
        completed_from: datetime | None = None,
        completed_to: datetime | None = None,
    ) -> list[Any]:
        """WHERE clauses shared by ``list_jobs``, ``list_job_entries`` and
        ``count_jobs`` so the three can never drift apart."""
        clauses: list[Any] = []
        if client_id:
            clauses.append(Job.client_id == self._resolve_client_id(client_id))
        if assigned_miner_id:
            clauses.append(Job.assigned_miner_id == assigned_miner_id)
        if "state" in filters:
            clauses.append(Job.state == filters["state"])
        if "job_type" in filters:
            clauses.append(Job.payload["type"].as_string() == filters["job_type"])
        if completed_from:
            clauses.append(col(Job.completed_at) >= completed_from)
        if completed_to:
            clauses.append(col(Job.completed_at) <= completed_to)
        return clauses

    def list_jobs(
        self,
        client_id: str | None = None,
        assigned_miner_id: str | None = None,
        limit: int | None = 20,
        offset: int = 0,
        completed_from: datetime | None = None,
        completed_to: datetime | None = None,
        **filters: Any,
    ) -> list[Job]:
        """List jobs with optional filtering"""
        query = (
            select(Job)
            .where(
                *self._job_filter_clauses(
                    client_id, assigned_miner_id, filters, completed_from=completed_from, completed_to=completed_to
                )
            )
            .order_by(Job.requested_at.desc())  # type: ignore[attr-defined]
        )
        query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        return list(self.session.execute(query).scalars().all())

    def list_job_entries(
        self,
        client_id: str | None = None,
        assigned_miner_id: str | None = None,
        limit: int | None = 20,
        offset: int = 0,
        completed_from: datetime | None = None,
        completed_to: datetime | None = None,
        **filters: Any,
    ) -> list[JobListEntry]:
        """#3864: the same page ``list_jobs`` returns, minus the blob columns.

        Returns :class:`JobListEntry` rows for ``to_list_views`` — the Job
        entity has ``payload``/``result``/``receipt``/``constraints``/
        ``energy_quote_snapshot`` deferred so the SQL never selects them,
        and the few scalars the list JobView still shows come back as extra
        columns. Never pass these entries to ``to_view``/``to_assigned`` —
        touching a deferred attribute lazy-loads the blob per row.
        """
        # select()'s typed overloads cap out below entity + 7 scalar columns,
        # so the extras go on via add_columns (same SQL, untyped hop).
        query = (
            select(Job)
            .options(*_JOB_LIST_DEFER_OPTIONS)
            .add_columns(
                _job_json_text(Job.payload, "type").label("list_payload_type"),
                _job_json_text(Job.payload, "model").label("list_payload_model"),
                _job_json_text(Job.receipt, "zk_status").label("list_zk_status"),
                _job_json_text(Job.receipt, "zk_proof").label("list_zk_proof"),
            )
            .where(
                *self._job_filter_clauses(
                    client_id, assigned_miner_id, filters, completed_from=completed_from, completed_to=completed_to
                )
            )
            .order_by(Job.requested_at.desc())  # type: ignore[attr-defined]
        )
        query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        entries: list[JobListEntry] = []
        for row in self.session.execute(query).all():
            zk_proof_raw = row.list_zk_proof
            zk_proof: dict[str, Any] | None = None
            if zk_proof_raw:
                try:
                    parsed = json.loads(zk_proof_raw)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    zk_proof = parsed
            entries.append(
                JobListEntry(
                    job=row[0],
                    payload_type=row.list_payload_type,
                    payload_model=row.list_payload_model,
                    zk_status=row.list_zk_status,
                    zk_proof=zk_proof,
                )
            )
        return entries

    def count_jobs(
        self,
        client_id: str | None = None,
        assigned_miner_id: str | None = None,
        **filters: Any,
    ) -> int:
        """Count jobs matching the same filters ``list_jobs`` applies (#2453).

        ``total`` on the list endpoints used to be ``len(page)`` — the page
        size, not the match count — so callers could not tell whether more
        rows existed.
        """
        query = select(func.count()).select_from(Job).where(*self._job_filter_clauses(client_id, assigned_miner_id, filters))
        return int(self.session.execute(query).scalar_one())

    def inflight_count(self, client_id: str | None = None) -> int:
        """Non-terminal (QUEUED+RUNNING) jobs held by one client — the same
        set ``create_job``'s inflight cap counts (#2453)."""
        query = (
            select(func.count())
            .select_from(Job)
            .where(col(Job.state).in_(("QUEUED", "RUNNING")), not_(_market_ipfs_escrow_rail_clause()))
        )
        if client_id:
            query = query.where(Job.client_id == self._resolve_client_id(client_id))
        return int(self.session.execute(query).scalar_one())

    def fail_job(self, job_id: str, miner_id: str, error_message: str) -> Job:
        """Mark a job as failed"""
        job = self.get_job(job_id)
        # Only the assigned miner may report failure on a running job — the
        # assignment comes from dispatch and must not be rewritten here.
        if job.assigned_miner_id != miner_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="job is assigned to a different miner")
        if job.state != JobState.running:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"job is {job.state}, not running")
        job.state = "FAILED"
        job.error = error_message
        self.session.add(job)
        self.session.commit()
        self.session.refresh(job)
        return job

    def cancel_job(self, job: Job) -> Job:
        if job.state not in {"QUEUED", "RUNNING"}:
            return job
        job.state = "CANCELED"
        job.error = "canceled by client"
        job.assigned_miner_id = None
        self.session.add(job)
        self.session.commit()
        self.session.refresh(job)
        return job

    def _payment_for(self, job: Job) -> JobPayment | None:
        if not job.payment_id:
            return None
        return self.session.get(JobPayment, job.payment_id)

    def _payment_view_fields(self, job: Job, payment: JobPayment | None) -> dict[str, Any]:
        """The JobView fields sourced from the linked JobPayment row.

        Shared by ``_build_view`` (full row, detail endpoints) and
        ``_build_list_view`` (#3864 list projection) so the two can never
        drift on settlement/offer semantics. ``meta`` is returned alongside
        the view kwargs.
        """
        meta: dict[str, Any] = payment.meta_data if payment and payment.meta_data else {}
        acceptance_deadline: datetime | None = None
        offer_id: str | None = None
        offer_unit_price: Decimal | None = None
        offer_price_unit: str | None = None
        offer_quantity: Decimal | None = None
        if meta:
            # G3: a held payment tells the customer how long they have to object.
            acceptance_deadline = deadline_from(meta)
            offer_id = meta.get("offer_id") or offer_id
            offer_price_unit = meta.get("offer_price_unit") or offer_price_unit
            raw_unit_price = meta.get("offer_unit_price")
            if raw_unit_price:
                try:
                    offer_unit_price = Decimal(str(raw_unit_price))
                except (InvalidOperation, TypeError, ValueError):
                    pass
            raw_quantity = meta.get("offer_quantity")
            if raw_quantity:
                try:
                    offer_quantity = Decimal(str(raw_quantity))
                except (InvalidOperation, TypeError, ValueError):
                    pass
        return {
            "meta": meta,
            "payment_status": payment.status if payment is not None else job.payment_status,
            "payment_amount": payment.amount if payment else job.payment_amount,
            "payment_token": payment.currency if payment else job.payment_token,
            "buyer_address": (payment.meta_data or {}).get("buyer_address") if payment else None,
            "offer_id": offer_id,
            "offer_unit_price": offer_unit_price,
            "offer_price_unit": offer_price_unit,
            "offer_quantity": offer_quantity,
            "acceptance_deadline": acceptance_deadline,
            "escrow_tx_hash": meta.get("escrow_lock_tx_hash"),
            "release_tx_hash": payment.transaction_hash if payment is not None else None,
            "payment_error": meta.get("escrow_error") if payment is not None and payment.status == "failed" else None,
        }

    def _build_view(self, job: Job, payment: JobPayment | None) -> JobView:
        receipt = job.receipt or {}
        zk_proof = receipt.get("zk_proof") or {}
        fields = self._payment_view_fields(job, payment)
        fields.pop("meta")
        return JobView(
            job_id=job.id,
            state=job.state,
            assigned_miner_id=job.assigned_miner_id,
            requested_at=job.requested_at,
            expires_at=job.expires_at,
            error=job.error,
            payment_id=job.payment_id,
            payload=job.payload,
            result=job.result,
            provider_address=job.provider_address,
            node_wallet_address=self.payment_service._get_node_wallet_address() or None,
            zk_status=receipt.get("zk_status"),
            zk_proof_id=zk_proof.get("circuit_hash"),
            **fields,
        )

    def _build_list_view(self, entry: JobListEntry, payment: JobPayment | None) -> JobView:
        """#3864: JobView for a list row — same fields as ``_build_view`` but
        built only from columns that were actually selected.

        ``payload`` is narrowed to the ``type``/``model`` scalars extracted
        in SQL (enough for list consumers like the dashboard's model column)
        and ``result`` is omitted entirely: both documents are the
        megabyte-class blobs the projection exists to avoid. Receipt-derived
        scalars come from the ``_JOB_LIST_EXTRAS`` columns instead of the
        deferred ``receipt``/``constraints`` documents. Fetch the full row
        (``GET /v1/jobs/{id}`` or ``/result``) for the documents.
        """
        job = entry.job
        fields = self._payment_view_fields(job, payment)
        fields.pop("meta")
        payload = {
            key: value for key, value in (("type", entry.payload_type), ("model", entry.payload_model)) if value is not None
        }
        return JobView(
            job_id=job.id,
            state=job.state,
            assigned_miner_id=job.assigned_miner_id,
            requested_at=job.requested_at,
            expires_at=job.expires_at,
            error=job.error,
            payment_id=job.payment_id,
            payload=payload or None,
            result=None,
            provider_address=job.provider_address,
            node_wallet_address=self.payment_service._get_node_wallet_address() or None,
            zk_status=entry.zk_status,
            zk_proof_id=(entry.zk_proof or {}).get("circuit_hash"),
            **fields,
        )

    def to_view(self, job: Job) -> JobView:
        return self._build_view(job, self._payment_for(job))

    def to_views(self, jobs: list[Job]) -> list[JobView]:
        # D4: batch-load JobPayment once for the whole list instead of one
        # session.get(JobPayment, ...) per job.
        payment_ids = [job.payment_id for job in jobs if job.payment_id]
        payments = self._batch_payments(self.session, payment_ids)
        return [self._build_view(job, payments.get(job.payment_id) if job.payment_id else None) for job in jobs]

    @staticmethod
    def _batch_payments(session: Session, payment_ids: list[str]) -> dict[str, JobPayment]:
        """One IN-query JobPayment load shared by ``to_views``/``to_list_views``."""
        if not payment_ids:
            return {}
        statement = select(JobPayment).where(JobPayment.id.in_(payment_ids))  # type: ignore[attr-defined]
        return {p.id: p for p in session.execute(statement).scalars().all()}

    def to_list_views(self, entries: list[JobListEntry]) -> list[JobView]:
        """#3864: batch-build list views from ``list_job_entries`` rows.

        Same payment batch-loading as ``to_views``; the views carry the
        narrowed ``payload`` (type/model only) and no ``result`` — see
        ``_build_list_view``.
        """
        payment_ids = [entry.job.payment_id for entry in entries if entry.job.payment_id]
        payments = self._batch_payments(self.session, payment_ids)
        return [
            self._build_list_view(entry, payments.get(entry.job.payment_id) if entry.job.payment_id else None)
            for entry in entries
        ]

    def to_result(self, job: Job) -> JobResult:
        return JobResult(result=job.result, receipt=job.receipt)

    def assigned_running_jobs(self, miner_id: str) -> list[AssignedJob]:
        """#2315: the miner's RUNNING jobs in ``AssignedJob`` dispatch shape.

        ``/v1/miners/poll`` delivers a job only inside the claim response; a
        lost or failed response strands the row RUNNING with no miner-side
        record. This read-only listing lets the miner reconcile and
        re-dispatch what it never received. Expired rows are transitioned
        here so they never reach the miner; ``miner.inflight`` is untouched
        (the original claim already counted them).
        """
        jobs = self.list_jobs(
            assigned_miner_id=miner_id,
            state=JobState.running.value,
            limit=100,
            offset=0,
        )
        assigned: list[AssignedJob] = []
        for job in jobs:
            job = self._ensure_not_expired(job)
            if job.state == JobState.running:
                self._extend_gpu_rental_expiry(job)
                assigned.append(self.to_assigned(job))
        return assigned

    def _extend_gpu_rental_expiry(self, job: Job) -> None:
        """#2317: keep ``expires_at`` ahead of a live gpu_compute rental window.

        The reconcile listing is the one place a restarted miner learns about
        its RUNNING jobs; pushing ``expires_at`` out to ``rental_deadline +
        slack`` guarantees the miner's own deadline check and any
        ``expires_at``-based guard never cut a resumable rental short. The
        update is conditional on RUNNING and only ever extends — it is
        idempotent across repeated reconcile polls and never moves the deadline
        past ``rental_deadline + slack``. Past the rental deadline the job is
        genuinely dead and normal expiry applies, so nothing is extended.
        """
        if job.state != JobState.running:
            return
        deadline = _gpu_compute_rental_deadline(job)
        if deadline is None:
            return
        now = datetime.now(UTC)
        if deadline <= now:
            return
        new_expiry = deadline + timedelta(seconds=_GPU_COMPUTE_RENTAL_SLACK_SECONDS)
        current = _to_utc(job.expires_at)
        if current is not None and current >= new_expiry:
            return
        result = self.session.execute(
            update(Job)
            .where(col(Job.id) == job.id, col(Job.state) == JobState.running.value)
            .values(expires_at=new_expiry)
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) != 1:
            self.session.expunge(job)
            return
        self.session.commit()
        self.session.refresh(job)

    def to_assigned(self, job: Job) -> AssignedJob:
        raw = dict(job.constraints) if isinstance(job.constraints, dict) else {}
        constraints = Constraints.from_record(raw)
        deadline = _to_utc(job.expires_at)
        return AssignedJob(
            job_id=job.id,
            payload=job.payload,
            constraints=constraints,
            expires_at=deadline.timestamp() if deadline else None,
            gpu_compute=_assigned_gpu_compute_info(job),
        )

    # Cap the queued-job scan per dispatch call. Paid work (a linked payment
    # row or a recorded price) is tried before unpriced FIFO work; requested_at
    # remains the tiebreak. The cap only bounds how far a single poll looks
    # ahead when the queue is long.
    _QUEUE_SCAN_LIMIT = 500

    def _reputation_map(self, miners: list[Miner]) -> dict[str, float]:
        """Batch-load reputation scores for a miner set in one query.

        Mirrors _get_miner_reputation's precedence (AgentReputation profile >
        completion ratio) but resolves the profile step for all miners with a
        single IN-select instead of one query per candidate per job.
        Miner-reported ``reputation_score`` metadata is never trusted (#2701).
        """
        need_profile = list(miners)

        profiles: dict[str, AgentReputation] = {}
        if need_profile:
            try:
                rows = (
                    self.session.execute(
                        select(AgentReputation).where(AgentReputation.agent_id.in_([m.id for m in need_profile]))  # type: ignore[attr-defined]
                    )
                    .scalars()
                    .all()
                )
                profiles = {r.agent_id: r for r in rows}
            except _OPS_ERRORS:
                logger.debug("Could not batch-load reputation profiles", exc_info=True)

        out: dict[str, float] = {}
        for m in need_profile:
            rep = profiles.get(m.id)
            if rep is not None and rep.trust_score is not None:
                out[m.id] = max(0.0, min(1.0, rep.trust_score / 1000.0))
                continue
            total = (m.jobs_completed or 0) + (m.jobs_failed or 0)
            out[m.id] = 0.5 if total == 0 else m.jobs_completed / total
        return out

    def acquire_next_job(self, miner: Miner) -> Job | None:
        try:
            now = datetime.now(UTC)
            # #1972: rank on a *secured* payment row only. ``payment_amount`` and
            # ``payment_status="pending"`` are set straight from the request, so
            # ranking on them let unfunded jobs fill the scan window ahead of
            # legitimate work.
            funded = exists().where(
                col(JobPayment.id) == col(Job.payment_id),
                col(JobPayment.status).in_(tuple(_PAYMENT_DISPATCHABLE_STATES)),
            )
            statement = select(Job).where(Job.state == "QUEUED")
            if _PAYMENT_REQUIRE:
                # Rows with no payment row that ``_payment_blocks_dispatch`` would
                # skip anyway never reach the window: only an escrowed cache or an
                # unpriced job passes. Mirrors the gate for payment_id IS NULL.
                status_col = func.lower(func.trim(func.coalesce(Job.payment_status, "")))
                unpriced = and_(status_col == "", func.coalesce(Job.payment_amount, 0) <= 0)
                statement = statement.where(
                    or_(col(Job.payment_id).is_not(None), status_col.in_(tuple(_PAYMENT_DISPATCHABLE_STATES)), unpriced)
                )
            statement = statement.where(not_(_market_ipfs_escrow_rail_clause()))
            statement = statement.order_by(
                funded.desc(),
                Job.requested_at.asc(),  # type: ignore[attr-defined]
            ).limit(self._QUEUE_SCAN_LIMIT)
            # #3817: the scan windows up to _QUEUE_SCAN_LIMIT rows per poll, but
            # payload/result/receipt are megabyte-class JSON blobs and the scan
            # gates only read payload for the rare zk-required row (and for the
            # single job actually claimed). Defer the blob columns so the scan
            # loads row metadata only; the few rows that genuinely need a blob
            # lazy-load exactly that row instead of the whole window wholesale.
            # (the ignore is on the tuple line: sqlmodel types these Mapped
            # columns as their python type, which defer()'s stub rejects)
            blob_defers = (defer(Job.payload), defer(Job.result), defer(Job.receipt))  # type: ignore[arg-type]
            statement = statement.options(*blob_defers)
            jobs = list(self.session.scalars(statement).all())
            if len(jobs) >= self._QUEUE_SCAN_LIMIT:
                logger.warning(
                    "Queued-job scan hit the %d-row cap; deeper jobs deferred to later polls", self._QUEUE_SCAN_LIMIT
                )

            # D1: batch-load payments once for the dispatch gate; the gate no longer
            # trusts the denormalised Job.payment_status copy.
            payment_ids = [j.payment_id for j in jobs if j.payment_id]
            payments = {}
            if payment_ids:
                payments = {
                    p.id: p
                    for p in self.session.execute(select(JobPayment).where(JobPayment.id.in_(payment_ids))).scalars().all()  # type: ignore[attr-defined]
                }

            # Load the pool of online miners once per dispatch decision so we can
            # route high-reputation jobs to the best available provider. Only count
            # miners whose last heartbeat is recent, otherwise stale records with a
            # high reputation block jobs from being picked by active miners.
            cutoff = now - timedelta(seconds=_MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS)
            online_miners = [
                m
                for m in self.session.scalars(select(Miner).where(Miner.status == "ONLINE")).all()
                if (hb := _to_utc(m.last_heartbeat)) is not None and hb >= cutoff
            ]

            # One IN-select resolves every candidate's reputation profile; the
            # per-miner, per-job re-querying was the dominant per-poll cost.
            reputations = self._reputation_map(online_miners + [miner] if miner not in online_miners else online_miners)
            current_reputation = reputations.get(miner.id, self._get_miner_reputation(miner))
            expired: list[Job] = []

            for job in jobs:
                claimed = self._try_claim_queued_job(
                    job, miner, payments, online_miners, current_reputation, reputations, now, expired
                )
                if claimed is not None:
                    return claimed
            if expired:
                # Batch the deferred expiry commits into one write.
                try:
                    self.session.commit()
                    for j in expired:
                        self.session.refresh(j)
                except _OPS_ERRORS as e:
                    logger.warning("Error committing expired jobs: %s", e)
                    self.session.rollback()
            return None
        except _OPS_ERRORS as e:
            logger.error("Error acquiring next job: %s", e)
            raise

    def _dispatch_block_reason(self, job: Job, miner: Miner, payment: JobPayment | None) -> tuple[str, bool] | None:
        """First reason this job must not dispatch to ``miner``, or None.

        Returns ``(reason, miner_scoped)`` — miner_scoped marks reasons that
        only bind this provider (provider binding), not the job itself.
        """
        unpaid_reason = _payment_blocks_dispatch(job, payment)
        if unpaid_reason:
            return unpaid_reason, False
        zk_reason = _zk_model_blocks_dispatch(job, payment)
        if zk_reason:
            return zk_reason, False
        mismatch_reason = _provider_binding_blocks_dispatch(self.session, job, miner, payment)
        if mismatch_reason:
            return mismatch_reason, True
        return None

    def _try_claim_queued_job(
        self,
        job: Job,
        miner: Miner,
        payments: dict[Any, JobPayment],
        online_miners: list[Miner],
        current_reputation: float,
        reputations: dict[str, float],
        now: datetime,
        expired: list[Job],
    ) -> Job | None:
        try:
            job = self._ensure_not_expired(job, expired)
            if job.state != "QUEUED":
                return None
            if job.expires_at:
                expires_at = _to_utc(job.expires_at)
                if expires_at and expires_at <= now:
                    return None
            payment = payments.get(job.payment_id)
            block = self._dispatch_block_reason(job, miner, payment)
            if block is not None:
                reason, miner_scoped = block
                if miner_scoped:
                    logger.info("Job %s is not dispatchable to miner %s: %s", job.id, miner.id, reason)
                else:
                    logger.info("Job %s is not dispatchable: %s", job.id, reason)
                return None
            constraint_reason = self._constraint_block_reason(job, miner, payment)
            if constraint_reason is not None:
                # #4162: every dispatch gate logs its rejection — a silent
                # False here is how a region/gpu/reputation mismatch queued a
                # paid job forever with zero log output.
                logger.info("Job %s does not satisfy miner %s constraints: %s", job.id, miner.id, constraint_reason)
                return None
            if self._has_higher_reputation_miner(job, online_miners, miner, current_reputation, reputations):
                # A better-suited, higher-reputation miner is online and
                # has capacity. Leave this job for them to pick up.
                return None
            # Atomic claim (#1597): the SELECT above only *found* a
            # QUEUED candidate — two miners polling concurrently could
            # both pass every gate and both commit RUNNING, leaving two
            # miners believing they own the job. The conditional
            # UPDATE ... WHERE state='QUEUED' is the compare-and-swap:
            # rowcount != 1 means another dispatcher (or a cancel /
            # expiry write) won the row first, so move to the next
            # candidate instead of overwriting the winner.
            claim = self.session.execute(
                update(Job)
                .where(Job.id == job.id, Job.state == "QUEUED")  # type: ignore[arg-type]
                .values(**_claim_update_values(job, miner))
                .execution_options(synchronize_session=False)
            )
            if getattr(claim, "rowcount", 0) != 1:
                logger.info(
                    "Job %s was claimed by another dispatcher before miner %s; skipping",
                    job.id,
                    miner.id,
                )
                # The in-session copy is stale (still QUEUED); detach it
                # so no later flush can write the losing transition.
                self.session.expunge(job)
                return None
            self.session.commit()
            self.session.refresh(job)
            return job
        except _OPS_ERRORS as e:
            logger.warning("Error checking job %s: %s", job.id, e)
            self.session.rollback()
            return None

    def _ensure_not_expired(self, job: Job, batch: list[Job] | None = None) -> Job:
        # #2317: a RUNNING gpu_compute rental is bounded by its rental
        # deadline (started_at + duration + slack), not expires_at — the
        # queue deadline can legitimately sit inside the purchased window.
        expires_at = _expiry_deadline(job)
        if job.state in {"QUEUED", "RUNNING"} and expires_at and (expires_at <= datetime.now(UTC)):
            result = self.session.execute(
                update(Job)
                .where(col(Job.id) == job.id, col(Job.state).in_({"QUEUED", "RUNNING"}))
                .values(state="EXPIRED", error="job expired")
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0) != 1:
                self.session.expunge(job)
                refreshed = self.session.scalars(select(Job).where(Job.id == job.id)).first()
                return refreshed if refreshed else job
            self.session.refresh(job)
            _close_unfunded_payment_on_expiry(self.session, job)
            if batch is not None:
                # Defer the commit: the dispatch loop adds expired jobs to the
                # batch and commits once after the loop instead of once per row.
                batch.append(job)
            else:
                self.session.commit()
                self.session.refresh(job)
        return job

    def _constraint_block_reason(self, job: Job, miner: Miner, payment: JobPayment | None = None) -> str | None:
        """First constraint ``job`` fails for ``miner``, or None (#4162).

        Mirrors ``_dispatch_block_reason``: the claim path logs the reason at
        info level so a permanently-undispatchable job is visible in the
        journal instead of sitting QUEUED silently. ``_satisfies_constraints``
        stays the boolean view for callers that only need the verdict.
        """
        shadow_reason = _spot_check_exclusion_reason(job.constraints or {}, miner)
        if shadow_reason is not None:
            return shadow_reason
        if not job.constraints:
            return None
        constraints = Constraints.from_record(job.constraints)
        capabilities = miner.capabilities or {}

        if not _offer_binding_allows(job, miner):
            return "offer/provider binding"  # helper already logged the detail
        if constraints.region and constraints.region != miner.region:
            return f"region '{constraints.region}' required but miner region is '{miner.region}'"
        gpu_reason = _gpu_constraint_reason(constraints, capabilities)
        if gpu_reason:
            return gpu_reason
        runtime_reason = _runtime_constraint_reason(constraints, capabilities)
        if runtime_reason:
            return runtime_reason
        if constraints.min_reputation is not None:
            reputation = self._get_miner_reputation(miner)
            if reputation < constraints.min_reputation:
                return f"miner reputation {reputation:.2f} below required {constraints.min_reputation}"
        if not self._bond_check_allows(job, miner, constraints, payment):
            return "performance bond requirement"  # helper already logged the detail
        return None

    def _satisfies_constraints(self, job: Job, miner: Miner, payment: JobPayment | None = None) -> bool:
        return self._constraint_block_reason(job, miner, payment) is None

    def _bond_check_allows(self, job: Job, miner: Miner, constraints: Constraints, payment: JobPayment | None) -> bool:
        if not bond_required_for(job, payment):
            return True
        # #1926: the local ProviderBond row is a projection refreshed on
        # writes — re-verify it against chain before trusting it for a
        # money-moving assignment. Fail closed when the chain can't be
        # consulted (RPC error, no wallet, no bond_id to match).
        if reconcile_provider_bond(self.session, miner.id) is None:
            logger.info(
                "Job %s requires a performance bond; miner %s bond could not be chain-verified",
                job.id,
                miner.id,
            )
            return False
        min_bond = constraints.min_bond_amount if constraints.min_bond_amount is not None else _default_bond_min_amount()
        # #5044: the bond must stay locked for this job's horizon — its time
        # limit plus the longest slash-appeal window — or the deposit can be
        # withdrawn mid-job/mid-appeal and a pending slash has nothing to act
        # on. Jobs without an explicit duration use the configured maximum.
        coverage = _bond_coverage_for_job(job)
        if min_bond is not None and min_bond > 0:
            eligible = is_provider_eligible(self.session, miner.id, min_amount=min_bond, coverage_seconds=coverage)
        else:
            eligible = is_provider_eligible(self.session, miner.id, coverage_seconds=coverage)
        if not eligible:
            logger.info(
                "Job %s requires a performance bond; miner %s is not eligible (min %s)",
                job.id,
                miner.id,
                min_bond,
            )
            return False
        return True

    def _get_miner_reputation(self, miner: Miner) -> float:
        """Return the reputation score for a miner.

        The score comes only from the canonical AgentReputation profile or the
        miner's historical job completion ratio — miner-supplied
        ``reputation_score`` metadata is self-asserted and never trusted for
        dispatch gating (#2701).  A neutral starting value of 0.5 is used for
        miners with no track record so that first-time providers are neither
        favoured nor penalised.
        """
        # Prefer the canonical reputation service profile when available.
        try:
            reputation = (
                self.session.execute(select(AgentReputation).where(AgentReputation.agent_id == miner.id)).scalars().first()
            )
            if reputation and reputation.trust_score is not None:
                # trust_score is on a 0-1000 scale; normalize to 0-1.
                trust_score: float = reputation.trust_score
                return max(0.0, min(1.0, trust_score / 1000.0))
        except _OPS_ERRORS:
            logger.debug("Could not load reputation profile for %s", miner.id, exc_info=True)

        total = (miner.jobs_completed or 0) + (miner.jobs_failed or 0)
        if total == 0:
            return 0.5
        return miner.jobs_completed / total

    def _has_higher_reputation_miner(
        self,
        job: Job,
        online_miners: list[Miner],
        current_miner: Miner,
        current_reputation: float,
        reputations: dict[str, float] | None = None,
    ) -> bool:
        """Check whether a higher-reputation, capable miner is available for a job."""
        constraints = Constraints.from_record(job.constraints) if job.constraints else Constraints()
        for other in online_miners:
            if other.id == current_miner.id:
                continue
            if other.status != "ONLINE":
                continue
            if other.inflight >= effective_concurrency(other):
                continue
            if not self._satisfies_constraints(job, other):
                continue
            other_rep = reputations.get(other.id) if reputations is not None else None
            if other_rep is None:
                other_rep = self._get_miner_reputation(other)
            if constraints.min_reputation is not None:
                if other_rep < constraints.min_reputation:
                    continue
            if other_rep > current_reputation:
                return True
        return False

    def execute_job(self, job_id: str, result: dict[str, Any]) -> Job:
        """
        Execute a job and store results.

        This method processes the actual AI work and updates the job state.
        """
        try:
            statement = select(Job).where(Job.id == job_id)
            job = self.session.scalars(statement).first()
            if not job:
                raise ValueError(f"Job {job_id} not found")
            if job.state != "RUNNING":
                raise ValueError(f"Job {job_id} is not in running state")
            job.state = "COMPLETED"
            job.result = result.get("output")
            # The denormalised copy must never displace the signed receipt of
            # record: a caller-supplied receipt is only adopted when the job has
            # no JobReceipt row (receipt_id unset). The settlement triage found
            # job.receipt drifting from the signed payload — always in the
            # payer-harmful direction — where a later write overwrote it.
            if not job.receipt_id:
                job.receipt = result.get("receipt")
            job.completed_at = datetime.now(UTC)
            if job.requested_at and job.requested_at.tzinfo is None:
                # Same normalization as _to_utc, inline so the assignment target
                # keeps its non-optional datetime type.
                job.requested_at = job.requested_at.replace(tzinfo=UTC)
            self.session.add(job)
            self.session.commit()
            self.session.refresh(job)
            logger.info(
                "Job %s executed successfully",
                job_id,
                extra={"job_id": job_id, "result_size": len(str(result)) if result else 0},
            )
            return job
        except _OPS_ERRORS as e:
            logger.error("Failed to execute job %s: %s", job_id, e)
            self.session.rollback()
            try:
                fail_update = self.session.execute(
                    update(Job)
                    .where(col(Job.id) == job_id, col(Job.state) == "RUNNING")
                    .values(state="FAILED", error=str(e))
                    .execution_options(synchronize_session=False)
                )
                if getattr(fail_update, "rowcount", 0) == 1:
                    self.session.commit()
            except _OPS_ERRORS:
                logger.debug("Failed to mark job %s FAILED after execute error", job_id, exc_info=True)
            raise
