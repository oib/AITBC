"""OpenClaw DAO economic parameter proposal endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from slowapi import Limiter
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import client_ip_for_rate_limit

from ....auth import AdminDep, AuthDep, require_auth
from ....metrics import governance_errors_total, governance_requests_total
from ....storage import get_session
from ....utils.cache import cached, get_cache_config
from ..domain.economic_proposal import EconomicParameterProposal
from ..domain.governance import effective_voting_power
from ..schemas.economic_proposal import (
    EconomicProposalCreate,
    EconomicProposalResponse,
    EconomicProposalVoteRequest,
)
from ..services.economic_proposal_service import EconomicProposalService, ProposalNotFoundError
from ..services.governance_service import GovernanceService

logger = get_logger(__name__)
limiter = Limiter(key_func=client_ip_for_rate_limit)
router = APIRouter(tags=["governance", "economics"], prefix="/economic-proposals", dependencies=[Depends(require_auth)])


def _get_service(session: Annotated[Session, Depends(get_session)]) -> EconomicProposalService:
    return EconomicProposalService(session)


@router.post("", response_model=EconomicProposalResponse, status_code=http_status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_proposal(
    request: Request,
    payload: EconomicProposalCreate,
    service: Annotated[EconomicProposalService, Depends(_get_service)],
    user: AuthDep,
) -> EconomicParameterProposal:
    """Create a new OpenClaw economic parameter proposal."""
    governance_requests_total.labels(endpoint="/economic-proposals", method="POST").inc()
    try:
        return await run_in_threadpool(
            service.create_proposal,
            proposer_id=user["sub"],  # the proposer is the caller (#1071)
            parameter_name=payload.parameter_name,
            current_value=payload.current_value,
            proposed_value=payload.proposed_value,
            unit=payload.unit,
            voting_days=payload.voting_days,
        )
    except Exception as e:
        governance_errors_total.labels(endpoint="/economic-proposals", method="POST", error_type="internal").inc()
        logger.error("Error creating economic proposal: %s", e)
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create proposal") from e


@router.get("/{proposal_id}", response_model=EconomicProposalResponse)
@limiter.limit("100/minute")
@cached(**get_cache_config("economic_proposals"))
async def get_proposal(
    request: Request,
    proposal_id: str,
    service: Annotated[EconomicProposalService, Depends(_get_service)],
) -> EconomicParameterProposal:
    """Get an economic parameter proposal by ID."""
    governance_requests_total.labels(endpoint="/economic-proposals/{proposal_id}", method="GET").inc()
    try:
        proposal = await run_in_threadpool(service.get_proposal, proposal_id)
        if proposal is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Proposal not found")
        return proposal
    except HTTPException:
        raise
    except Exception as e:
        governance_errors_total.labels(endpoint="/economic-proposals/{proposal_id}", method="GET", error_type="internal").inc()
        logger.error("Error fetching economic proposal %s: %s", proposal_id, e)
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch proposal") from e


@router.get("", response_model=list[EconomicProposalResponse])
@limiter.limit("100/minute")
@cached(**get_cache_config("economic_proposals"))
async def list_proposals(
    request: Request,
    service: Annotated[EconomicProposalService, Depends(_get_service)],
    proposer_id: str | None = None,
    parameter_name: str | None = None,
    status: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[EconomicParameterProposal]:
    """List economic parameter proposals with optional filters."""
    governance_requests_total.labels(endpoint="/economic-proposals", method="GET").inc()
    try:
        return await run_in_threadpool(
            service.list_proposals,
            proposer_id=proposer_id,
            parameter_name=parameter_name,
            status=status,
            limit=limit,
            offset=offset,
        )
    except Exception as e:
        governance_errors_total.labels(endpoint="/economic-proposals", method="GET", error_type="internal").inc()
        logger.error("Error listing economic proposals: %s", e)
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list proposals") from e


@router.post("/{proposal_id}/votes", response_model=EconomicProposalResponse)
@limiter.limit("60/minute")
async def vote_on_proposal(
    request: Request,
    proposal_id: str,
    payload: EconomicProposalVoteRequest,
    service: Annotated[EconomicProposalService, Depends(_get_service)],
    session: Annotated[Session, Depends(get_session)],
    user: AuthDep,
) -> EconomicParameterProposal:
    """Cast a vote on an economic parameter proposal."""
    governance_requests_total.labels(endpoint="/economic-proposals/{proposal_id}/votes", method="POST").inc()
    # Weight comes from the caller's governance profile, not the body (#1071);
    # the voter id is the JWT sub so one-vote-per-voter dedup is caller-bound
    # (#2494).
    voter_id = user["sub"]
    profile = await run_in_threadpool(GovernanceService(session).get_or_create_profile, voter_id, 0.0)
    voting_power = effective_voting_power(profile)
    # Same contract as grants vote (#2356): a zero-power vote must not return
    # 200, record the voter and add 0.0 to the tally — that burns the
    # voter's one vote on a no-op. Reject it so the caller stakes/delegates
    # first; the voter stays unrecorded and can vote once they have power.
    if voting_power <= 0:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="voter has no voting power — stake AITBC or receive delegation via a governance profile first",
        )
    try:
        return await run_in_threadpool(service.vote, proposal_id, payload.vote, voting_power, voter_id=voter_id)
    except ProposalNotFoundError as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/votes", method="POST", error_type="not_found"
        ).inc()
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/votes", method="POST", error_type="invalid_request"
        ).inc()
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/votes", method="POST", error_type="internal"
        ).inc()
        logger.error("Error voting on economic proposal %s: %s", proposal_id, e)
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to record vote") from e


@router.post("/{proposal_id}/execute", response_model=EconomicProposalResponse)
@limiter.limit("30/minute")
async def execute_proposal(
    request: Request,
    proposal_id: str,
    service: Annotated[EconomicProposalService, Depends(_get_service)],
    user: AdminDep,
) -> EconomicParameterProposal:
    """Execute an economic parameter proposal after voting closes.

    #2494: execution moves ``proposed_value`` into ``current_value`` — it
    is an operator action, gated to the admin role like governance's
    ``/proposals/{id}/execute``; any authenticated caller must not be able
    to apply a passed parameter change.
    """
    governance_requests_total.labels(endpoint="/economic-proposals/{proposal_id}/execute", method="POST").inc()
    try:
        return await run_in_threadpool(service.execute_proposal, proposal_id)
    except ProposalNotFoundError as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/execute", method="POST", error_type="not_found"
        ).inc()
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/execute", method="POST", error_type="invalid_request"
        ).inc()
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        governance_errors_total.labels(
            endpoint="/economic-proposals/{proposal_id}/execute", method="POST", error_type="internal"
        ).inc()
        logger.error("Error executing economic proposal %s: %s", proposal_id, e)
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to execute proposal") from e
