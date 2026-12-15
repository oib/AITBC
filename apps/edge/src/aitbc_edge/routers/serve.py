"""Edge serve operations router for Edge API Service"""

from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from aitbc.auth import AuthDep
from aitbc.crypto.signature_recovery import canonical_address
from pydantic import BaseModel
from sqlalchemy.exc import DataError

from ..config import settings
from ..services.serve_service import EscrowAlreadyUsedError, ServeService, UnknownGpuError

router = APIRouter()


class SubmitComputeRequest(BaseModel):
    """Request model for submitting compute request"""

    gpu_id: str
    model_name: str
    input_data: dict[str, Any]
    # #3735: priority is a real scheduling input — the worker orders the
    # queue by it, so only the supported levels are accepted.
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    # v0.6.6: optional escrow ID for payment verification
    escrow_id: str | None = None
    # v0.10.1: job_id is the preferred parameter (matches blockchain escrow endpoint).
    # escrow_id is kept for backward compatibility.
    job_id: str | None = None
    # EDGE-PAY-1 (#1668): declared cost ceiling in AIT. When payment
    # verification is on, the locked escrow amount must cover it.
    expected_amount: str | None = None


def get_serve_service() -> ServeService:
    """Dependency injection for serve service"""
    return ServeService()


def _owner_scope(user: dict[str, Any]) -> str | None:
    """Owner filter for serve-object access.

    ``None`` means unrestricted (admin role, matching the #1188 ownership
    model's admin bypass); otherwise the caller's JWT ``sub`` scopes every
    list/read/cancel to requests they submitted (#1205).
    """
    if user.get("role") == "admin":
        return None
    return str(user.get("sub") or "")


def _escrow_amount_ait(escrow: dict[str, Any]) -> Decimal | None:
    """Locked AIT amount from a ``GET /rpc/escrow/{job_id}`` reply.

    The endpoint reports ``amount`` as an AIT decimal string
    (``units_to_ait``); anything unparseable means the amount check cannot
    run, so the caller treats it as "no usable amount".
    """
    raw = escrow.get("amount")
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    # #2779: the value is persisted into Numeric(20,8) — Postgres raises
    # DataError on overflow (>11 integer digits) which escaped the
    # EscrowAlreadyUsedError handler into a blanket 500. Round to the
    # column's scale and treat anything that cannot fit as unusable,
    # same as an unparseable amount.
    try:
        value = value.quantize(Decimal("0.00000001"))
    except InvalidOperation:
        return None
    if value.adjusted() > 11 or value < 0:
        return None
    return value


def _parse_expected_amount(raw: str) -> Decimal | None:
    """Parse the caller-declared cost ceiling; None when malformed."""
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    return value


def _wallet_identity(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return canonical_address(value, strict=True)
    except ValueError:
        return None


# ``GET /rpc/escrow/{job_id}`` answers in two vocabularies depending on
# whether the verifying node holds the escrow DB row: ``status`` carries the
# row's locked/released/refunded marker, while ``state`` carries the
# contract lifecycle (created/funded/job_started/job_completed/disputed/
# resolved/released/refunded/expired — or the row status itself on the
# db-only path). A follower that only reconstructed the contract has no
# row, so ``status`` comes back null and a ``status == "locked"``-only gate
# 402s every paid request forever (#4742 EDGE-SERVE-ESCROW-STATUS-KEY-1).
# The lock-held lifecycle states are the ones where funds are still
# committed: funded through disputed. created has no lock yet; resolved/
# released/refunded/expired are terminal.
_ESCROW_LOCKED_STATES = frozenset({"locked", "funded", "job_started", "job_completed", "disputed"})


def _escrow_is_locked(escrow: dict[str, Any]) -> bool:
    return escrow.get("status") == "locked" or escrow.get("state") in _ESCROW_LOCKED_STATES


async def _verified_compute_escrow(request: SubmitComputeRequest, user: dict[str, Any]) -> tuple[str, Decimal]:
    from aitbc.market import BlockchainRPCClient

    key = request.job_id or request.escrow_id
    if not key:
        raise HTTPException(status_code=402, detail="Payment required: job_id (or escrow_id) is required")
    provider = _wallet_identity(settings.edge_escrow_provider_wallet)
    minimum = settings.edge_min_escrow_ait
    if provider is None or minimum is None:
        raise HTTPException(status_code=503, detail="Edge payment policy is not configured")
    buyer = _wallet_identity(user.get("wallet"))
    if buyer is None:
        raise HTTPException(status_code=403, detail="A wallet-bound access token is required for paid compute")

    rpc_url = f"http://{settings.blockchain_rpc_host}:{settings.blockchain_rpc_port}"
    rpc_client = BlockchainRPCClient(rpc_url=rpc_url, api_key=settings.blockchain_rpc_api_key)
    escrow = await rpc_client.verify_escrow(key)
    if not escrow or not _escrow_is_locked(escrow):
        raise HTTPException(status_code=402, detail="Payment required: escrow not locked")
    if _wallet_identity(escrow.get("buyer")) != buyer or _wallet_identity(escrow.get("provider")) != provider:
        raise HTTPException(status_code=402, detail="Payment required: escrow buyer or provider does not match")
    amount = _escrow_amount_ait(escrow)
    if amount is None or amount < minimum:
        raise HTTPException(status_code=402, detail="Payment required: escrow amount is below the required minimum")
    if request.expected_amount is not None:
        expected = _parse_expected_amount(request.expected_amount)
        if expected is None:
            raise HTTPException(status_code=422, detail="expected_amount must be a non-negative AIT decimal")
        if amount < expected:
            raise HTTPException(status_code=402, detail="Payment required: escrow amount does not cover expected_amount")
    return key, amount


@router.post("/requests")
async def submit_compute_request(
    request: SubmitComputeRequest,
    user: AuthDep,
    svc: Annotated[ServeService, Depends(get_serve_service)],
) -> Any:
    """Submit compute request (v0.6.6: optional payment verification)"""
    # v0.6.6: verify payment before serving (feature-flagged). EDGE-PAY-1
    # (#1668): the verified escrow is no longer discarded — its key and
    # locked amount are bound to the ComputeRequest, single-use enforced by
    # a unique constraint in the service layer.
    escrow_key: str | None = None
    escrow_amount: Decimal | None = None
    if settings.require_payment_verification:
        escrow_key, escrow_amount = await _verified_compute_escrow(request, user)
    try:
        result = await svc.submit_compute_request(
            request.gpu_id,
            request.model_name,
            request.input_data,
            request.priority,
            owner_id=str(user.get("sub") or ""),
            escrow_id=escrow_key,
            escrow_amount=escrow_amount,
        )
    except EscrowAlreadyUsedError:
        raise HTTPException(status_code=409, detail="Escrow already bound to a compute request") from None
    except UnknownGpuError as exc:
        raise HTTPException(status_code=422, detail=f"Unknown gpu_id: {exc}") from None
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=503, detail="GPU inventory is unavailable") from exc
    except DataError:
        # #2779: a value that still cannot fit its column (defensive — the
        # boundary check above should have caught escrow_amount) is a
        # client-data problem, not a 500.
        raise HTTPException(status_code=422, detail="Value out of storable range") from None
    return result


@router.get("/requests")
async def list_compute_requests(
    user: AuthDep,
    svc: Annotated[ServeService, Depends(get_serve_service)],
    gpu_id: str | None = None,
    status: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
) -> dict[str, Any]:
    """List compute requests, optionally filtered — own requests only unless admin."""
    requests = await svc.list_compute_requests(gpu_id, status, owner_id=_owner_scope(user), limit=limit)
    return {"requests": requests, "total": len(requests)}


@router.get("/requests/{request_id}")
async def get_compute_request(request_id: str, user: AuthDep, svc: Annotated[ServeService, Depends(get_serve_service)]) -> Any:
    """Get compute request details — own requests only unless admin."""
    req = await svc.get_compute_request(request_id, owner_id=_owner_scope(user))
    if req is None:
        raise HTTPException(status_code=404, detail=f"Request {request_id} not found")
    return req


@router.post("/requests/{request_id}/cancel")
async def cancel_compute_request(
    request_id: str, user: AuthDep, svc: Annotated[ServeService, Depends(get_serve_service)]
) -> dict[str, str]:
    """Cancel compute request — own requests only unless admin."""
    success = await svc.cancel_compute_request(request_id, owner_id=_owner_scope(user))
    if success:
        return {"message": f"Request {request_id} cancelled"}
    else:
        raise HTTPException(status_code=400, detail=f"Request {request_id} cannot be cancelled")


@router.get("/requests/{request_id}/result")
async def get_compute_result(request_id: str, user: AuthDep, svc: Annotated[ServeService, Depends(get_serve_service)]) -> Any:
    """Get compute result — own requests only unless admin."""
    result = await svc.get_compute_result(request_id, owner_id=_owner_scope(user))
    if result is None:
        raise HTTPException(status_code=404, detail=f"Result for request {request_id} not found")
    return result
