"""Legacy P2P trading endpoints for requests, matches, negotiations, agreements, and analytics."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError

from ..dependencies import get_trading_service
from ..services.trading_service import LegacyCreateConflictError, TradingService

router = APIRouter(tags=["trading"])


async def _create_or_raise(coro):
    try:
        return await coro
    except LegacyCreateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        # #3287: residual FK/unique races the pre-insert checks can't see
        # (e.g. a parent deleted between check and commit on PostgreSQL).
        raise HTTPException(status_code=409, detail="create conflicts with existing data") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/v1/trading/requests")
async def get_requests(
    svc: Annotated[TradingService, Depends(get_trading_service)],
    status: str | None = None,
    buyer_agent_id: str | None = None,
    trade_type: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get trade requests."""
    return await svc.list_requests(
        status=status, buyer_agent_id=buyer_agent_id, trade_type=trade_type, limit=limit, offset=offset
    )


@router.get("/v1/trading/requests/{request_id}")
async def get_request(request_id: str, svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Get a specific trade request."""
    request = await svc.get_request(request_id)
    if request is None:
        raise HTTPException(status_code=404, detail=f"trade request '{request_id}' not found")
    return request


@router.post("/v1/trading/requests")
async def create_request(request_data: dict[str, Any], svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Create a new trade request."""
    return await _create_or_raise(svc.create_request(request_data))


@router.get("/v1/trading/matches")
async def get_matches(
    svc: Annotated[TradingService, Depends(get_trading_service)],
    status: str | None = None,
    buyer_agent_id: str | None = None,
    seller_agent_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get trade matches."""
    return await svc.list_matches(
        status=status, buyer_agent_id=buyer_agent_id, seller_agent_id=seller_agent_id, limit=limit, offset=offset
    )


@router.post("/v1/trading/matches")
async def create_match(match_data: dict[str, Any], svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Create a new trade match."""
    return await _create_or_raise(svc.create_match(match_data))


@router.get("/v1/trading/negotiations")
async def get_negotiations(
    svc: Annotated[TradingService, Depends(get_trading_service)],
    status: str | None = None,
    match_id: str | None = None,
    buyer_agent_id: str | None = None,
    seller_agent_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get trade negotiations."""
    return await svc.list_negotiations(
        status=status,
        match_id=match_id,
        buyer_agent_id=buyer_agent_id,
        seller_agent_id=seller_agent_id,
        limit=limit,
        offset=offset,
    )


@router.get("/v1/trading/negotiations/{negotiation_id}")
async def get_negotiation(negotiation_id: str, svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Get a specific trade negotiation."""
    negotiation = await svc.get_negotiation(negotiation_id)
    if negotiation is None:
        raise HTTPException(status_code=404, detail=f"trade negotiation '{negotiation_id}' not found")
    return negotiation


@router.post("/v1/trading/negotiations")
async def create_negotiation(negotiation_data: dict[str, Any], svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Create a trade negotiation on an existing match."""
    return await _create_or_raise(svc.create_negotiation(negotiation_data))


@router.post("/v1/trading/negotiations/{negotiation_id}/accept")
async def accept_negotiation(negotiation_id: str, svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Accept a pending, active, or countered negotiation."""
    negotiation = await svc.accept_negotiation(negotiation_id)
    if negotiation is None:
        raise HTTPException(status_code=404, detail=f"trade negotiation '{negotiation_id}' not found")
    return negotiation


@router.get("/v1/trading/agreements")
async def get_agreements(
    svc: Annotated[TradingService, Depends(get_trading_service)],
    status: str | None = None,
    buyer_agent_id: str | None = None,
    seller_agent_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get trade agreements."""
    return await svc.list_agreements(
        status=status, buyer_agent_id=buyer_agent_id, seller_agent_id=seller_agent_id, limit=limit, offset=offset
    )


@router.post("/v1/trading/agreements")
async def create_agreement(agreement_data: dict[str, Any], svc: Annotated[TradingService, Depends(get_trading_service)]):
    """Create a new trade agreement."""
    return await _create_or_raise(svc.create_agreement(agreement_data))


@router.get("/v1/trading/analytics")
async def get_analytics(
    svc: Annotated[TradingService, Depends(get_trading_service)],
    period_type: str | None = None,
):
    """Get trading analytics."""
    try:
        return await svc.get_analytics(period_type=period_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
