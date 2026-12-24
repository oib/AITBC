"""Grant proposal API endpoints."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel import Session, col, func, select
from starlette.concurrency import run_in_threadpool

from aitbc.rate_limiting import rate_limit

from ....storage.db import get_session
from ..domain.grant import GrantMilestone, GrantProposal
from ..schemas.grant import (
    GrantDisburseRequest,
    GrantMilestoneCreate,
    GrantMilestoneResponse,
    GrantProposalCreate,
    GrantProposalResponse,
    GrantVoteRequest,
)
from ....auth import AdminDep, AuthDep
from ..domain.governance import NO_VOTING_POWER_DETAIL, effective_voting_power
from ..services.governance_service import GovernanceService
from ..services.grant_payout import GrantPayoutAmbiguousSubmit, GrantPayoutError, GrantPayoutService
from ..services.grant_service import GrantService
from ...developer.domain.developer import Developer
from ...infrastructure.domain.user import Wallet

router = APIRouter(prefix="/grants", tags=["grants"])


def get_grant_service(session: Annotated[Session, Depends(get_session)]) -> GrantService:
    """Inject the grant service."""
    return GrantService(session)


def get_grant_payout_service() -> GrantPayoutService:
    """Inject the treasury payout service (#4171)."""
    return GrantPayoutService()


def _grantee_wallet_address(session: Session, grant: GrantProposal) -> str | None:
    """Resolve the payout wallet for a grant's applicant (#4213).

    ``grant.developer_id`` is the applicant's auth subject — either a
    ``developer.id`` (admin-provisioned grants) or a ``users.id`` from
    wallet login, which can never equal the independently generated
    ``developer.id``. For user subjects walk users -> wallets -> developer
    so a real registered grantee resolves instead of 400ing."""
    developer = session.get(Developer, grant.developer_id)
    if developer is not None and developer.wallet_address:
        return developer.wallet_address
    addresses = session.execute(select(Wallet.address).where(col(Wallet.user_id) == grant.developer_id)).scalars().all()
    if not addresses:
        return None
    developer = (
        session.execute(
            select(Developer)
            .where(
                func.lower(col(Developer.wallet_address)).in_([a.lower() for a in addresses]),
                col(Developer.is_active).is_(True),
            )
            .order_by(col(Developer.created_at))
        )
        .scalars()
        .first()
    )
    return developer.wallet_address if developer is not None else None


@router.post("", response_model=GrantProposalResponse, status_code=201)
@rate_limit(rate=20, per=60)
async def create_grant(
    request: Request,
    body: GrantProposalCreate,
    service: Annotated[GrantService, Depends(get_grant_service)],
    user: AuthDep,
) -> GrantProposal:
    """Create a new grant proposal."""
    developer_id = user["sub"]  # the applicant is the caller (#1071)
    try:
        return await run_in_threadpool(
            service.create_grant,
            developer_id=developer_id,
            title=body.title,
            description=body.description,
            requested_amount=body.requested_amount,
            voting_days=body.voting_days,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("", response_model=list[GrantProposalResponse])
@rate_limit(rate=200, per=60)
async def list_grants(
    request: Request,
    service: Annotated[GrantService, Depends(get_grant_service)],
    developer_id: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[GrantProposal]:
    """List grant proposals."""
    try:
        return await run_in_threadpool(
            service.list_grants, developer_id=developer_id, status=status, limit=limit, offset=offset
        )
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/{grant_id}", response_model=GrantProposalResponse)
@rate_limit(rate=200, per=60)
async def get_grant(
    request: Request,
    grant_id: str,
    service: Annotated[GrantService, Depends(get_grant_service)],
) -> GrantProposal:
    """Get a grant proposal by ID."""
    try:
        grant = await run_in_threadpool(service.get_grant, grant_id)
        if not grant:
            raise HTTPException(status_code=404, detail="Grant not found")
        return grant
    except HTTPException:
        raise
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/{grant_id}/milestones", response_model=GrantMilestoneResponse, status_code=201)
@rate_limit(rate=20, per=60)
async def create_milestone(
    request: Request,
    grant_id: str,
    body: GrantMilestoneCreate,
    service: Annotated[GrantService, Depends(get_grant_service)],
    user: AuthDep,
) -> GrantMilestone:
    """Add a milestone to a grant proposal (applicant or admin only — #5058)."""
    try:
        return await run_in_threadpool(
            service.create_milestone,
            grant_id=grant_id,
            title=body.title,
            description=body.description,
            amount=body.amount,
            due_date=body.due_date,
            caller_sub=user["sub"],
            caller_role=user.get("role"),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/{grant_id}/milestones", response_model=list[GrantMilestoneResponse])
@rate_limit(rate=200, per=60)
async def list_milestones(
    request: Request,
    grant_id: str,
    service: Annotated[GrantService, Depends(get_grant_service)],
) -> list[GrantMilestone]:
    """List milestones for a grant proposal."""
    try:
        return await run_in_threadpool(service.get_milestones, grant_id)
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/{grant_id}/milestones/{milestone_id}/approve", response_model=GrantMilestoneResponse)
@rate_limit(rate=20, per=60)
async def approve_milestone(
    request: Request,
    grant_id: str,
    milestone_id: str,
    service: Annotated[GrantService, Depends(get_grant_service)],
    user: AdminDep,
) -> GrantMilestone:
    """Approve a grant milestone for disbursement (#4213).

    Milestones are created PENDING and ``disburse`` requires APPROVED —
    without this admin review step the payout path was unreachable."""
    try:
        return await run_in_threadpool(service.approve_milestone, grant_id, milestone_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/{grant_id}/process", response_model=GrantProposalResponse)
@rate_limit(rate=20, per=60)
async def process_grant(
    request: Request,
    grant_id: str,
    service: Annotated[GrantService, Depends(get_grant_service)],
) -> GrantProposal:
    """Resolve a grant proposal after the voting period ends."""
    try:
        return await run_in_threadpool(service.process_grant, grant_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/{grant_id}/vote", response_model=GrantProposalResponse)
@rate_limit(rate=50, per=60)
async def vote_grant(
    request: Request,
    grant_id: str,
    body: GrantVoteRequest,
    service: Annotated[GrantService, Depends(get_grant_service)],
    session: Annotated[Session, Depends(get_session)],
    user: AuthDep,
) -> GrantProposal:
    """Vote on a grant proposal."""
    # Identity and weight come from the caller and its governance profile —
    # never the body (#1071). A client used to mint 1e9 voting power per call.
    voter_id = user["sub"]
    profile = await run_in_threadpool(GovernanceService(session).get_or_create_profile, voter_id, 0.0)
    voting_power = effective_voting_power(profile)
    # #2356: a zero-power vote used to return 200, record the voter in
    # proposal_metadata (burning their one vote) and add 0.0 to the tally —
    # "success" with no effect. Reject it so the caller stakes/delegates
    # first; --voting-power on the CLI is ignored by design (#1071).
    if voting_power <= 0:
        raise HTTPException(
            status_code=400,
            detail=NO_VOTING_POWER_DETAIL,
        )
    try:
        return await run_in_threadpool(
            service.vote, grant_id=grant_id, vote=body.vote, voting_power=voting_power, voter_id=voter_id
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def _reconcile_ambiguous_payout(
    *,
    payout: GrantPayoutService,
    service: GrantService,
    grant_id: str,
    milestone: GrantMilestone,
    recipient: str,
    payout_meta: dict,
    exc: GrantPayoutAmbiguousSubmit,
) -> str:
    """#4382: resolve a post-send submit failure against chain + mempool.

    Returns the recovered tx hash when a sealed TRANSFER is found; raises
    HTTPException otherwise — the reservation is released only when both
    probes cleanly prove nothing landed, and kept DISBURSING (with a
    ``record_milestone_payout_pending`` note) whenever the outcome cannot
    be proven absent."""
    state, found = await payout.reconcile_ambiguous_submit(
        to_address=recipient,
        amount_ait=milestone.amount,
        milestone_id=milestone.id,
    )
    if state == "sealed":
        logging.getLogger(__name__).warning(
            "Grant payout submit response lost for milestone %s; recovered sealed tx %s", milestone.id, found
        )
        return str(found)
    if state == "pending":
        await run_in_threadpool(
            service.record_milestone_payout_pending,
            milestone.id,
            tx_hash=str(found) if found else "unconfirmed",
            payout=payout_meta,
        )
        raise HTTPException(
            status_code=504,
            detail=(
                f"grant payout submit outcome unknown; a matching transfer is pending in the mempool "
                f"for milestone {milestone.id} — reservation stays DISBURSING, reconcile on-chain before retrying"
            ),
        ) from exc
    if state == "absent":
        # #5215: an immediate absence is not proof. The probes run seconds
        # after the timeout, but the node may still be writing the transfer
        # to its mempool (up to 30s on SQLite) — "not yet visible" is not
        # "never landed". Releasing here is the audit's double payment: the
        # operator disburses again at the next nonce and both transfers end
        # up valid. The reservation stays DISBURSING exactly as in the
        # pending/unreadable shapes; the #5055 sweep — gated by #5203's
        # min-age, far outside the mempool-write window — owns the
        # release-or-complete decision once the transfer has had its time.
        await run_in_threadpool(
            service.record_milestone_payout_pending,
            milestone.id,
            tx_hash="unconfirmed",
            payout=payout_meta,
        )
        raise HTTPException(
            status_code=504,
            detail=(
                f"grant payout submit outcome unresolved for milestone {milestone.id}: no matching transfer "
                "is visible yet, but a post-timeout absence is not proof — the node may still be processing it. "
                "The reservation stays DISBURSING; the reconcile sweep completes or releases it once the "
                "transfer has had time to show up — never disburse manually before then"
            ),
        ) from exc
    # Probe(s) unreadable — cannot prove absence; keep the reservation.
    await run_in_threadpool(
        service.record_milestone_payout_pending,
        milestone.id,
        tx_hash="unconfirmed",
        payout=payout_meta,
    )
    raise HTTPException(
        status_code=503,
        detail=(
            f"grant payout submit outcome unknown and reconcile probes unreadable for milestone "
            f"{milestone.id} — reservation stays DISBURSING, reconcile manually before retrying"
        ),
    ) from exc


@router.post(
    "/{grant_id}/disburse",
    response_model=GrantProposalResponse,
    responses={
        501: {"description": "Grant treasury payout is not configured"},
        502: {"description": "The on-chain payout submit failed"},
        504: {"description": "Payout submitted but not sealed within the wait window"},
    },
)
@rate_limit(rate=20, per=60)
async def disburse_grant(
    request: Request,
    grant_id: str,
    body: GrantDisburseRequest,
    service: Annotated[GrantService, Depends(get_grant_service)],
    payout: Annotated[GrantPayoutService, Depends(get_grant_payout_service)],
    user: AdminDep,
) -> GrantProposal:
    """Disburse funds for a grant milestone via a treasury-signed TRANSFER.

    #4171: the milestone is reserved (APPROVED -> DISBURSING) and the grant
    headroom claimed *before* the chain submit; the milestone only flips
    PAID after the transfer seals. A submitted-but-unsealed transfer keeps
    the DISBURSING reservation with its tx hash in ``evidence.disbursement``
    — reconcile on-chain before any retry."""
    if not body.milestone_id:
        raise HTTPException(
            status_code=400,
            detail="milestone_id is required for on-chain disbursement — grant-level payouts have no reservation row",
        )
    grant = await run_in_threadpool(service.get_grant, grant_id)
    if not grant:
        raise HTTPException(status_code=404, detail="Grant not found")
    recipient = await run_in_threadpool(_grantee_wallet_address, service.session, grant)
    if recipient is None:
        raise HTTPException(status_code=400, detail="Grantee has no registered wallet address")
    if not payout.configured:
        raise HTTPException(
            status_code=501,
            detail="grant treasury payout is not configured (GRANT_TREASURY_ADDRESS/GRANT_TREASURY_PRIVATE_KEY)",
        )
    try:
        grant, milestone = await run_in_threadpool(service.claim_milestone_for_payout, grant_id, body.milestone_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    payout_meta = {
        "treasury": payout.treasury_address,
        "recipient": recipient,
        "amount_ait": str(milestone.amount),
    }
    # #5055: the intent goes durable before the submit — a crash mid-submit
    # used to leave the DISBURSING reservation with empty evidence and nothing
    # to reconcile against.
    await run_in_threadpool(service.record_milestone_payout_attempt, milestone.id, payout=payout_meta)
    try:
        tx_hash = await payout.submit_transfer(
            to_address=recipient,
            amount_ait=milestone.amount,
            grant_id=grant_id,
            milestone_id=milestone.id,
        )
    except GrantPayoutAmbiguousSubmit as exc:
        # #4382: post-send failure — the tx may be pooled. Reconcile against
        # chain + mempool before touching the reservation.
        tx_hash = await _reconcile_ambiguous_payout(
            payout=payout,
            service=service,
            grant_id=grant_id,
            milestone=milestone,
            recipient=recipient,
            payout_meta=payout_meta,
            exc=exc,
        )
    except GrantPayoutError as exc:
        # Definite pre-send failure (bad recipient, nonce unreadable, explicit
        # rejection): no tx can exist — release the reservation.
        await run_in_threadpool(service.release_milestone_payout, grant_id, milestone.id)
        raise HTTPException(status_code=502, detail=f"grant payout submit failed: {exc}") from exc

    if not await payout.wait_for_seal(tx_hash):
        await run_in_threadpool(service.record_milestone_payout_pending, milestone.id, tx_hash=tx_hash, payout=payout_meta)
        raise HTTPException(
            status_code=504,
            detail=(
                f"grant payout {tx_hash} submitted but not sealed within the wait window; "
                "milestone stays DISBURSING — reconcile the tx on-chain before retrying"
            ),
        )

    try:
        return await run_in_threadpool(
            service.complete_milestone_disburse,
            grant_id,
            milestone.id,
            tx_hash=tx_hash,
            payout=payout_meta,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
