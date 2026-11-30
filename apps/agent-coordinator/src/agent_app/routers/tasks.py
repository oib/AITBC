import asyncio
import inspect
import json
import math
import os
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.payment_escrow import EscrowStatus
from aitbc.rate_limiting import rate_limit

from .. import state
from ..config import settings
from ..models import TaskPayment, TaskSubmission
from ..routing.load_balancer import TaskPriority, refund_cleared_tasks
from ..services.agent_auth import (
    AgentPrincipal,
    authorize_admin_scope,
    authorize_agent_scope,
    authorize_any_principal,
    authorize_escrow_party,
    optional_agent,
)
from ..services.chain_escrow import (
    EscrowRPCError,
    reconcile_rejected_lock,
    reconcile_rejected_refund,
    reconcile_rejected_release,
)
from ..services.escrow_chain_binding import paid_escrow_can_anchor, resolve_escrow_chain_id
from ..services.nonce_store import get_nonce_store

logger = get_logger(__name__)
router = APIRouter()

# #3381: a payment-carrying submission's task_id becomes the on-chain
# escrow job id — it must live in the coordinator's own ``atask_``
# namespace so the rail can never address a market ``job_*`` or
# coordinator-api ``sw_job_*`` escrow on the shared chain.
_TASK_ID_RE = re.compile(r"^atask_[A-Za-z0-9_]{1,64}$")

# #3397: unpaid ids never reach the chain, but they key the assignment and
# dedup stores — non-string values normalized differently across restart
# (int → str coercion split the tombstone) and unbounded/unsafe strings
# are pure surface. Charset covers uuid/atask_ defaults and every legacy
# caller id seen in tests and the CLI.
_UNPAID_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _resolve_task_id(request: TaskSubmission) -> str:
    """Caller-chosen task id, namespace-checked when it addresses the chain.

    Only submissions carrying ``payment`` reach ``/rpc/escrow/{task_id}``;
    those must match ``^atask_[A-Za-z0-9_]{1,64}$`` and get an ``atask_``
    default when absent. Non-payment tasks keep a free-form id — they never
    touch the escrow rail — but it must be a string matching
    ``^[A-Za-z0-9._-]{1,128}$`` (#3397; the ``atask_`` namespace for paid
    ids is #3381).

    #3472: the resolved id is always a non-empty string — an absent,
    ``None``, or empty caller value mints a fresh id rather than falling
    through as ``""`` (which the balancer would treat as absent and
    re-mint, splitting the escrow key from the assignment id).
    """
    raw = request.task_data.get("task_id")
    if raw is not None and not isinstance(raw, str):
        # #3397: int/dict/list ids coerced via str() split the dedup
        # tombstone across restart and surfaced as misleading 502s —
        # refuse them at the edge instead of normalizing.
        raise HTTPException(status_code=400, detail="task_id must be a string")
    if request.payment is None:
        candidate = "" if raw is None else raw.strip()
        if not candidate:
            return str(uuid.uuid4())
        if not _UNPAID_TASK_ID_RE.fullmatch(candidate):
            raise HTTPException(
                status_code=400,
                detail="task_id must match ^[A-Za-z0-9._-]{1,128}$",
            )
        return candidate
    if raw is None:
        return f"atask_{uuid.uuid4().hex}"
    task_id = str(raw)
    if not _TASK_ID_RE.fullmatch(task_id):
        raise HTTPException(
            status_code=400,
            detail="payment-carrying task_id must match ^atask_[A-Za-z0-9_]{1,64}$ (the on-chain escrow namespace)",
        )
    return task_id


def _validate_hire_target(request: TaskSubmission) -> None:
    """#3475: a hire names its provider — refuse contradictory or dangling targets.

    ``task_data.to_agent`` pins distribution to one registry agent and
    ``payment.agent`` names the escrow payee wallet. Fail fast (before any
    escrow is created) when the named agent is not registered, or when the
    agent's bound ``identity_address`` contradicts the payee — either way
    the distributor could only misroute the task or strand the payment.
    """
    to_agent = request.task_data.get("to_agent")
    if to_agent is None:
        return
    if state.agent_registry is None:
        raise HTTPException(status_code=503, detail="Agent registry not available")
    agent = state.agent_registry.get_agent_by_id(str(to_agent))
    if agent is None:
        raise HTTPException(status_code=400, detail=f"to_agent {to_agent} is not a registered agent")
    payee = request.payment.agent if request.payment else None
    identity = agent.identity_address
    if payee and identity:
        from aitbc.crypto.signature_recovery import canonical_address

        try:
            bound = canonical_address(identity) == canonical_address(payee)
        except Exception:  # noqa: BLE001 - unparseable payee cannot match a binding
            bound = False
        if not bound:
            raise HTTPException(
                status_code=400,
                detail=f"to_agent {to_agent} is bound to a different payout wallet than payment.agent",
            )


# Resolves the caller's principal if credentials are present, ``None``
# otherwise — the mode-gated gates decide what ``None`` means per endpoint.
OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]


def _submitter_identity(principal: AgentPrincipal | None) -> str:
    """Stable caller identity for task_id ownership (#3473).

    Unpaid submissions carry no escrow requester to bind ownership to, so
    the resolved principal is the submitter; unauthenticated callers
    (``disabled`` mode — ``advisory`` rejects anonymous callers since #1846)
    share the ``anonymous`` identity.
    """
    return principal.agent_id if principal is not None else "anonymous"


def _unpaid_task_id_guard(
    task_id: str, request: TaskSubmission, principal: AgentPrincipal | None, chain_id: str
) -> dict[str, Any] | None:
    """#3473: unpaid-submit task_id ownership guard.

    Returns the idempotent-replay response when ``task_id`` already has a
    pending assignment owned by this submitter; raises 409 when a
    *different* submitter tries to claim it (admins bypass). Returns
    ``None`` to continue normal submission — always for paid submissions,
    which keep the #1553 escrow-replay semantics.
    """
    if request.payment is not None or state.load_balancer is None:
        return None
    existing = state.load_balancer.get_assignment(task_id)
    if existing is None or existing.status != "pending":
        return None
    owner = existing.submitter or "anonymous"
    caller = _submitter_identity(principal)
    if caller != owner and not (principal is not None and principal.is_admin):
        raise HTTPException(status_code=409, detail="task_id is already assigned to a different submitter")
    return {
        "status": "success",
        "message": "Task already submitted",
        "task_id": task_id,
        "chain_id": chain_id,
        "escrow_id": None,
        "contract_id": None,
        "escrow_status": None,
        "priority": request.priority,
        "submitted_at": datetime.now(UTC).isoformat(),
        "idempotent_replay": True,
    }


async def _paid_task_id_guard(
    task_id: str, request: TaskSubmission, principal: AgentPrincipal | None, chain_id: str
) -> dict[str, Any] | None:
    """#3388: paid-submit replay guard.

    A same-terms replay reuses the live escrow (#1553) but used to still
    enqueue the caller's ``task_data`` — a lost-200 retry could run the
    task twice, and any principal could push its own instructions under a
    victim's funded escrow. Once the escrow is LOCKED or the assignment
    is already pending, the submission is spoken for: return the
    idempotent replay instead of enqueueing. The replay is bound to the
    submitter principal recorded on the assignment/escrow row; rows
    written before this fix carry no recorded principal and stay
    unbound (the no-enqueue rule still protects their funds).
    """
    if request.payment is None or state.load_balancer is None:
        return None
    assignment = state.load_balancer.get_assignment(task_id)
    escrow = None
    if state.payment_escrow is not None:
        # Store read off the loop, same rule as the sweep (#3387).
        escrow = await asyncio.to_thread(state.payment_escrow.get_escrow_for_task, task_id)
    # Only a live paid escrow makes this a paid replay: no escrow means an
    # unpaid assignment owns the task_id (mixed unpaid→paid submit proceeds
    # to fund it), and a terminal escrow falls through to the #3382 409.
    if escrow is None or escrow.status not in (EscrowStatus.PENDING, EscrowStatus.LOCKED):
        return None
    distributed = assignment is not None and assignment.status == "pending"
    locked = escrow.status == EscrowStatus.LOCKED
    if not (distributed or locked):
        return None
    owner = None
    if assignment is not None and isinstance(assignment.submitter, str) and assignment.submitter:
        owner = assignment.submitter
    elif escrow is not None:
        recorded = escrow.metadata.get("submitter")
        owner = recorded if isinstance(recorded, str) and recorded else None
    caller = _submitter_identity(principal)
    if owner is not None and caller != owner and not (principal is not None and principal.is_admin):
        raise HTTPException(status_code=409, detail="task_id is already assigned to a different submitter")
    return {
        "status": "success",
        "message": "Task already submitted",
        "task_id": task_id,
        "chain_id": chain_id,
        "escrow_id": escrow.escrow_id if escrow is not None else None,
        "contract_id": escrow.contract_id if escrow is not None else None,
        "escrow_status": escrow.status.value if escrow is not None else None,
        "priority": request.priority,
        "submitted_at": datetime.now(UTC).isoformat(),
        "idempotent_replay": True,
    }


def _settle_load_balancer_assignment(task_id: str, success: bool, error_message: str | None = None) -> bool:
    """Mark the load-balancer assignment for ``task_id`` terminal (#1749).

    Returns ``True`` when a *pending* assignment was settled. Already-terminal
    or unknown task ids are left alone so a late duplicate report cannot
    double-count metrics. No-op when the balancer is unavailable.
    """
    lb = state.load_balancer
    if lb is None:
        return False
    assignment = lb.get_assignment(task_id)
    if assignment is None or assignment.status != "pending":
        return False
    if success:
        lb.complete_task(task_id, success=True)
    else:
        lb.fail_task(task_id, error_message=error_message)
    return True


def _settle_unpaid_task(task_id: str, principal: AgentPrincipal | None, action: str, success: bool) -> bool:
    """Completion path for tasks that carry no payment escrow (#1749).

    Unpaid submissions never reach the provider-signature checks (there is no
    escrow agent to sign for), so the mode-gated agent-scope check is the auth:
    ``disabled``/``advisory`` keep pre-auth behaviour, ``enforce`` requires a
    principal bound to the assigned agent (admins bypass).
    """
    lb = state.load_balancer
    if lb is None:
        return False
    assignment = lb.get_assignment(task_id)
    if assignment is None or assignment.status != "pending":
        return False
    authorize_agent_scope(principal, assignment.agent_id, action)
    if success:
        lb.complete_task(task_id, success=True)
    else:
        lb.fail_task(task_id, error_message="reported_failed")
    return True


def _lock_escrow_on_chain(escrow: Any, payment: TaskPayment, task_id: str) -> str | None:
    """Anchor ``escrow`` on-chain when the submission carries a lock payload.

    v0.25: a buyer-signed lock_tx settles the escrow on-chain via
    /rpc/escrow/create. Without one there is no lock anchor — and Phase C
    keeps the row PENDING instead of stamping a bookkeeping "locked" with no
    funds behind it: the executor gates work on tx_hash_lock/contract_id, and
    ``locked`` on the record must mean an on-chain anchor exists.

    Returns the ``contract_id`` the chain assigned, or ``None``.
    """
    if state.payment_escrow is None:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    if escrow.status == EscrowStatus.LOCKED:
        # #1553 replay: the escrow for this task already locked on-chain —
        # return its contract id instead of submitting a second lock tx.
        stored_contract_id = escrow.contract_id or escrow.metadata.get("contract_id")
        return stored_contract_id if isinstance(stored_contract_id, str) else None
    submitter = None
    if state.escrow_rpc and (payment.lock_tx or payment.lock_signature):
        from ..services.chain_escrow import make_lock_submitter

        submitter = make_lock_submitter(
            state.escrow_rpc,
            task_id,
            payment.lock_tx,
            payment.lock_signature,
            # #3381: a duplicate create answer is only ours when it returns
            # the lock hash this row already recorded — anything else is a
            # foreign escrow the chain refused to re-verify.
            expected_lock_hash=escrow.tx_hash_lock,
        )
    if submitter is None:
        logger.info(
            "Escrow %s for task %s left PENDING — submission carried no lock anchor",
            escrow.escrow_id,
            task_id,
        )
        return None
    state.payment_escrow.lock(escrow.escrow_id, submitter=submitter)
    contract_id: str | None = submitter.last_response.get("contract_id")  # type: ignore[attr-defined]
    if contract_id:
        # EscrowEntry.contract_id is the store's durable column;
        # keep the metadata mirror for readers and flush both —
        # without persist_entry the mutation dies at restart.
        escrow.contract_id = contract_id
        escrow.metadata["contract_id"] = contract_id
        state.payment_escrow.persist_entry(escrow)
    return contract_id


# The chain's escrow create answers HTTP 425 + Retry-After while the submitted
# ESCROW_LOCK is neither sealed nor visible in the hub mempool — a retryable
# "not confirmed yet", not a rejection. Honour Retry-After when present and
# otherwise back off briefly; only 425 is retried, every other chain error
# still fails the submit immediately.
_LOCK_NOT_CONFIRMED_STATUS = 425
_LOCK_NOT_CONFIRMED_DELAYS = (1.0, 3.0, 5.0)
_LOCK_RETRY_AFTER_CAP_SECONDS = 10.0


def _lock_escrow_on_chain_with_retry(escrow: Any, payment: Any, task_id: str) -> str | None:
    attempts = 1 + len(_LOCK_NOT_CONFIRMED_DELAYS)
    for attempt in range(attempts):
        try:
            return _lock_escrow_on_chain(escrow, payment, task_id)
        except EscrowRPCError as e:
            if e.status_code != _LOCK_NOT_CONFIRMED_STATUS or attempt == attempts - 1:
                raise
            delay = e.retry_after if e.retry_after is not None else _LOCK_NOT_CONFIRMED_DELAYS[attempt]
            delay = min(max(delay, 0.5), _LOCK_RETRY_AFTER_CAP_SECONDS)
            logger.info(
                "Escrow lock for task %s not confirmed yet (HTTP 425); retrying in %.1fs (attempt %d/%d)",
                task_id,
                delay,
                attempt + 2,
                attempts,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


def _create_task_escrow(
    request: TaskSubmission, task_id: str, chain_id: str, submitter: str | None = None
) -> tuple[str | None, str | None, str | None]:
    """Create the payment escrow for a submission (v0.6.5).

    Returns ``(escrow_id, contract_id, escrow_status)`` — all ``None`` when
    the submission carries no payment or escrow is disabled/unavailable.
    ``submitter`` (#3388) is the caller principal recorded on the new
    escrow row's metadata for the paid-replay ownership check."""
    if not (request.payment and settings.task_payment_escrow_enabled and state.payment_escrow):
        return None, None, None
    # #3080 (HIGH-4): the buyer picks timeout_seconds, and the expire sweep
    # auto-refunds any LOCKED escrow past it. A near-zero timeout is a
    # work-theft primitive — the provider starts on a sealed lock, the sweep
    # refunds before it can finish, and the result goes unpaid. Enforce a
    # floor so every escrow outlives a bounded task plus attest latency.
    if request.payment.timeout_seconds < settings.task_payment_min_timeout_seconds:
        raise ValueError(
            f"payment.timeout_seconds must be at least {settings.task_payment_min_timeout_seconds} "
            f"(got {request.payment.timeout_seconds}) — shorter timeouts cannot fund a task"
        )
    # #3389: when both copies name a payload ref they must agree — the signed
    # lock is proxy authority, while task_data is what the provider executes.
    # A mismatch would let the proxy serve bytes other than the task input.
    task_payload_ref = request.task_data.get("payload_ref")
    lock_payload = request.payment.lock_tx.get("payload") if isinstance(request.payment.lock_tx, dict) else None
    lock_payload_ref = lock_payload.get("payload_ref") if isinstance(lock_payload, dict) else None
    if isinstance(lock_payload_ref, str) and task_payload_ref is not None and lock_payload_ref != task_payload_ref:
        raise ValueError("payment.lock_tx payload.payload_ref must match task_data.payload_ref")
    # #1553: task_id is the caller-visible natural key — a retry after a lost
    # response must not mint a second escrow and POST a second on-chain lock.
    # Reuse the still-active escrow for this task; a terminal one refuses the
    # resubmission (#3382 — the chain escrow id is the task_id, so a fresh
    # row would collide with the settled chain record).
    existing = state.payment_escrow.get_escrow_for_task(task_id)
    if existing is not None and existing.status in (EscrowStatus.PENDING, EscrowStatus.LOCKED):
        # The replay is scoped to identical payment terms: task_id is
        # caller-chosen, so a different requester/agent/amount reusing it must
        # not inherit the first submission's escrow — that would let one
        # buyer's retry key hijack (or be hijacked by) another buyer's
        # payment. Mismatched terms are a conflict, not a replay.
        p = request.payment
        # #2864: timeout_seconds and auto_reinvest_pct are escrow terms too —
        # omitting them let a retry with different terms silently inherit the
        # first submission's escrow. Both are recorded on the entry metadata
        # at create time (auto_reinvest_pct already was; timeout_seconds is
        # new). Entries written before this fix lack the keys and compare as
        # None — a mismatched retry conflicts rather than replaying wrong
        # terms, which is the safe direction for a money path.
        same_terms = (
            existing.requester == p.requester
            and existing.agent == p.agent
            and existing.amount == p.amount
            and existing.fee == p.fee
            and existing.chain_id == chain_id
            and existing.metadata.get("timeout_seconds") == str(p.timeout_seconds)
            and existing.metadata.get("auto_reinvest_pct")
            == (str(p.auto_reinvest_pct) if p.auto_reinvest_pct is not None else None)
        )
        if not same_terms:
            raise ValueError(f"task_id {task_id} already has an active escrow with different payment terms")
        escrow = existing
        # #3389: task_data is caller-controlled, so neither a first submit nor
        # a replay may copy payload_ref onto the escrow row. The payload proxy
        # reads the buyer-signed sealed lock instead.
        # #3005: a reused PENDING entry that reaches the chain lock must
        # prove the durable row first — the same contract the new-entry
        # path enforces below. A first submit whose strict write failed
        # leaves a poisoned in-memory PENDING; without this check a retry
        # would seal a funded escrow with no payment row — the orphan
        # failure #2998 exists to prevent.
        if escrow.status == EscrowStatus.PENDING:
            state.payment_escrow.persist_entry(escrow, strict=True)
    elif existing is not None:
        # #3382: the newest row for this task_id is terminal — the chain
        # escrow id IS the task_id, so a "fresh" escrow would collide with
        # the settled chain record: create answers duplicate:true with the
        # OLD lock hash and the old attestation can "release" the new row
        # while no AIT moves. task_id is single-use per chain escrow —
        # resubmit under a new id.
        raise HTTPException(
            status_code=409,
            detail=(
                f"task_id {task_id} already had an escrow that reached "
                f"'{existing.status.value}' — resubmission under the same id is refused; "
                "submit with a new task_id"
            ),
        )
    else:
        escrow = state.payment_escrow.create_escrow(
            task_id=task_id,
            chain_id=chain_id,
            requester=request.payment.requester,
            agent=request.payment.agent,
            amount=request.payment.amount,
            fee=request.payment.fee,
            timeout=request.payment.timeout_seconds,
        )
        # #2864: record the full payment terms on the entry so the replay
        # check above can prove identical terms — timeout_seconds joins
        # auto_reinvest_pct here (P2.4/GAP-43: the release path reads
        # auto_reinvest_pct back off the entry and forwards it to the chain;
        # keep it on the entry so it survives a restart between submit and
        # complete — the store serialises metadata).
        escrow.metadata["timeout_seconds"] = str(request.payment.timeout_seconds)
        if request.payment.auto_reinvest_pct is not None:
            escrow.metadata["auto_reinvest_pct"] = str(request.payment.auto_reinvest_pct)
        # #3388: record the submitting principal so a same-terms replay can
        # be bound to the original submitter once the escrow is live.
        if submitter is not None:
            escrow.metadata["submitter"] = submitter
        # #2998: the durable row must exist BEFORE the chain lock is
        # submitted — a swallowed store failure here is how a funded escrow
        # ends up with no payment row at all. Strict: a write failure aborts
        # the submit before any on-chain side effect.
        state.payment_escrow.persist_entry(escrow, strict=True)
    contract_id = _lock_escrow_on_chain_with_retry(escrow, request.payment, task_id)
    return escrow.escrow_id, contract_id, escrow.status.value


async def _refund_escrow_after_failed_distribution(task_id: str, escrow_id: str | None) -> None:
    """Expedited refund for an escrow that locked on-chain but whose task
    then failed to distribute (#2865).

    A LOCKED entry means the buyer's funds moved on-chain; leaving it to the
    timeout sweep strands them for the full ``timeout_seconds``. Refund
    immediately through the chain refund path; when that fails (RPC down,
    chain refusing), pull ``expires_at`` to now so the next ``expire_stale``
    sweep refunds promptly instead of after the full timeout. PENDING and
    terminal entries have no on-chain funds to return — a same-task_id
    retry replays or replaces them — so they are left alone. Never raises:
    the distribution error is the one the caller must see.
    """
    if state.payment_escrow is None or escrow_id is None:
        return
    try:
        # #3387: manager reads/writes are store I/O — off the event loop.
        entry = await asyncio.to_thread(state.payment_escrow.get_escrow, escrow_id)
        if entry is None or entry.status != EscrowStatus.LOCKED:
            return
        refunded = False
        if state.escrow_rpc is not None:
            from ..services.chain_escrow import make_refund_submitter

            submitter = make_refund_submitter(state.escrow_rpc, task_id, reason="distribution_failed", entry=entry)
            try:
                await asyncio.to_thread(state.payment_escrow.refund, escrow_id, submitter=submitter)
                refunded = True
                logger.warning("Refunded escrow %s for undistributed task %s", escrow_id, task_id)
            except Exception:  # noqa: BLE001 - refund failure falls through to expire-now
                logger.exception(
                    "Immediate refund failed for escrow %s (task %s); expiring for the sweeper",
                    escrow_id,
                    task_id,
                )
        if not refunded:
            # No chain client, or the refund itself failed — expire now so
            # the next expire_stale sweep retries promptly instead of
            # waiting out the full timeout_seconds.
            now = time.time()
            if entry.expires_at is None or entry.expires_at > now:
                entry.expires_at = now
                await asyncio.to_thread(state.payment_escrow.persist_entry, entry)
                logger.warning(
                    "Escrow %s for undistributed task %s expired early — refund deferred to the sweeper",
                    escrow_id,
                    task_id,
                )
    except Exception:  # noqa: BLE001 - refund containment — never mask the distribution error
        logger.exception("Post-distribution refund path failed for escrow %s (task %s)", escrow_id, task_id)


def _entry_lock_sealed(entry: Any) -> bool | None:
    """Seal state of the entry's lock tx for provider-side gating (#3080 HIGH-3).

    ``None`` when there is nothing to probe (bookkeeping escrow, no RPC) or
    the probe failed — readers must treat ``None`` as *not* proven sealed.
    Only a LOCKED entry is probed: terminal rows already settled and a PENDING
    row has no lock tx yet, so the read stays cheap on the hot path.
    """
    if getattr(entry, "status", None) != EscrowStatus.LOCKED or not getattr(entry, "tx_hash_lock", None):
        return None
    from ..services.chain_escrow import lock_tx_sealed

    return lock_tx_sealed(state.escrow_rpc, entry.tx_hash_lock, getattr(entry, "chain_id", None))


def _escrow_state_for_task(task_id: str) -> str | None:
    """Best-effort escrow status for logging after a lock failure (#2738)."""
    if state.payment_escrow is None:
        return None
    try:
        entry = state.payment_escrow.get_escrow_for_task(task_id)
    except Exception:  # noqa: BLE001 - log detail only, never masks the 502
        return None
    if entry is None:
        return None
    status_value = getattr(entry.status, "value", entry.status)
    return f"escrow {entry.escrow_id} is {status_value}"


def _reconcile_entry_lock(entry: Any) -> None:
    """Flip a LOCKED entry to REJECTED when its lock tx died on-chain (#2744).

    Best-effort and read-safe: probe failures leave the entry untouched, and
    only a proven ``rejected`` chain record transitions it. The verdict is
    applied through the manager's attempt-scoped CAS (#3390) — a stale probe
    can never overwrite a newer attempt, and the CAS persists atomically.
    """
    if state.payment_escrow is None:
        return
    if reconcile_rejected_lock(state.escrow_rpc, entry, state.payment_escrow):
        logger.warning(
            "Escrow %s lock rejected on-chain for task %s: %s",
            entry.escrow_id,
            entry.task_id,
            entry.metadata.get("lock_rejected_reason"),
        )


def _reconcile_entry_settlement(entry: Any) -> None:
    """Revert a terminal entry whose settle tx died on-chain (#2926).

    RELEASED/REFUNDED are recorded on mempool admission; a proven rejection
    restores LOCKED so the expire sweep and operator views see the funds as
    still held. Best-effort like the lock reconcile: probe failures leave
    the entry untouched. Applies go through the #3035 attempt CAS (#3390) —
    a settle cycle landing between probe and apply wins, never the stale
    verdict.
    """
    if state.payment_escrow is None:
        return
    for reconcile, reason_key in (
        (reconcile_rejected_release, "release_rejected_reason"),
        (reconcile_rejected_refund, "refund_rejected_reason"),
    ):
        if reconcile(state.escrow_rpc, entry, state.payment_escrow):
            logger.warning(
                "Escrow %s %s rejected on-chain for task %s: %s",
                entry.escrow_id,
                reason_key.removesuffix("_rejected_reason"),
                entry.task_id,
                entry.metadata.get(reason_key),
            )


async def _create_escrow_for_submit(
    request: TaskSubmission, task_id: str, chain_id: str, submitter: str | None = None
) -> tuple[Any, Any, Any]:
    """Run ``_create_task_escrow`` off the loop and map its failures to HTTP.

    ``HTTPException`` passes through (the #3382 terminal-predecessor 409);
    ``ValueError`` is a caller-fixable 400; anything else is a chain-side
    failure — 502 with the reconcile hint, never a silent success.
    ``submitter`` (#3388) is the caller principal recorded on the escrow
    row so a later replay can be bound to the original submitter.
    """
    try:
        return await asyncio.to_thread(_create_task_escrow, request, task_id, chain_id, submitter)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Escrow error: {e}") from None
    except Exception:
        # The exception text is the only place the chain error survives now
        # that it no longer goes out in the response, so log the traceback.
        logger.exception("On-chain escrow lock failed for task %s", task_id)
        # #3387: store read stays off the loop like the sweep it mirrors.
        escrow_state = await asyncio.to_thread(_escrow_state_for_task, task_id)
        if escrow_state:
            logger.info("Escrow state for task %s after submit lock failure: %s", task_id, escrow_state)
        raise HTTPException(
            status_code=502,
            detail=(
                "On-chain escrow lock failed; the task was not distributed. "
                "Retry POST /v1/tasks/submit with the same task_id and payment terms to reconcile."
            ),
        ) from None


@router.post("/tasks/submit")
@rate_limit(rate=50, per=60)
async def submit_task(
    request_http: Request, request: TaskSubmission, background_tasks: BackgroundTasks, principal: OptionalAgent
) -> dict[str, Any]:
    """Submit a task for distribution.

    Phase C: in ``advisory`` and ``enforce`` the call must carry a resolvable
    credential — a buyer agent JWT, ``X-Agent-*`` signed headers or the shared
    operator key (``disabled`` is a no-op; a missing credential is 401 in both
    gated modes). Any resolved principal may submit; payment escrows are bound
    to the buyer by the lock transaction's own signature, not by this check.
    """
    authorize_any_principal(principal, "tasks_submit")
    try:
        if not state.task_distributor:
            raise HTTPException(status_code=503, detail="Task distributor not available")
        try:
            priority = TaskPriority(request.priority.lower())
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid priority: {request.priority}") from None

        # v0.6.5: resolve chain_id (defaults to DEFAULT_CHAIN_ID)
        chain_id = request.chain_id or settings.default_chain_id
        # #3394: a chain-anchored paid escrow must store the chain its lock
        # actually lands on — validate/adopt against the served chain before
        # the id is stamped on the row, the replay guards, and distribution.
        if paid_escrow_can_anchor(request):
            chain_id = await resolve_escrow_chain_id(request)

        task_id = _resolve_task_id(request)
        # #3472: write the resolved id back into task_data BEFORE escrow
        # creation and distribution — the balancer keys the assignment (and
        # the agent-facing message) on task_data["task_id"], so without this
        # a caller-omitted/int/empty id made the escrow and the assignment
        # diverge: the agent completed an id with no escrow and the paid
        # escrow stayed LOCKED until timeout.
        request.task_data["task_id"] = task_id
        _validate_hire_target(request)

        # #3473: unpaid submissions have no escrow requester to bind
        # ownership to — the pending-assignment guard refuses a task_id
        # resubmission from a different submitter and replays for the owner.
        replay = _unpaid_task_id_guard(task_id, request, principal, chain_id)
        if replay is not None:
            return replay

        # #3388: paid submissions have the same replay hazard — a
        # same-terms retry reuses the live escrow but must not re-enqueue
        # the caller's task_data once the escrow is LOCKED or the task is
        # already distributed.
        paid_replay = await _paid_task_id_guard(task_id, request, principal, chain_id)
        if paid_replay is not None:
            return paid_replay

        # v0.6.5: create payment escrow if payment provided and escrow enabled.
        # #1750: the on-chain lock submitter is a synchronous httpx.Client
        # (up to 15s per call) — run the whole escrow create+lock off the
        # event loop or a slow RPC stalls every endpoint and the websocket.
        escrow_id, contract_id, escrow_status = await _create_escrow_for_submit(
            request, task_id, chain_id, _submitter_identity(principal)
        )

        try:
            accepted = await state.task_distributor.submit_task(
                request.task_data,
                priority,
                request.requirements,
                chain_id=chain_id,
                submitter=_submitter_identity(principal),
                payout_agent=request.payment.agent if request.payment else None,
                # #3384: submit_task only enqueues — the real distribution
                # happens later in the worker. Hand it the refund callback
                # so a task that can never be delivered (no eligible agent,
                # every send failed) still returns the locked escrow now
                # instead of stranding buyer funds until the timeout sweep.
                on_distribution_failed=lambda: _refund_escrow_after_failed_distribution(task_id, escrow_id),
            )
        except Exception:
            # #2865: the escrow already locked on-chain — a distribution
            # failure must not strand buyer funds until the timeout sweep.
            await _refund_escrow_after_failed_distribution(task_id, escrow_id)
            raise
        if not accepted:
            # #3470: the bounded distribution queue is full — refuse rather
            # than silently drop; refund the escrow like any failed submit.
            await _refund_escrow_after_failed_distribution(task_id, escrow_id)
            raise HTTPException(
                status_code=503,
                detail="Task distribution queue is full; retry the submission later",
            )
        return {
            "status": "success",
            "message": "Task submitted successfully",
            "task_id": task_id,
            "chain_id": chain_id,
            "escrow_id": escrow_id,
            "contract_id": contract_id,
            "escrow_status": escrow_status,
            "priority": request.priority,
            "submitted_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error submitting task: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/tasks/status")
@rate_limit(rate=200, per=60)
def get_task_status(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Get task distribution statistics"""
    authorize_any_principal(principal, "tasks_status")
    try:
        if not state.task_distributor:
            raise HTTPException(status_code=503, detail="Task distributor not available")
        stats = state.task_distributor.get_distribution_stats()
        return {"status": "success", "stats": stats, "timestamp": datetime.now(UTC).isoformat()}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting task status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/tasks/queues")
@rate_limit(rate=200, per=60)
def get_queue_sizes(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Get task queue sizes"""
    authorize_any_principal(principal, "tasks_queues")
    try:
        if not state.task_distributor:
            raise HTTPException(status_code=503, detail="Task distributor not available")
        queue_sizes = state.task_distributor.get_queue_sizes()
        return {"status": "success", "queue_sizes": queue_sizes, "timestamp": datetime.now(UTC).isoformat()}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting queue sizes: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/tasks/queues/{priority}/clear")
@rate_limit(rate=50, per=60)
async def clear_queue(request: Request, priority: str, principal: OptionalAgent) -> dict[str, Any]:
    """Clear a priority queue.

    Phase C admin/operator-only: ``enforce``/``advisory`` → 401 without a
    principal; ``enforce`` → 403 for a non-admin one while ``advisory`` logs
    ``scope_mismatch`` and allows; ``disabled`` is a no-op.

    #3395: async so the drain runs on the event loop, and every cleared
    task's refund runs — a queued task carrying a locked escrow must not
    be stranded unpaid.
    """
    authorize_admin_scope(principal, "queues_clear")
    try:
        if not state.task_distributor:
            raise HTTPException(status_code=503, detail="Task distributor not available")
        from ..routing.load_balancer import TaskPriority

        try:
            priority_enum = TaskPriority(priority)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid priority: {priority}") from None
        cleared = state.task_distributor.clear_queue(priority_enum)
        cleared_count = await refund_cleared_tasks(cleared, priority=priority)
        return {
            "status": "success",
            "message": f"Cleared {cleared_count} tasks from {priority} queue",
            "priority": priority,
            "cleared_count": cleared_count,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error clearing queue: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/tasks/queues/stats")
@rate_limit(rate=200, per=60)
def get_queue_stats(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Get detailed queue statistics"""
    authorize_any_principal(principal, "tasks_queues_stats")
    try:
        if not state.task_distributor:
            raise HTTPException(status_code=503, detail="Task distributor not available")
        queue_sizes = state.task_distributor.get_queue_sizes()
        distribution_stats = state.task_distributor.get_distribution_stats()
        return {
            "status": "success",
            "queue_sizes": queue_sizes,
            "distribution_stats": distribution_stats,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting queue stats: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# ---------------------------------------------------------------------------
# v0.6.5: Payment escrow endpoints
# ---------------------------------------------------------------------------


@router.get("/tasks/escrow/{escrow_id}")
@rate_limit(rate=200, per=60)
def get_escrow_status(
    request: Request,
    principal: OptionalAgent,
    escrow_id: str,
) -> dict[str, Any]:
    """Get payment escrow status by escrow ID."""
    authorize_any_principal(principal, "tasks_escrow_status")
    if not state.payment_escrow:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = state.payment_escrow.get_escrow(escrow_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Escrow not found")
    authorize_escrow_party(principal, entry.requester, entry.agent, "tasks_escrow_status")
    _reconcile_entry_lock(entry)
    _reconcile_entry_settlement(entry)
    return {
        "status": "success",
        "escrow": {
            "escrow_id": entry.escrow_id,
            "task_id": entry.task_id,
            "chain_id": entry.chain_id,
            "requester": entry.requester,
            "agent": entry.agent,
            "amount": entry.amount,
            "fee": entry.fee,
            "escrow_status": entry.status.value,
            "tx_hash_lock": entry.tx_hash_lock,
            "tx_hash_release": entry.tx_hash_release,
            "tx_hash_refund": entry.tx_hash_refund,
            "lock_sealed": _entry_lock_sealed(entry),
            "lock_rejected_reason": entry.metadata.get("lock_rejected_reason"),
            "release_rejected_reason": entry.metadata.get("release_rejected_reason"),
            "refund_rejected_reason": entry.metadata.get("refund_rejected_reason"),
            "created_at": entry.created_at,
            "locked_at": entry.locked_at,
            "released_at": entry.released_at,
            "expires_at": entry.expires_at,
            "auto_reinvest_pct": entry.metadata.get("auto_reinvest_pct"),
            "reinvest_status": entry.metadata.get("reinvest_status"),
            "reinvest_stake_id": entry.metadata.get("reinvest_stake_id"),
            "reinvest_amount": entry.metadata.get("reinvest_amount"),
            # #3085: set when an expired escrow refunded although a result was
            # delivered and the buyer never attested — the never-attest
            # unpaid-work shape, flagged for operator review.
            "unpaid_work_review": entry.metadata.get("unpaid_work_review"),
            "result_delivered_at": entry.metadata.get("result_delivered_at"),
            # Verified attestation (sweep/admin paths only) vs the buyer's
            # unverified task_attest message claim — kept distinct so a
            # forged message can never masquerade as proof (#3085 review).
            "attestation_job_tx_hash": entry.metadata.get("attestation_job_tx_hash"),
            "attestation_claimed_job_tx_hash": entry.metadata.get("attestation_claimed_job_tx_hash"),
        },
        "timestamp": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# #2955/#3389: party-scoped task payload/result proxies
#
# The hub daemon can serve the bytes over the authenticated control plane
# when the direct swarm leg is broken. The served ref must be tied to the
# escrow: payload refs come from the buyer-signed sealed ESCROW_LOCK payload,
# result refs from a provider-signed completion. Streaming is async so a slow
# CID cannot occupy Starlette's threadpool for minutes.
# ---------------------------------------------------------------------------

_PAYLOAD_CID_RE = re.compile(r"[A-Za-z0-9]{1,256}")
_PAYLOAD_PROXY_MAX_ENV = "AGENT_TASK_PAYLOAD_PROXY_MAX_BYTES"
_PAYLOAD_PROXY_PER_PRINCIPAL_ENV = "AGENT_TASK_PAYLOAD_PROXY_PER_PRINCIPAL"
_PAYLOAD_PROXY_DEFAULT_MAX = 512 * 1024 * 1024  # matches the miner-side ffmpeg-sized cap (#801)
_PAYLOAD_PROXY_DEFAULT_PER_PRINCIPAL = 2
_PAYLOAD_PROXY_CONNECT_TIMEOUT = 5.0
_PAYLOAD_PROXY_READ_TIMEOUT = 10.0
_PAYLOAD_PROXY_STAT_TIMEOUT = 5.0


def _island_ipfs_api() -> str:
    return os.environ.get("ISLAND_IPFS_API", "http://127.0.0.1:5002")


def _payload_proxy_max_bytes() -> int:
    try:
        return max(1, int(os.environ.get(_PAYLOAD_PROXY_MAX_ENV, _PAYLOAD_PROXY_DEFAULT_MAX)))
    except ValueError:
        return _PAYLOAD_PROXY_DEFAULT_MAX


def _payload_proxy_per_principal() -> int:
    try:
        return max(1, int(os.environ.get(_PAYLOAD_PROXY_PER_PRINCIPAL_ENV, _PAYLOAD_PROXY_DEFAULT_PER_PRINCIPAL)))
    except ValueError:
        return _PAYLOAD_PROXY_DEFAULT_PER_PRINCIPAL


class _KeyedConcurrencyLimiter:
    """Small keyed non-blocking counter set for proxy fan-out control."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._counts: dict[str, int] = {}
        self._guard = asyncio.Lock()

    async def acquire(self, key: str) -> tuple[str, int] | None:
        async with self._guard:
            count = self._counts.get(key, 0)
            if count >= self._limit:
                return None
            self._counts[key] = count + 1
            return key, count

    async def release(self, slot: tuple[str, int]) -> None:
        key, _ = slot
        async with self._guard:
            count = self._counts.get(key, 0)
            if count <= 1:
                self._counts.pop(key, None)
            else:
                self._counts[key] = count - 1


_PROXY_LIMITER = _KeyedConcurrencyLimiter(_payload_proxy_per_principal())
_PROXY_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    413: {"description": "payload is {total} bytes, over the {cap} cap"},
    502: {"description": "island IPFS unreachable or cat failed"},
}


def _proxy_principal_key(principal: AgentPrincipal | None) -> str:
    if principal is None:
        return "anonymous"
    return f"{principal.auth_type}:{principal.agent_id}"


def _payload_proxy_client() -> httpx.AsyncClient:
    timeout = httpx.Timeout(
        _PAYLOAD_PROXY_READ_TIMEOUT,
        connect=_PAYLOAD_PROXY_CONNECT_TIMEOUT,
        write=_PAYLOAD_PROXY_CONNECT_TIMEOUT,
        pool=_PAYLOAD_PROXY_CONNECT_TIMEOUT,
    )
    return httpx.AsyncClient(timeout=timeout)


def _valid_proxy_cid(value: Any) -> str | None:
    if isinstance(value, str) and _PAYLOAD_CID_RE.fullmatch(value):
        return value
    return None


def _tx_info_payload(info: dict[str, Any]) -> dict[str, Any]:
    payload = info.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def _payload_ref_from_lock_info(info: dict[str, Any]) -> str | None:
    return _valid_proxy_cid(_tx_info_payload(info).get("payload_ref"))


def _tx_info_sealed(info: dict[str, Any] | None) -> bool:
    if not isinstance(info, dict):
        return False
    return info.get("status") == "confirmed" and info.get("block_height") is not None and info.get("state") != "pending"


async def _entry_lock_tx_info(entry: Any) -> dict[str, Any] | None:
    tx_hash = getattr(entry, "tx_hash_lock", None)
    client = state.escrow_rpc
    if client is None or not tx_hash:
        return None
    chain_id = getattr(entry, "chain_id", None)
    try:
        probe_async = getattr(client, "transaction_status_async", None)
        if probe_async is not None and inspect.iscoroutinefunction(probe_async):
            info = await probe_async(str(tx_hash), chain_id=chain_id)
        else:
            info = await asyncio.to_thread(client.transaction_status, str(tx_hash), chain_id=chain_id)
    except Exception:  # noqa: BLE001 - probe failure means unproven, never sealed
        logger.debug("proxy lock probe failed for %s", tx_hash, exc_info=True)
        return None
    return info if isinstance(info, dict) else None


async def _require_sealed_lock_info(entry: Any) -> dict[str, Any]:
    if not getattr(entry, "tx_hash_lock", None):
        raise HTTPException(status_code=409, detail="proxy requires an escrow with an on-chain lock")
    info = await _entry_lock_tx_info(entry)
    if not isinstance(info, dict) or not _tx_info_sealed(info):
        raise HTTPException(status_code=409, detail="escrow lock is not sealed on-chain yet")
    return info


async def _ipfs_dag_total_size(client: httpx.AsyncClient, cid: str) -> int | None:
    """Best-effort preflight size via ``dag/stat``; None when unknown."""
    try:
        resp = await client.post(
            f"{_island_ipfs_api()}/api/v0/dag/stat",
            params={"arg": cid},
            timeout=_PAYLOAD_PROXY_STAT_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        total: int | None = None
        for line in resp.text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                size = json.loads(line).get("TotalSize")
                size = int(size) if size is not None else None
            except (ValueError, TypeError, AttributeError):
                continue
            if size is not None:
                total = size if total is None else max(total, size)
        return total
    except httpx.HTTPError as exc:
        logger.debug("payload proxy dag/stat failed for %s: %s", cid, exc)
        return None


async def _open_payload_cat(client: httpx.AsyncClient, payload_ref: str, cap: int) -> httpx.Response:
    """Open the upstream Kubo cat stream, mapping failures to HTTP errors."""
    total = await _ipfs_dag_total_size(client, payload_ref)
    if total is not None and total > cap:
        raise HTTPException(status_code=413, detail=f"payload is {total} bytes, over the {cap} cap")
    try:
        request = client.build_request(
            "POST",
            f"{_island_ipfs_api()}/api/v0/cat",
            params={"arg": payload_ref},
        )
        upstream = await client.send(request, stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"island IPFS unreachable: {e}") from None
    if upstream.status_code == 200:
        return upstream
    try:
        detail_bytes = b""
        async for chunk in upstream.aiter_bytes(256):
            detail_bytes = chunk[:200]
            break
        detail = detail_bytes.decode(errors="replace")
    except httpx.HTTPError:
        detail = f"HTTP {upstream.status_code}"
    await upstream.aclose()
    raise HTTPException(status_code=502, detail=f"island IPFS cat failed: {detail}") from None


async def _stream_capped(
    upstream: httpx.Response,
    cap: int,
    client: httpx.AsyncClient,
    slot: tuple[str, int],
):
    """Yield the upstream body with a running byte count; abort over cap."""
    received = 0
    try:
        async for chunk in upstream.aiter_bytes(1024 * 1024):
            received += len(chunk)
            if received > cap:
                raise ValueError(f"payload exceeds {cap} bytes")
            yield chunk
    finally:
        try:
            await upstream.aclose()
        finally:
            try:
                await client.aclose()
            finally:
                await _PROXY_LIMITER.release(slot)


async def _proxy_streaming_response(cid: str, slot: tuple[str, int]) -> StreamingResponse:
    cap = _payload_proxy_max_bytes()
    client = _payload_proxy_client()
    try:
        upstream = await _open_payload_cat(client, cid, cap)
    except Exception:
        await client.aclose()
        await _PROXY_LIMITER.release(slot)
        raise
    return StreamingResponse(_stream_capped(upstream, cap, client, slot), media_type="application/octet-stream")


async def _acquire_proxy_slot(principal: AgentPrincipal | None) -> tuple[str, int]:
    slot = await _PROXY_LIMITER.acquire(_proxy_principal_key(principal))
    if slot is None:
        raise HTTPException(status_code=429, detail="too many concurrent proxy streams for this principal")
    return slot


@router.get("/tasks/{task_id}/payload", responses=_PROXY_ERROR_RESPONSES)
@rate_limit(rate=60, per=60)
async def get_task_payload(
    request: Request,
    principal: OptionalAgent,
    task_id: str,
) -> StreamingResponse:
    """Stream the payload CID bound into the task's buyer-signed sealed lock."""
    authorize_any_principal(principal, "tasks_payload")
    if not state.payment_escrow:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    # #3387: escrow store reads are blocking I/O — off the event loop.
    entry = await asyncio.to_thread(state.payment_escrow.get_escrow_for_task, task_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Task not found")
    authorize_escrow_party(principal, entry.requester, entry.agent, "tasks_payload")
    lock_info = await _require_sealed_lock_info(entry)
    payload_ref = _payload_ref_from_lock_info(lock_info)
    if payload_ref is None:
        raise HTTPException(status_code=404, detail="No signed payload ref recorded in the sealed lock")
    slot = await _acquire_proxy_slot(principal)
    return await _proxy_streaming_response(payload_ref, slot)


@router.get("/tasks/{task_id}/result", responses=_PROXY_ERROR_RESPONSES)
@rate_limit(rate=60, per=60)
async def get_task_result(
    request: Request,
    principal: OptionalAgent,
    task_id: str,
) -> StreamingResponse:
    """Stream the result CID recorded from a provider-signed completion."""
    authorize_any_principal(principal, "tasks_result")
    if not state.payment_escrow:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = await asyncio.to_thread(state.payment_escrow.get_escrow_for_task, task_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Task not found")
    authorize_escrow_party(principal, entry.requester, entry.agent, "tasks_result")
    result_ref = _valid_proxy_cid(entry.metadata.get("result_ref_signed"))
    if result_ref is None:
        raise HTTPException(status_code=404, detail="No signed result ref recorded for task")
    await _require_sealed_lock_info(entry)
    slot = await _acquire_proxy_slot(principal)
    return await _proxy_streaming_response(result_ref, slot)


_CALLER_SIG_MAX_SKEW_SECONDS = 300


def _result_ref_for_binding(body: dict[str, Any]) -> str | None:
    value = body.get("result_ref")
    return value if isinstance(value, str) and value else None


def _agent_req_timestamp_and_nonce(body: dict[str, Any]) -> tuple[str, str]:
    timestamp = body.get("timestamp")
    nonce = body.get("nonce")
    if not isinstance(timestamp, str) or not timestamp or not isinstance(nonce, str) or not nonce:
        raise HTTPException(status_code=403, detail="agent_signature requires timestamp + nonce")
    try:
        signed_at = datetime.fromisoformat(timestamp)
        if signed_at.tzinfo is None:
            signed_at = signed_at.replace(tzinfo=UTC)
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid timestamp") from None
    if abs((datetime.now(UTC) - signed_at).total_seconds()) > settings.agent_msg_max_skew_seconds:
        raise HTTPException(status_code=403, detail="Stale caller signature")
    return timestamp, nonce


def _agent_req_base_claim(action: str, task_id: str, timestamp: str, nonce: str, body: dict[str, Any]) -> dict[str, Any]:
    claim: dict[str, Any] = {"task_id": task_id, "timestamp": timestamp, "nonce": nonce}
    if action == "complete":
        claim["amount_units"] = body.get("amount_units") or 0
    elif "reason" in body:
        claim["reason"] = body.get("reason")
    return claim


def _agent_req_signature_candidates(base_claim: dict[str, Any], result_ref: str | None) -> list[tuple[dict[str, Any], bool]]:
    candidates: list[tuple[dict[str, Any], bool]] = []
    if result_ref is not None:
        with_ref = dict(base_claim)
        with_ref["result_ref"] = result_ref
        candidates.append((with_ref, True))
    candidates.append((base_claim, False))
    return candidates


async def _verify_agent_req_signature(agent: str, action: str, task_id: str, body: dict[str, Any]) -> bool:
    """Verify the Phase-B3 ``agent_signature`` (``aitbc-agent-req-v1``) form.

    Returns True when a presented ``result_ref`` is covered by the accepted
    signature. Signatures predating #3389 may omit it; they still authenticate
    the completion, but the ref is not durable proxy material.
    """
    from aitbc.crypto.agent_envelope import recover_request_claim_signer
    from aitbc.crypto.signature_recovery import canonical_address

    timestamp, nonce = _agent_req_timestamp_and_nonce(body)
    base_claim = _agent_req_base_claim(action, task_id, timestamp, nonce, body)
    result_ref = _result_ref_for_binding(body) if action == "complete" else None
    result_ref_signed = False
    for claim, covered in _agent_req_signature_candidates(base_claim, result_ref):
        recovered = recover_request_claim_signer(claim, body.get("agent_signature"))
        if recovered is not None and canonical_address(recovered) == canonical_address(agent):
            result_ref_signed = covered
            break
    else:
        raise HTTPException(status_code=403, detail="Caller signature does not match escrow provider")
    if not await get_nonce_store().check_request_nonce(f"escrow:{agent.lower()}", nonce, settings.agent_msg_max_skew_seconds):
        raise HTTPException(status_code=403, detail="nonce_replayed")
    return result_ref_signed


def _legacy_provider_signature_covered(agent: str, action: str, task_id: str, body: dict[str, Any]) -> bool | None:
    """Verify the legacy ``signature`` + ``signed_at`` form; None when absent."""
    from aitbc.crypto.crypto import recover_signer

    signature = body.get("signature")
    signed_at = body.get("signed_at")
    if not (isinstance(signature, str) and signature and signed_at is not None):
        return None
    try:
        signed_at_value = float(signed_at)
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="Invalid signed_at") from None
    # #3391: NaN parses fine and makes the skew NaN — ``nan > skew`` is
    # False, so a non-finite signed_at would never go stale. Only a finite
    # timestamp can prove freshness.
    if not math.isfinite(signed_at_value):
        raise HTTPException(status_code=403, detail="Invalid signed_at")
    skew = abs(datetime.now(UTC).timestamp() - signed_at_value)
    if skew > _CALLER_SIG_MAX_SKEW_SECONDS:
        raise HTTPException(status_code=403, detail="Stale caller signature")
    base_signed: dict[str, Any] = {"action": action, "task_id": task_id, "signed_at": signed_at}
    if action == "complete":
        base_signed["amount_units"] = body.get("amount_units") or 0
    result_ref = _result_ref_for_binding(body) if action == "complete" else None
    candidates: list[tuple[dict[str, Any], bool]] = []
    if result_ref is not None:
        with_ref = dict(base_signed)
        with_ref["result_ref"] = result_ref
        candidates.append((with_ref, True))
    candidates.append((base_signed, False))
    for signed, covered in candidates:
        recovered = recover_signer(signed, signature)
        if recovered and recovered.lower() == agent.lower():
            return covered
    raise HTTPException(status_code=403, detail="Caller signature does not match escrow provider")


async def _require_provider_signature(entry: Any, action: str, task_id: str, body: dict[str, Any]) -> bool:
    """Require the caller to prove control of the escrow's provider wallet.

    Returns True when the accepted proof also covers a presented
    ``result_ref``. Legacy callers that sign the pre-#3389 shape remain
    accepted, but their unsigned ref is ignored for the proxy.

    #3391: a body carrying ``agent_signature`` commits to the req-v1 form —
    it is verified FIRST so its nonce is always consumed. Checking the
    nonce-less legacy form first let a dual-signed body replay forever:
    every retry took the legacy path and the req-v1 nonce was never spent.
    A presented-but-invalid req-v1 signature gets no legacy fallback.
    """
    agent = (entry.agent or "").strip()
    if not agent:
        if getattr(entry, "tx_hash_lock", None) or getattr(entry, "contract_id", None):
            raise HTTPException(
                status_code=403,
                detail="Chain-locked escrow requires a provider signature even with an empty agent field",
            )
        return False
    if body.get("agent_signature"):
        return await _verify_agent_req_signature(agent, action, task_id, body)
    legacy_covered = _legacy_provider_signature_covered(agent, action, task_id, body)
    if legacy_covered is not None:
        return legacy_covered
    raise HTTPException(
        status_code=403,
        detail="Provider signature required (signature + signed_at, or agent_signature + timestamp + nonce)",
    )


def _record_reinvest_outcome(escrow_mgr: Any, entry: Any, submitter: Any) -> None:
    """Copy the chain's reinvest result onto the escrow entry, then persist it.

    The chain reports what it staked in the release response, which the
    submitter keeps on ``last_response``. Writing it to ``entry.metadata`` is
    what lets the escrow/task views show the outcome after the fact -- the
    entry is the durable record the status endpoints read.
    """
    if submitter is None:
        return
    last = submitter.last_response
    reinvest_stake_id = last.get("reinvest_stake_id")
    reinvest_amount = last.get("reinvest_amount")
    if not (reinvest_stake_id or reinvest_amount):
        return
    if reinvest_stake_id:
        entry.metadata["reinvest_stake_id"] = str(reinvest_stake_id)
    if reinvest_amount:
        entry.metadata["reinvest_amount"] = str(reinvest_amount)
    entry.metadata["reinvest_status"] = "staked" if reinvest_stake_id else "scheduled"
    escrow_mgr.persist_entry(entry)


_JOB_TX_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")


async def _require_attestation_postdates_lock(entry: Any, attestation_info: dict[str, Any]) -> None:
    """#3382: the attestation must seal AFTER this escrow instance's lock.

    A record sealed at or before the lock belongs to a previous escrow
    under the same task_id and cannot prove work this lock funded. An
    unorderable position on either side is unknown — refused, never
    waved through.
    """
    from ..services.attestation import chain_position

    client = state.escrow_rpc
    if client is None:
        raise HTTPException(status_code=503, detail="Cannot verify buyer attestation: escrow RPC unavailable")
    lock_info = await asyncio.to_thread(client.transaction_status, entry.tx_hash_lock, entry.chain_id)
    lock_pos = chain_position(lock_info)
    att_pos = chain_position(attestation_info)
    if lock_pos is None or att_pos is None or att_pos <= lock_pos:
        raise HTTPException(
            status_code=409,
            detail="Buyer attestation does not postdate this escrow's lock — cannot bind it to this escrow instance",
        )


async def _verify_buyer_attestation(
    entry: Any, task_id: str, job_tx_hash: str | None, amount_units: int | None, body: dict[str, Any]
) -> None:
    """Require ``job_tx_hash`` to resolve to the buyer's sealed attestation (#3080).

    CRIT-1 fix: ``POST /tasks/{id}/complete`` used to release the escrow on
    the provider's signature alone — the party being paid signed off its own
    payment. The chain's ``job_tx_hash`` mechanism (the same proof the
    coordinator-api rail uses, ``escrow_routes_helpers._verify_job_tx_proof``)
    binds the release to a buyer-signed ``software_job`` record. This check
    runs coordinator-side *before* the release submit so the failure is a
    clean 4xx instead of a chain-side rejection — and it enforces two
    bindings the chain route does not:

    * the record's ``actual_cost`` caps the billed amount (HIGH-2
      overbilling: the provider may not bill above what the buyer attested);
    * a ``result_hash`` the caller asserts must equal the attested one, so
      the release is bound to the result the buyer signed for.

    Bookkeeping-only escrows (no ``tx_hash_lock``) carry no funds and return
    immediately — they keep the provider-signature contract.

    Raises HTTPException; returns None on success.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    from ..services.attestation import (
        attested_cost_units,
        attested_result_matches,
        attestation_payload,
        attestation_record_matches,
        attestation_sealed,
    )

    if not entry.tx_hash_lock:
        return
    if job_tx_hash is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "Buyer attestation required: complete an on-chain escrow with "
                "job_tx_hash — the hash of the buyer-signed software_job "
                "completion record for this task"
            ),
        )
    if state.escrow_rpc is None:
        # On-chain funds but no chain client — cannot verify the attestation.
        raise HTTPException(status_code=503, detail="Cannot verify buyer attestation: escrow RPC unavailable")
    info = await asyncio.to_thread(state.escrow_rpc.transaction_status, job_tx_hash, entry.chain_id)
    if info is None:
        raise HTTPException(status_code=503, detail="Buyer attestation could not be verified right now; retry")
    if not attestation_sealed(info):
        raise HTTPException(
            status_code=409,
            detail="Buyer attestation transaction is not sealed on-chain yet; retry",
        )
    await _require_attestation_postdates_lock(entry, info)
    payload = attestation_payload(info)
    buyer = canonical_address(entry.requester or "")
    provider = canonical_address(entry.agent or "")
    if not attestation_record_matches(info, payload, task_id, buyer, provider):
        raise HTTPException(
            status_code=409,
            detail="job_tx_hash is not a sealed buyer-signed software_job completion bound to this escrow",
        )
    # HIGH-2: the buyer-attested cost is the billing ceiling. A record
    # without a parseable actual_cost cannot bind an amount — refuse rather
    # than release unbounded.
    attested_units = attested_cost_units(payload)
    if attested_units is None:
        raise HTTPException(
            status_code=409,
            detail="Buyer attestation carries no usable actual_cost — cannot bind a billed amount",
        )
    billed_units = amount_units if amount_units is not None else entry.amount
    if billed_units > attested_units:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Billed amount {billed_units} units exceeds the buyer-attested cost "
                f"{attested_units} units — the release is capped at the attested actual_cost"
            ),
        )
    # Result binding: when the caller asserts the result hash it completed
    # against, it must be the hash the buyer attested.
    if not attested_result_matches(payload, body.get("result_hash")):
        raise HTTPException(
            status_code=409,
            detail="result_hash does not match the buyer-attested result hash",
        )


async def _parse_complete_body(request: Request, entry: Any) -> tuple[int | None, dict[str, Any], str | None]:
    """Parse the optional JSON body of a ``complete`` call.

    Returns ``(amount_units, body, job_tx_hash)``: ``body`` is the decoded
    dict (``{}`` when the body is empty or not a JSON object) for the
    signature checks, ``amount_units`` the validated partial-billing amount
    or ``None``, and ``job_tx_hash`` the buyer's attestation transaction
    hash or ``None``.
    """
    amount_units: int | None = None
    job_tx_hash: str | None = None
    body: dict[str, Any] = {}
    raw_body = await request.body()
    if raw_body:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            body = parsed
            if body.get("amount_units") is not None:
                amount_units = int(body["amount_units"])
                if amount_units <= 0 or amount_units > entry.amount:
                    raise ValueError(f"amount_units must be in (0, {entry.amount}]")
            raw_job_tx = body.get("job_tx_hash")
            if raw_job_tx is not None:
                if not isinstance(raw_job_tx, str) or not _JOB_TX_HASH_RE.fullmatch(raw_job_tx):
                    raise ValueError("job_tx_hash must be a 0x-prefixed 32-byte hex hash")
                job_tx_hash = raw_job_tx
    return amount_units, body, job_tx_hash


def _release_submitter(entry: Any, task_id: str, job_tx_hash: str | None, amount_units: int | None) -> Any:
    """On-chain release submitter for ``entry``; None for bookkeeping-only escrows.

    P2.4/GAP-43: a submission may have asked for a share of the release to be
    auto-staked for the provider; the chain derives the stake address from the
    escrow contract, so forwarding the percentage is all this side has to do.
    The float() conversion lives here so a corrupt stored percentage surfaces
    as ValueError inside the caller's try — a 409, not an unhandled 500 (#3399).
    """
    if not (state.escrow_rpc and entry.tx_hash_lock):
        return None
    from ..services.chain_escrow import make_release_submitter

    auto_reinvest_pct = entry.metadata.get("auto_reinvest_pct")
    return make_release_submitter(
        state.escrow_rpc,
        task_id,
        job_tx_hash=job_tx_hash,
        amount_units=amount_units,
        auto_reinvest_pct=float(auto_reinvest_pct) if auto_reinvest_pct is not None else None,
        entry=entry,
    )


@router.post("/tasks/{task_id}/complete")
@rate_limit(rate=50, per=60)
async def complete_task(request: Request, task_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Mark a task as complete — releases escrow payment to agent (v0.6.5).

    Optional JSON body ``{"amount_units": int, "job_tx_hash": "0x…",
    "result_hash": "…"}`` bills a partial amount of the locked escrow (the
    unbilled remainder is refunded to the buyer on-chain) and carries the
    buyer's attestation. Requires a signature from the escrow's provider
    wallet (``entry.agent``) over ``{"action","task_id","signed_at",
    "amount_units"}`` — only the party that will be paid may release the
    escrow. The Phase-B3 ``agent_signature`` (req-v1) form over
    ``{"task_id","amount_units","timestamp","nonce"}`` is accepted
    equivalently — see ``_require_provider_signature``.

    #3080 (CRIT-1): a provider signature alone let the payee release its own
    escrow with no work check — lock→immediately-release was a theft
    primitive. An escrow with an on-chain lock (``tx_hash_lock``) now also
    requires ``job_tx_hash``: the hash of the buyer-signed ``software_job``
    completion record the chain verifies at release
    (``_verify_job_tx_proof``). ``_verify_buyer_attestation`` checks the same
    binding coordinator-side and additionally caps the billed amount at the
    buyer-attested ``actual_cost`` (HIGH-2 overbilling) and, when the caller
    asserts ``result_hash``, binds the release to the attested result. The
    provider signature still proves *who* is paid; the attestation proves
    the *buyer approved the result and the price*.

    #1749: tasks without a payment escrow settle the load-balancer assignment
    directly (agent-scope auth); escrow-backed completions also mark the
    assignment complete so ``pending_tasks`` is released.
    """
    escrow_mgr = state.payment_escrow
    # #3387: escrow store reads are blocking I/O — off the event loop.
    entry = await asyncio.to_thread(escrow_mgr.get_escrow_for_task, task_id) if escrow_mgr else None
    if entry is None:
        if _settle_unpaid_task(task_id, principal, "task_complete", success=True):
            return {
                "status": "success",
                "message": f"Task {task_id} completed",
                "task_id": task_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        if escrow_mgr is None:
            raise HTTPException(status_code=503, detail="Payment escrow not available")
        raise HTTPException(status_code=404, detail="No escrow found for task")
    # A non-None entry can only come from a non-None manager.
    if escrow_mgr is None:  # pragma: no cover - unreachable, narrows for mypy
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    try:
        amount_units, body, job_tx_hash = await _parse_complete_body(request, entry)
    except (TypeError, ValueError) as e:
        # TypeError: amount_units was a JSON object/array — int() rejects it;
        # without this it escaped as an unhandled 500.
        raise HTTPException(status_code=400, detail=f"Invalid complete body: {e}") from None
    result_ref_signed = await _require_provider_signature(entry, "complete", task_id, body)
    # #3080 (CRIT-1): an on-chain lock means real buyer funds — release now
    # requires the buyer's sealed attestation, verified before any settlement
    # state is touched. Bookkeeping-only escrows (no tx_hash_lock) carry no
    # funds and keep the provider-signature contract.
    await _verify_buyer_attestation(entry, task_id, job_tx_hash, amount_units, body)
    # #2967/#3389: the completing provider may report the result CID it
    # pinned on its own daemon. Only a ref covered by the provider signature
    # is durable proxy material; legacy signatures that omit it still complete
    # but leave the proxy without a servable ref. #3391: the ref is written
    # only AFTER the release commits — persisting it before the state check
    # let a replayed signed body rewrite the result CID on a row whose
    # settle then failed.
    result_ref = body.get("result_ref")
    record_result_ref = result_ref_signed and isinstance(result_ref, str) and _PAYLOAD_CID_RE.fullmatch(result_ref) is not None
    try:
        # On-chain release only when the lock actually settled on-chain;
        # bookkeeping-only escrows stay off-chain.
        submitter = _release_submitter(entry, task_id, job_tx_hash, amount_units)
        # #1750: the release submitter is synchronous httpx — off the loop.
        entry = await asyncio.to_thread(escrow_mgr.release, entry.escrow_id, submitter=submitter)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception:
        logger.exception("On-chain escrow release failed for task %s", task_id)
        raise HTTPException(
            status_code=502,
            detail="On-chain escrow release failed; the payment was not released",
        ) from None
    # Post-release bookkeeping — the release already committed; a failure
    # here must not answer 502 'not released' for a paid escrow (#3399).
    try:
        # The chain reports the reinvestment it performed; record it on the
        # entry so the escrow/task views can show it after the fact.
        await asyncio.to_thread(_record_reinvest_outcome, escrow_mgr, entry, submitter)
        if record_result_ref:
            entry.metadata["result_ref_signed"] = result_ref
            await asyncio.to_thread(escrow_mgr.persist_entry, entry)
        # #1749: release the load-balancer assignment's pending_tasks slot.
        _settle_load_balancer_assignment(task_id, success=True)
    except Exception:  # noqa: BLE001 - bookkeeping is best-effort post-release
        logger.exception("Post-release bookkeeping failed for task %s (release committed)", task_id)
    return {
        "status": "success",
        "message": f"Task {task_id} completed, payment released",
        "task_id": task_id,
        "escrow_id": entry.escrow_id,
        "tx_hash_release": entry.tx_hash_release,
        "released_at": datetime.now(UTC).isoformat(),
        "reinvest_status": entry.metadata.get("reinvest_status"),
        "reinvest_stake_id": entry.metadata.get("reinvest_stake_id"),
        "reinvest_amount": entry.metadata.get("reinvest_amount"),
    }


async def _refund_task_escrow(escrow_mgr: Any, entry: Any, task_id: str) -> None:
    """Refund ``entry``'s escrow on-chain, off the event loop (#1750)."""
    submitter = None
    if state.escrow_rpc and entry.tx_hash_lock:
        from ..services.chain_escrow import make_refund_submitter

        submitter = make_refund_submitter(state.escrow_rpc, task_id, reason="task_failed", entry=entry)
    await asyncio.to_thread(escrow_mgr.refund, entry.escrow_id, submitter=submitter)


@router.post("/tasks/{task_id}/fail")
@rate_limit(rate=50, per=60)
async def fail_task(request: Request, task_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Mark a task as failed — refunds escrow payment to requester (v0.6.5).

    Requires a signature from the escrow's provider wallet over
    ``{"action","task_id","signed_at"}`` — the provider reports its own
    failure; the Phase-B3 ``agent_signature`` (req-v1) form over
    ``{"task_id","reason","timestamp","nonce"}`` is accepted equivalently.
    Buyer-side refunds happen via the escrow timeout sweeper, not
    this endpoint.

    #1749: tasks without a payment escrow settle the load-balancer assignment
    directly (agent-scope auth); escrow-backed failures also fail the
    assignment so ``pending_tasks`` is released.
    """
    escrow_mgr = state.payment_escrow
    entry = await asyncio.to_thread(escrow_mgr.get_escrow_for_task, task_id) if escrow_mgr else None
    if entry is None:
        if _settle_unpaid_task(task_id, principal, "task_fail", success=False):
            return {
                "status": "success",
                "message": f"Task {task_id} failed",
                "task_id": task_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        if escrow_mgr is None:
            raise HTTPException(status_code=503, detail="Payment escrow not available")
        raise HTTPException(status_code=404, detail="No escrow found for task")
    if escrow_mgr is None:  # pragma: no cover - unreachable, narrows for mypy
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    body: dict[str, Any] = {}
    raw_body = await request.body()
    if raw_body:
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                body = parsed
        except ValueError:
            body = {}
    await _require_provider_signature(entry, "fail", task_id, body)
    try:
        await _refund_task_escrow(escrow_mgr, entry, task_id)
        # #1749: release the load-balancer assignment's pending_tasks slot.
        _settle_load_balancer_assignment(task_id, success=False, error_message="reported_failed")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception:
        logger.exception("On-chain escrow refund failed for task %s", task_id)
        raise HTTPException(
            status_code=502,
            detail="On-chain escrow refund failed; the payment was not refunded",
        ) from None
    return {
        "status": "success",
        "message": f"Task {task_id} failed, payment refunded",
        "task_id": task_id,
        "escrow_id": entry.escrow_id,
        "tx_hash_refund": entry.tx_hash_refund,
        "refunded_at": datetime.now(UTC).isoformat(),
    }


@router.get("/tasks/{task_id}/escrow")
@rate_limit(rate=200, per=60)
def get_task_escrow(
    request: Request,
    principal: OptionalAgent,
    task_id: str,
) -> dict[str, Any]:
    """Get the payment escrow for a task (v0.25)."""
    authorize_any_principal(principal, "tasks_task_escrow")
    if not state.payment_escrow:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = state.payment_escrow.get_escrow_for_task(task_id)
    if not entry:
        raise HTTPException(status_code=404, detail="No escrow found for task")
    authorize_escrow_party(principal, entry.requester, entry.agent, "tasks_task_escrow")
    _reconcile_entry_lock(entry)
    _reconcile_entry_settlement(entry)
    return {
        "status": "success",
        "escrow": {
            "escrow_id": entry.escrow_id,
            "task_id": entry.task_id,
            "chain_id": entry.chain_id,
            "requester": entry.requester,
            "agent": entry.agent,
            "amount": entry.amount,
            "fee": entry.fee,
            "escrow_status": entry.status.value,
            "tx_hash_lock": entry.tx_hash_lock,
            "tx_hash_release": entry.tx_hash_release,
            "tx_hash_refund": entry.tx_hash_refund,
            "lock_sealed": _entry_lock_sealed(entry),
            "lock_rejected_reason": entry.metadata.get("lock_rejected_reason"),
            "release_rejected_reason": entry.metadata.get("release_rejected_reason"),
            "refund_rejected_reason": entry.metadata.get("refund_rejected_reason"),
            "contract_id": entry.contract_id or entry.metadata.get("contract_id"),
            "created_at": entry.created_at,
            "locked_at": entry.locked_at,
            "released_at": entry.released_at,
            "expires_at": entry.expires_at,
            "auto_reinvest_pct": entry.metadata.get("auto_reinvest_pct"),
            "reinvest_status": entry.metadata.get("reinvest_status"),
            "reinvest_stake_id": entry.metadata.get("reinvest_stake_id"),
            "reinvest_amount": entry.metadata.get("reinvest_amount"),
            "unpaid_work_review": entry.metadata.get("unpaid_work_review"),
            "result_delivered_at": entry.metadata.get("result_delivered_at"),
            "attestation_job_tx_hash": entry.metadata.get("attestation_job_tx_hash"),
            "attestation_claimed_job_tx_hash": entry.metadata.get("attestation_claimed_job_tx_hash"),
        },
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get("/tasks/escrow-config")
@rate_limit(rate=200, per=60)
def get_escrow_config(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Escrow settlement parameters for buyers (v0.25).

    Returns the node wallet the coordinator settles escrows through, so a
    remote buyer can sign its ESCROW_LOCK to the right custodian without
    knowing the hub's local RPC topology. The address is public on-chain.
    """
    authorize_any_principal(principal, "tasks_escrow_config")
    if not state.escrow_rpc:
        raise HTTPException(status_code=503, detail="On-chain escrow not configured")
    wallet = state.escrow_rpc.node_wallet()
    if not wallet:
        raise HTTPException(status_code=502, detail="Could not read settlement wallet from blockchain RPC")
    return {
        "status": "success",
        "settlement_wallet": wallet,
        "chain_id": settings.default_chain_id,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.post("/tasks/escrow/expire-stale")
@rate_limit(rate=10, per=60)
async def expire_stale_escrows(request: Request, principal: OptionalAgent) -> dict[str, Any]:
    """Expire and refund all stale escrows that have passed their timeout (v0.6.5).

    Phase C admin/operator-only: ``enforce``/``advisory`` → 401 without a
    principal; ``enforce`` → 403 for a non-admin one while ``advisory`` logs
    ``scope_mismatch`` and allows; ``disabled`` is a no-op.
    """
    authorize_admin_scope(principal, "escrow_expire_stale")
    if not state.payment_escrow:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    # #3385: run the SAME sequence as the background sweep — reject
    # reconcile, #3085 attestation release pass, expire with
    # skip_task_ids = attested | probe_failed, then the unpaid-work flag.
    # A bare expire_stale here refunded escrows whose buyer already
    # attested delivered work and never set unpaid_work_review. The pass
    # does synchronous httpx, so it runs off the event loop (#1750) and
    # the balancer settles land back on the loop (#3477), exactly like
    # sweep_stale_escrows.
    from ..lifespan import _escrow_sweep_pass

    expired, released_task_ids = await asyncio.to_thread(_escrow_sweep_pass, state.payment_escrow)
    # #1749/#3477: expired escrows mean the task never completed — fail the
    # load-balancer assignment through the pending guard so a late report
    # cannot double-count. Attestation releases settle success the same
    # way the background sweep does.
    for task_id in released_task_ids:
        _settle_load_balancer_assignment(task_id, success=True)
    for entry in expired:
        _settle_load_balancer_assignment(entry.task_id, success=False, error_message="escrow_expired")
    return {
        "status": "success",
        "expired_count": len(expired),
        "escrow_ids": [e.escrow_id for e in expired],
        "released_count": len(released_task_ids),
        "released_task_ids": list(released_task_ids),
        "timestamp": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# #3085: operator settlement override
#
# Post-#3080 an on-chain escrow releases only on the buyer's sealed
# attestation — which is correct for the automated paths, but leaves the
# never-attest case (delivered work, buyer walks away) with no terminal
# provider remedy: the timeout sweep refunds the buyer by design. These
# admin endpoints are the deliberate operator review path: an operator who
# has reviewed the evidence (delivered result_ref, task transcript, buyer
# conduct) can release the escrow anyway — optionally still binding a
# job_tx_hash through the same verification /complete uses — or refund it
# early. ``reason`` is mandatory and stamped on the entry for audit; no
# penalty mechanism is invented here.
# ---------------------------------------------------------------------------


class EscrowAdminSettleRequest(BaseModel):
    """Body for the operator escrow settle endpoints (#3085)."""

    reason: str = Field(..., min_length=1, max_length=500, description="Operator justification, stamped on the escrow row")
    job_tx_hash: str | None = Field(
        default=None, description="Optional buyer attestation hash — verified exactly like /complete when supplied"
    )
    amount_units: int | None = Field(
        default=None, description="Optional partial bill in compute-units (release only; capped at the lock)"
    )


def _admin_settle_entry(escrow_id: str) -> Any:
    """Resolve a LOCKED escrow entry for an operator settle call."""
    if state.payment_escrow is None:
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = state.payment_escrow.get_escrow(escrow_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Escrow not found")
    if entry.status != EscrowStatus.LOCKED:
        raise HTTPException(status_code=409, detail=f"Escrow is not locked (status={entry.status.value})")
    return entry


def _validate_admin_settle_body(body: EscrowAdminSettleRequest, entry: Any) -> str | None:
    """Validate the optional attestation/amount fields; returns job_tx_hash."""
    job_tx_hash = body.job_tx_hash
    if job_tx_hash is not None:
        if not isinstance(job_tx_hash, str) or not _JOB_TX_HASH_RE.fullmatch(job_tx_hash):
            raise HTTPException(status_code=400, detail="job_tx_hash must be a 0x-prefixed 32-byte hex hash")
    if body.amount_units is not None:
        if body.amount_units <= 0 or body.amount_units > entry.amount:
            raise HTTPException(status_code=400, detail=f"amount_units must be in (0, {entry.amount}]")
    return job_tx_hash


@router.post("/tasks/escrow/{escrow_id}/release")
@rate_limit(rate=10, per=60)
async def admin_release_escrow(
    request: Request, escrow_id: str, body: EscrowAdminSettleRequest, principal: OptionalAgent
) -> dict[str, Any]:
    """Operator release of a LOCKED task escrow (#3085).

    Phase C admin/operator-only. When ``job_tx_hash`` is supplied the buyer
    attestation is verified exactly like ``/complete`` (sealed, bound to this
    escrow, cost-capped); omitting it is the deliberate override for cases
    like never-attested delivered work — ``reason`` is required and recorded.
    """
    authorize_admin_scope(principal, "escrow_admin_release")
    escrow_mgr = state.payment_escrow
    if escrow_mgr is None:  # pragma: no cover - _admin_settle_entry raises first
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = await asyncio.to_thread(_admin_settle_entry, escrow_id)
    job_tx_hash = _validate_admin_settle_body(body, entry)
    if job_tx_hash is not None:
        await _verify_buyer_attestation(entry, entry.task_id, job_tx_hash, body.amount_units, {})
    try:
        submitter = _release_submitter(entry, entry.task_id, job_tx_hash, body.amount_units)
        # #1750: the release submitter is synchronous httpx — off the loop.
        entry = await asyncio.to_thread(escrow_mgr.release, entry.escrow_id, submitter=submitter)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception:
        logger.exception("Operator escrow release failed for %s", escrow_id)
        raise HTTPException(status_code=502, detail="On-chain escrow release failed; the payment was not released") from None
    # Post-release bookkeeping — the payment already landed on-chain; a
    # failure here must not report the release as failed (#3399).
    try:
        await asyncio.to_thread(_record_reinvest_outcome, escrow_mgr, entry, submitter)
        entry.metadata["operator_release_reason"] = body.reason
        entry.metadata["operator_release_at"] = time.time()
        if job_tx_hash:
            entry.metadata["attestation_job_tx_hash"] = job_tx_hash
        await asyncio.to_thread(escrow_mgr.persist_entry, entry)
        _settle_load_balancer_assignment(entry.task_id, success=True)
    except Exception:  # noqa: BLE001 - bookkeeping is best-effort post-release
        logger.exception("Post-release bookkeeping failed for escrow %s (release committed)", escrow_id)
    logger.warning(
        "Operator released escrow %s (task %s) without provider /complete: %s",
        escrow_id,
        entry.task_id,
        body.reason,
    )
    return {
        "status": "success",
        "message": f"Escrow {escrow_id} released by operator",
        "escrow_id": entry.escrow_id,
        "task_id": entry.task_id,
        "tx_hash_release": entry.tx_hash_release,
        "released_at": datetime.now(UTC).isoformat(),
    }


@router.post("/tasks/escrow/{escrow_id}/refund")
@rate_limit(rate=10, per=60)
async def admin_refund_escrow(
    request: Request, escrow_id: str, body: EscrowAdminSettleRequest, principal: OptionalAgent
) -> dict[str, Any]:
    """Operator refund of a LOCKED task escrow (#3085).

    Phase C admin/operator-only — the deliberate early refund for cases the
    timeout sweep would only reach at expiry (e.g. abandoned work with no
    attestation and no delivery evidence). ``reason`` is required and
    recorded; ``job_tx_hash``/``amount_units`` are accepted for shape
    compatibility but ignored — a refund never bills.
    """
    authorize_admin_scope(principal, "escrow_admin_refund")
    escrow_mgr = state.payment_escrow
    if escrow_mgr is None:  # pragma: no cover - _admin_settle_entry raises first
        raise HTTPException(status_code=503, detail="Payment escrow not available")
    entry = await asyncio.to_thread(_admin_settle_entry, escrow_id)
    submitter = None
    if state.escrow_rpc and entry.tx_hash_lock:
        from ..services.chain_escrow import make_refund_submitter

        submitter = make_refund_submitter(state.escrow_rpc, entry.task_id, reason="operator_refund", entry=entry)
    try:
        entry = await asyncio.to_thread(escrow_mgr.refund, entry.escrow_id, submitter=submitter)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception:
        logger.exception("Operator escrow refund failed for %s", escrow_id)
        raise HTTPException(status_code=502, detail="On-chain escrow refund failed; the payment was not refunded") from None
    entry.metadata["operator_refund_reason"] = body.reason
    entry.metadata["operator_refund_at"] = time.time()
    await asyncio.to_thread(escrow_mgr.persist_entry, entry)
    _settle_load_balancer_assignment(entry.task_id, success=False, error_message="operator_refund")
    logger.warning(
        "Operator refunded escrow %s (task %s): %s",
        escrow_id,
        entry.task_id,
        body.reason,
    )
    return {
        "status": "success",
        "message": f"Escrow {escrow_id} refunded by operator",
        "escrow_id": entry.escrow_id,
        "task_id": entry.task_id,
        "tx_hash_refund": entry.tx_hash_refund,
        "refunded_at": datetime.now(UTC).isoformat(),
    }
