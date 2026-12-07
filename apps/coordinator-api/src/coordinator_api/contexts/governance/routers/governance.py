"""
Decentralized Governance API Endpoints
REST API for agent DAO voting, proposals, and governance analytics
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import rate_limit

from ..domain.governance import GovernanceProfile, Proposal, TransparencyReport, Vote, VoteType
from ..domain.slash_appeal import SlashAppeal, SlashAppealStatus
from ....storage import get_session
from ....auth import AdminDep, AuthDep
from ...infrastructure.domain.user import Wallet
from ..services.governance_service import DuplicateVoteError, GovernanceService
from ..services.slash_appeal_review import resolve_slash_appeal

logger = get_logger(__name__)

router = APIRouter(prefix="/governance", tags=["governance"])


class ProfileInitRequest(BaseModel):
    user_id: str
    initial_voting_power: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class DelegationRequest(BaseModel):
    delegatee_id: str


class VotingPowerRequest(BaseModel):
    voting_power: float = Field(ge=0.0, allow_inf_nan=False)


class ProposalCreateRequest(BaseModel):
    title: str
    description: str
    category: str = "general"
    execution_payload: dict[str, Any] = Field(default_factory=dict)
    quorum_required: float = Field(default=1000.0, ge=1.0)
    voting_starts: str | None = None
    voting_ends: str | None = None

    @field_validator("voting_ends")
    @classmethod
    def _bounded_window(cls, v: str | None) -> str | None:
        """#1071: the caller cannot self-assign an already-ended or unbounded window."""
        if v is None:
            return v
        from datetime import UTC, datetime, timedelta

        ends = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if ends.tzinfo is None:
            ends = ends.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        if ends <= now:
            raise ValueError("voting_ends must be in the future")
        if ends > now + timedelta(days=90):
            raise ValueError("voting_ends may not be more than 90 days out")
        return v


class VoteRequest(BaseModel):
    vote_type: VoteType
    reason: str | None = None


class SlashAppealRequest(BaseModel):
    # #2489: bond_id keys the ghost-bond guard — an empty string used to
    # match "any bond" and store an untraceable appeal. Evidence is
    # unbounded caller input on an automated store; cap both axes.
    bond_id: str = Field(min_length=1)
    reason: str = ""
    evidence: list[Annotated[str, StringConstraints(max_length=2048)]] = Field(default_factory=list, max_length=20)
    provider_id: str = ""
    slash_event_id: str = ""


class SlashAppealDecision(BaseModel):
    decision: Literal["accepted", "rejected"]
    notes: str = Field(min_length=1, max_length=500)


@router.post("/profiles", response_model=GovernanceProfile)
@rate_limit(rate=20, per=60)
async def init_governance_profile(
    request: Request, profile_request: ProfileInitRequest, session: Annotated[Session, Depends(get_session)], user: AdminDep
) -> GovernanceProfile:
    """Initialize a governance profile for a user"""
    service = GovernanceService(session)
    try:
        profile = await run_in_threadpool(
            service.get_or_create_profile, profile_request.user_id, profile_request.initial_voting_power
        )
        return profile  # type: ignore[no-any-return]
    except Exception as e:
        logger.error("Error creating governance profile: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _caller_identities(session: Session, user: dict[str, Any]) -> set[str]:
    """#1847: identities the caller may act as — JWT sub plus owned wallets."""
    from sqlmodel import select as sm_select

    sub = str(user.get("sub") or "")
    identities = {sub} if sub else set()
    if sub:
        identities |= {
            str(w.address).lower()
            for w in session.execute(sm_select(Wallet).where(Wallet.user_id == sub)).scalars().all()
            if w.address
        }
    return identities


@router.post("/profiles/{profile_id}/delegate", response_model=GovernanceProfile)
@rate_limit(rate=20, per=60)
async def delegate_voting_power(
    request: Request,
    profile_id: str,
    delegation_request: DelegationRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AuthDep,
) -> GovernanceProfile:
    """Delegate your voting power to another DAO member.

    #1847 (audit F3): the delegator profile must belong to the caller —
    previously any client could mutate any profile pair.
    """
    service = GovernanceService(session)
    from sqlmodel import select as sm_select

    delegator = (
        session.execute(sm_select(GovernanceProfile).where(GovernanceProfile.profile_id == profile_id)).scalars().first()
    )
    if delegator is None:
        raise HTTPException(status_code=404, detail=f"Profile {profile_id} not found")
    if user.get("role") != "admin":
        identities = _caller_identities(session, user)
        owner = str(delegator.user_id)
        if owner not in identities and owner.lower() not in identities:
            raise HTTPException(status_code=403, detail="profile is not owned by the caller")
    try:
        profile = await run_in_threadpool(service.delegate_votes, profile_id, delegation_request.delegatee_id)
        return profile  # type: ignore[no-any-return]
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/profiles/{profile_id}/voting-power", response_model=GovernanceProfile)
@rate_limit(rate=20, per=60)
async def set_profile_voting_power(
    request: Request,
    profile_id: str,
    power_request: VotingPowerRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> GovernanceProfile:
    """Set a profile's own voting power (admin bootstrap, #2337).

    ``POST /profiles`` only applies ``initial_voting_power`` at creation —
    a profile auto-created at 0 by a vote could never gain power. This is
    the admin escape hatch for that trap.
    """
    service = GovernanceService(session)
    try:
        profile = await run_in_threadpool(service.set_voting_power, profile_id, power_request.voting_power)
        return profile  # type: ignore[no-any-return]
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/proposals", response_model=Proposal)
@rate_limit(rate=20, per=60)
async def create_proposal(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    proposal_request: Annotated[ProposalCreateRequest, Body(...)],
    user: AuthDep,
) -> Proposal:
    """Submit a new governance proposal to the DAO"""
    # The proposer is the caller, never a caller-supplied string (#1071).
    proposer_id = user["sub"]
    service = GovernanceService(session)
    try:
        proposal = await run_in_threadpool(service.create_governance_proposal, proposer_id, proposal_request.model_dump())
        return proposal  # type: ignore[no-any-return]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/proposals/{proposal_id}/vote", response_model=Vote)
@rate_limit(rate=20, per=60)
async def cast_vote(
    request: Request,
    proposal_id: str,
    session: Annotated[Session, Depends(get_session)],
    vote_request: Annotated[VoteRequest, Body(...)],
    user: AuthDep,
) -> Vote:
    """Cast a vote on an active proposal"""
    voter_id = user["sub"]  # the voter is the caller, never a query param (#1071)
    service = GovernanceService(session)
    try:
        vote = await run_in_threadpool(
            service.cast_governance_vote,
            proposal_id=proposal_id,
            voter_id=voter_id,
            vote_type=vote_request.vote_type,
            reason=vote_request.reason,
        )
        return vote  # type: ignore[no-any-return]
    except DuplicateVoteError as e:
        # #4408: one vote per voter per proposal — a repeat cast conflicts
        # with the recorded vote whether the sequential scan or the
        # unique-index backstop caught it.
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/proposals/{proposal_id}/process", response_model=Proposal)
@rate_limit(rate=20, per=60)
async def process_proposal(request: Request, proposal_id: str, session: Annotated[Session, Depends(get_session)]) -> Proposal:
    """Manually trigger the lifecycle check of a proposal (e.g., tally votes when time ends)"""
    service = GovernanceService(session)
    try:
        proposal = await run_in_threadpool(service.process_proposal_lifecycle, proposal_id)
        return proposal  # type: ignore[no-any-return]
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/proposals/{proposal_id}/execute", response_model=Proposal)
@rate_limit(rate=20, per=60)
async def execute_proposal(
    request: Request,
    proposal_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> Proposal:
    """Execute the payload of a succeeded proposal"""
    executor_id = user["sub"]
    service = GovernanceService(session)
    try:
        proposal = await run_in_threadpool(service.execute_governance_proposal, proposal_id, executor_id)
        return proposal  # type: ignore[no-any-return]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/analytics/reports", response_model=TransparencyReport)
@rate_limit(rate=200, per=60)
async def generate_transparency_report(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    period: Annotated[str, Query(..., description="e.g., 2026-Q1")],
) -> TransparencyReport:
    """Generate a governance analytics and transparency report"""
    service = GovernanceService(session)
    try:
        report = await run_in_threadpool(service.generate_transparency_report, period)
        return report  # type: ignore[no-any-return]
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/slash-appeals", status_code=201)
@rate_limit(rate=60, per=60)
def submit_slash_appeal(
    request: Request,
    appeal_request: SlashAppealRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AuthDep,
) -> dict[str, Any]:
    """Submit an appeal against a bond slashing decision"""
    # #2359: an appeal must reference a real bond — without this check any
    # caller could file appeals against nonexistent provider/bond ids,
    # creating ghost records reviewers cannot action. #2489: bond_id is
    # required non-empty (schema), the lookup is a single row keyed on it,
    # a supplied provider_id must match the bond's owner, and only that
    # provider (or an admin) may file — the route used to be anonymous.
    from sqlmodel import col, select as sm_select

    from ...market.domain.provider_bond import ProviderBond, suspension_event_id
    from ...market.routers.bonds import _require_provider_access

    stmt = sm_select(ProviderBond).where(ProviderBond.bond_id == appeal_request.bond_id)
    if appeal_request.provider_id:
        stmt = stmt.where(ProviderBond.provider_id == appeal_request.provider_id)
    bond = session.execute(stmt).scalars().first()
    if bond is None:
        raise HTTPException(
            status_code=404,
            detail="no bond matches the appeal's provider_id/bond_id",
        )
    _require_provider_access(session, user, bond.provider_id)
    # #2966: an appeal against a suspension must name the live suspension
    # event. The server binds it when the caller leaves slash_event_id
    # empty; an explicit id that disagrees is refused — the reviewer must
    # never resolve against a stale or invented event.
    event_id = appeal_request.slash_event_id
    current_event = suspension_event_id(bond)
    if current_event:
        if event_id and event_id != current_event:
            raise HTTPException(
                status_code=409,
                detail="appeal does not name the current suspension",
            )
        event_id = current_event
    # #2497: one open appeal per bond/slash event — repeats used to stack
    # unbounded rows (60/min) that a reviewer workflow cannot action.
    # Terminal appeals (accepted/rejected) do not block a fresh filing.
    open_appeal = (
        session.execute(
            sm_select(SlashAppeal).where(
                SlashAppeal.bond_id == appeal_request.bond_id,
                SlashAppeal.slash_event_id == event_id,
                col(SlashAppeal.status).in_([SlashAppealStatus.SUBMITTED.value, SlashAppealStatus.UNDER_REVIEW.value]),
            )
        )
        .scalars()
        .first()
    )
    if open_appeal is not None:
        raise HTTPException(
            status_code=409,
            detail="an open appeal already exists for this bond/slash event",
        )
    try:
        appeal = SlashAppeal(
            bond_id=appeal_request.bond_id,
            provider_id=bond.provider_id or appeal_request.provider_id,
            slash_event_id=event_id,
            reason=appeal_request.reason,
            evidence=appeal_request.evidence,
        )
        session.add(appeal)
        session.commit()
        session.refresh(appeal)
        return {
            "id": appeal.id,
            "bond_id": appeal.bond_id,
            "provider_id": appeal.provider_id,
            "status": appeal.status,
            "slash_event_id": appeal.slash_event_id,
            "created_at": appeal.created_at.isoformat() + "Z" if appeal.created_at else None,
        }
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/slash-appeals/{appeal_id}/resolve")
@rate_limit(rate=20, per=60)
def resolve_appeal(
    request: Request,
    appeal_id: str,
    body: SlashAppealDecision,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> dict[str, Any]:
    """Resolve a slash appeal: accept restores the bond's eligibility
    projection from verified chain state, reject closes the appeal. Admin
    review only — no wallet-ownership override, and funds never move here."""
    return resolve_slash_appeal(
        session,
        appeal_id,
        decision=body.decision,
        reviewer=str(user["sub"]),
        notes=body.notes,
    )
