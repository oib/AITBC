"""Escrow release relay router (ESCROW-RELEASE-1).

``POST /v1/escrow/release`` accepts ``{job_id, amount, job_tx_hash}`` and
forwards the release to the settlement-capable chain RPC's
``/rpc/escrow/{job_id}/release`` from the coordinator's position inside
the nginx allowlist. The chain route itself is unauthenticated — the node
signs the release with its settlement key — so the JWT boundary here, plus
the buyer↔credential binding check against the on-chain escrow row, is the
auth and audit layer for market escrow releases.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlmodel import Session

from aitbc.rate_limiting import rate_limit

from ....auth import AdminOrClientDep
from ....storage import get_session
from ..operations import begin_operation, complete_operation, fail_operation, record_rejection
from ..services.escrow_release_relay import EscrowReleaseRelayService
from ..services.escrow_relay_metrics import (
    RESULT_OK,
    RESULT_REPLAY,
    RESULT_UPSTREAM_5XX,
    classified_escrow_result,
    record_escrow_relay_result,
)

router = APIRouter(tags=["escrow"])


class EscrowReleaseRelayRequest(BaseModel):
    """The relayed release payload — ``job_tx_hash`` is the optional
    proof-of-work reference the chain route accepts."""

    job_id: str = Field(..., min_length=1, max_length=128)
    # Optional: when omitted the relay releases the escrow's full locked
    # amount (director ruling on #469 — ownership+dedup still run first).
    amount: str | int | Decimal | None = Field(default=None)
    job_tx_hash: str | None = Field(default=None, max_length=128)


class EscrowReleaseRelayResponse(BaseModel):
    """The chain's release result (``duplicate`` marks a replayed relay).

    ``inflight``/``settlement_status`` carry the chain's admitted-but-
    unsealed answer (#4491) through verbatim — without them a pending
    leg is indistinguishable from a settled one (#4856).
    """

    success: bool = True
    contract_id: str | None = None
    tx_hash: str | None = None
    duplicate: bool = False
    released_amount: str | None = None
    refunded_amount: str | None = None
    refund_tx_hash: str | None = None
    message: str | None = None
    job_id: str | None = None
    released_at: str | None = None
    inflight: bool | None = None
    settlement_status: str | None = None
    leg_amount: str | None = None
    change_owed_amount: str | None = None
    receipt_claim_tx_hash: str | None = None


def _client_rate_key(request: Request) -> str:
    """Rate-limit per client credential, not per source IP."""
    return request.headers.get("authorization") or "unknown"


@router.post(
    "/escrow/release",
    response_model=EscrowReleaseRelayResponse,
    summary="Relay an escrow release to the settlement node",
)
@rate_limit(rate=30, per=60, key_func=_client_rate_key)
async def relay_escrow_release(
    relay_data: EscrowReleaseRelayRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    request: Request,
) -> Any:
    """Relay an escrow release to the chain RPC.

    Auth: the on-chain escrow's ``buyer`` must equal the wallet bound to
    the JWT subject (admin may release any buyer's escrow — the chain
    still owns settlement validation). For non-admin callers a provided
    amount must equal the escrow's full locked amount — partial releases
    are admin-only (#1912). Replays of the same
    job — a stored relay row or an already-released escrow — return the
    stored ``tx_hash`` without a second chain call.
    """
    client_id = user["sub"]
    is_admin = user.get("role") == "admin"
    body = relay_data.model_dump(mode="python")

    key, attempt, early = await begin_operation(
        request,
        "escrow_release_relay",
        {"client_id": client_id, "body": body},
    )
    if early is not None:
        record_escrow_relay_result("release", RESULT_REPLAY)
        return early

    service = EscrowReleaseRelayService(session)
    try:
        result = await service.release(client_id, is_admin, body)
        await complete_operation(
            key,
            attempt,
            EscrowReleaseRelayResponse.model_validate(result).model_dump(mode="json"),
            response_status=200,
        )
        record_escrow_relay_result("release", RESULT_REPLAY if result.get("duplicate") else RESULT_OK)
        return result
    except HTTPException as e:
        record_escrow_relay_result("release", classified_escrow_result(e, e.status_code))
        await record_rejection(key, attempt, e.status_code, {"detail": e.detail})
        raise
    except Exception as e:
        record_escrow_relay_result("release", RESULT_UPSTREAM_5XX)
        await fail_operation(key, attempt, type(e).__name__)
        raise
