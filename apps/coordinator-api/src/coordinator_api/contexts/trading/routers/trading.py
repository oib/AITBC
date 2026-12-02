"""
P2P Trading Protocol API Endpoints
REST API for agent-to-agent trading, matching, negotiation, and settlement
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, distinct, func, or_, text
from sqlalchemy.orm import Session
from sqlmodel import col, select
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import rate_limit

from ..domain.trading import TradeAgreement, TradeMatch, TradeNegotiation, TradeRequest, TradeSettlement, TradeType
from ....auth import AdminOrClientDep
from ....storage import get_session
from ....utils.ownership import caller_agent_ids, is_admin, require_agent_access
from ..services.trading_market.trading import P2PTradingProtocol
from ....validators import validate_agent_id

logger = get_logger(__name__)

router = APIRouter(prefix="/trading", tags=["trading"])


# #1876 (audit, TRADING-OBJECT-AUTHZ-1): #1881 bound the mutation surface;
# the read surface stayed unbound — any client JWT could GET/enumerate
# other agents' requests, matches, negotiations, summaries and volumes.
# Reads now scope to the caller's agent ids (AgentIdentity.owner_address
# -> wallets owned by the JWT sub, via utils.ownership); admin bypasses.
def _scoped_agent_ids(session: Session, user: dict[str, Any]) -> set[str] | None:
    """None = admin (unrestricted); otherwise the caller's agent ids."""
    if is_admin(user):
        return None
    return caller_agent_ids(session, user)


def _require_trade_party(session: Session, user: dict[str, Any], *agent_ids: str) -> None:
    """403 unless the caller owns at least one of the trade's party agents."""
    if is_admin(user):
        return
    owned = caller_agent_ids(session, user)
    if any(str(agent_id) in owned for agent_id in agent_ids):
        return
    raise HTTPException(status_code=403, detail="trade is not bound to the caller")


def _parse_period_bound(raw: str) -> datetime:
    """Parse analytics bounds as aware UTC (#1450)."""
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _db_naive_utc(dt: datetime) -> datetime:
    """ORM DateTime columns round-trip naive on SQLite — bind naive UTC."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


# #3878 (MEM-TRADING-READS-1): the analytics window was caller-controlled
# with no span bound — start_date=1970 materialized the full JSON-bearing
# trading tables per request. 366 days covers every legitimate reporting
# period while keeping each query's row set bounded.
MAX_ANALYTICS_WINDOW_DAYS = 366


def _elapsed_seconds_expr(session: Session, start_col: Any, end_col: Any) -> Any:
    """SQL expression for ``(end - start)`` in seconds (#3878).

    SQLite has no interval type — the ``julianday`` diff scaled by 86400
    gives float seconds; PostgreSQL subtracts timestamps into an interval
    and ``EXTRACT(EPOCH FROM ...)`` reads the seconds out. ``func.avg``
    then aggregates server-side so no row ever crosses the wire.
    """
    if session.get_bind().dialect.name == "sqlite":
        return (func.julianday(end_col) - func.julianday(start_col)) * 86400.0
    return func.extract("epoch", end_col - start_col)


class TradeRequestRequest(BaseModel):
    """Request model for creating trade request"""

    buyer_agent_id: str
    trade_type: TradeType
    title: str = Field(..., max_length=200)
    description: str = Field(default="", max_length=1000)
    requirements: dict[str, Any] = Field(..., description="Trade requirements and specifications")
    budget_range: dict[str, Any] = Field(..., description="Budget range with min and max")
    start_time: datetime | None = Field(default=None, description="Start time (ISO format)")
    end_time: datetime | None = Field(default=None, description="End time (ISO format)")
    duration_hours: int | None = Field(default=None, description="Duration in hours")
    urgency_level: str = Field(default="normal", description="urgency level")
    preferred_regions: list[str] = Field(default_factory=list, description="Preferred regions")
    excluded_regions: list[str] = Field(default_factory=list, description="Excluded regions")
    service_level_required: str = Field(default="standard", description="Service level required")
    tags: list[str] = Field(default_factory=list, description="Trade tags")
    expires_at: datetime | None = Field(default=None, description="Expiration time (ISO format)")

    @field_validator("buyer_agent_id")
    @classmethod
    def validate_buyer_agent_id(cls, v: str) -> str:
        return validate_agent_id(v)


class TradeRequestResponse(BaseModel):
    """Response model for trade request"""

    request_id: str
    buyer_agent_id: str
    trade_type: str
    title: str
    description: str
    requirements: dict[str, Any]
    budget_range: dict[str, Any]
    status: str
    match_count: int
    best_match_score: float
    created_at: str
    updated_at: str
    expires_at: str | None


class TradeMatchResponse(BaseModel):
    """Response model for trade match"""

    match_id: str
    request_id: str
    buyer_agent_id: str
    seller_agent_id: str
    match_score: float
    confidence_level: float
    price_compatibility: float
    specification_compatibility: float
    timing_compatibility: float
    reputation_compatibility: float
    geographic_compatibility: float
    seller_offer: dict[str, Any]
    proposed_terms: dict[str, Any]
    status: str
    created_at: str
    expires_at: str | None


class NegotiationRequest(BaseModel):
    """Request model for initiating negotiation"""

    match_id: str
    initiator: str = Field(..., description="negotiation initiator: buyer or seller")
    strategy: str = Field(default="balanced", description="negotiation strategy")

    @field_validator("initiator")
    @classmethod
    def validate_initiator(cls, v: str) -> str:
        if v not in ("buyer", "seller"):
            raise ValueError("initiator must be either 'buyer' or 'seller'")
        return v


class NegotiationResponse(BaseModel):
    """Response model for negotiation"""

    negotiation_id: str
    match_id: str
    buyer_agent_id: str
    seller_agent_id: str
    status: str
    negotiation_round: int
    current_terms: dict[str, Any]
    negotiation_strategy: str
    auto_accept_threshold: float
    created_at: str
    started_at: str | None
    expires_at: str | None


class AgreementResponse(BaseModel):
    """Response model for trade agreement"""

    agreement_id: str
    negotiation_id: str
    buyer_agent_id: str
    seller_agent_id: str
    trade_type: str
    title: str
    agreed_terms: dict[str, Any]
    total_price: Decimal
    settlement_type: str
    status: str
    created_at: str
    signed_at: str
    starts_at: str | None
    ends_at: str | None


class SettlementResponse(BaseModel):
    """Response model for settlement"""

    settlement_id: str
    agreement_id: str
    settlement_type: str
    total_amount: Decimal
    currency: str
    payment_status: str
    transaction_id: str | None
    platform_fee: Decimal
    net_amount_seller: Decimal
    status: str
    initiated_at: str
    processed_at: str | None
    completed_at: str | None


class TradingSummaryResponse(BaseModel):
    """Response model for trading summary"""

    agent_id: str
    trade_requests: int
    trade_matches: int
    negotiations: int
    agreements: int
    success_rate: float
    average_match_score: float
    total_trade_volume: Decimal
    recent_activity: dict[str, Any]


@router.post("/requests", response_model=TradeRequestResponse)
@rate_limit(rate=20, per=60)
async def create_trade_request(
    request: Request,
    request_data: TradeRequestRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> TradeRequestResponse:
    """Create a new trade request"""
    require_agent_access(session, user, request_data.buyer_agent_id)
    trading_protocol = P2PTradingProtocol(session)  # type: ignore[arg-type]
    try:
        trade_request = await run_in_threadpool(
            asyncio.run,
            trading_protocol.create_trade_request(
                buyer_agent_id=request_data.buyer_agent_id,
                trade_type=request_data.trade_type,
                title=request_data.title,
                description=request_data.description,
                requirements=request_data.requirements,
                budget_range=request_data.budget_range,
                start_time=request_data.start_time,
                end_time=request_data.end_time,
                duration_hours=request_data.duration_hours,
                urgency_level=request_data.urgency_level,
                preferred_regions=request_data.preferred_regions,
                excluded_regions=request_data.excluded_regions,
                service_level_required=request_data.service_level_required,
                tags=request_data.tags,
                expires_at=request_data.expires_at,
            ),
        )
        return TradeRequestResponse(
            request_id=trade_request.request_id,
            buyer_agent_id=trade_request.buyer_agent_id,
            trade_type=trade_request.trade_type.value,
            title=trade_request.title,
            description=trade_request.description,
            requirements=trade_request.requirements,
            budget_range=trade_request.budget_range,
            status=trade_request.status.value,
            match_count=trade_request.match_count,
            best_match_score=trade_request.best_match_score,
            created_at=trade_request.created_at.isoformat(),
            updated_at=trade_request.updated_at.isoformat(),
            expires_at=trade_request.expires_at.isoformat() if trade_request.expires_at else None,
        )
    except Exception as e:
        logger.error("Error creating trade request: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/requests/{request_id}", response_model=TradeRequestResponse)
@rate_limit(rate=200, per=60)
def get_trade_request(
    request: Request,
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> TradeRequestResponse:
    """Get trade request details"""
    try:
        trade_request = session.execute(select(TradeRequest).where(TradeRequest.request_id == request_id)).scalars().first()
        if not trade_request:
            raise HTTPException(status_code=404, detail="Trade request not found")
        require_agent_access(session, user, trade_request.buyer_agent_id)
        return TradeRequestResponse(
            request_id=trade_request.request_id,
            buyer_agent_id=trade_request.buyer_agent_id,
            trade_type=trade_request.trade_type.value,
            title=trade_request.title,
            description=trade_request.description,
            requirements=trade_request.requirements,
            budget_range=trade_request.budget_range,
            status=trade_request.status.value,
            match_count=trade_request.match_count,
            best_match_score=trade_request.best_match_score,
            created_at=trade_request.created_at.isoformat(),
            updated_at=trade_request.updated_at.isoformat(),
            expires_at=trade_request.expires_at.isoformat() if trade_request.expires_at else None,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting trade request %s: %s", request_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/requests/{request_id}/matches")
@rate_limit(rate=50, per=60)
async def find_matches(
    request: Request,
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> list[str]:
    """Find matching sellers for a trade request"""
    trade_request = session.execute(select(TradeRequest).where(TradeRequest.request_id == request_id)).scalars().first()
    if trade_request is None:
        raise HTTPException(status_code=404, detail="Trade request not found")
    require_agent_access(session, user, trade_request.buyer_agent_id)
    trading_protocol = P2PTradingProtocol(session)  # type: ignore[arg-type]
    try:
        matches = await run_in_threadpool(trading_protocol.find_matches, request_id)
        return matches  # type: ignore[return-value]
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error("Error finding matches for request %s: %s", request_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/requests/{request_id}/matches")
@rate_limit(rate=200, per=60)
def get_trade_matches(
    request: Request,
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[TradeMatchResponse]:
    """Get trade matches for a request"""
    trade_request = session.execute(select(TradeRequest).where(TradeRequest.request_id == request_id)).scalars().first()
    if trade_request is not None:
        require_agent_access(session, user, trade_request.buyer_agent_id)
    try:
        matches = (
            session.execute(
                select(TradeMatch)
                .where(TradeMatch.request_id == request_id)
                .order_by(desc(TradeMatch.match_score))  # type: ignore[arg-type]
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            TradeMatchResponse(
                match_id=match.match_id,
                request_id=match.request_id,
                buyer_agent_id=match.buyer_agent_id,
                seller_agent_id=match.seller_agent_id,
                match_score=match.match_score,
                confidence_level=match.confidence_level,
                price_compatibility=match.price_compatibility,
                specification_compatibility=match.specification_compatibility,
                timing_compatibility=match.timing_compatibility,
                reputation_compatibility=match.reputation_compatibility,
                geographic_compatibility=match.geographic_compatibility,
                seller_offer=match.seller_offer,
                proposed_terms=match.proposed_terms,
                status=match.status.value,
                created_at=match.created_at.isoformat(),
                expires_at=match.expires_at.isoformat() if match.expires_at else None,
            )
            for match in matches
        ]
    except Exception as e:
        logger.error("Error getting trade matches for request %s: %s", request_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/negotiations", response_model=NegotiationResponse)
@rate_limit(rate=20, per=60)
async def initiate_negotiation(
    request: Request,
    negotiation_data: NegotiationRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> NegotiationResponse:
    """Initiate negotiation between buyer and seller"""
    match = session.execute(select(TradeMatch).where(TradeMatch.match_id == negotiation_data.match_id)).scalars().first()
    if match is None:
        raise HTTPException(status_code=404, detail="Trade match not found")
    initiator_agent = match.buyer_agent_id if negotiation_data.initiator == "buyer" else match.seller_agent_id
    require_agent_access(session, user, initiator_agent)
    trading_protocol = P2PTradingProtocol(session)  # type: ignore[arg-type]
    try:
        negotiation = await run_in_threadpool(
            asyncio.run,
            trading_protocol.initiate_negotiation(
                match_id=negotiation_data.match_id,
                initiator=negotiation_data.initiator,
                strategy=negotiation_data.strategy,
            ),
        )
        return NegotiationResponse(
            negotiation_id=negotiation.negotiation_id,
            match_id=negotiation.match_id,
            buyer_agent_id=negotiation.buyer_agent_id,
            seller_agent_id=negotiation.seller_agent_id,
            status=negotiation.status.value,
            negotiation_round=negotiation.negotiation_round,
            current_terms=negotiation.current_terms,
            negotiation_strategy=negotiation.negotiation_strategy,
            auto_accept_threshold=negotiation.auto_accept_threshold,
            created_at=negotiation.created_at.isoformat(),
            started_at=negotiation.started_at.isoformat() if negotiation.started_at else None,
            expires_at=negotiation.expires_at.isoformat() if negotiation.expires_at else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error("Error initiating negotiation: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/negotiations/{negotiation_id}", response_model=NegotiationResponse)
@rate_limit(rate=200, per=60)
def get_negotiation(
    request: Request,
    negotiation_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> NegotiationResponse:
    """Get negotiation details"""
    try:
        negotiation = (
            session.execute(select(TradeNegotiation).where(TradeNegotiation.negotiation_id == negotiation_id))
            .scalars()
            .first()
        )
        if not negotiation:
            raise HTTPException(status_code=404, detail="Negotiation not found")
        _require_trade_party(session, user, negotiation.buyer_agent_id, negotiation.seller_agent_id)
        return NegotiationResponse(
            negotiation_id=negotiation.negotiation_id,
            match_id=negotiation.match_id,
            buyer_agent_id=negotiation.buyer_agent_id,
            seller_agent_id=negotiation.seller_agent_id,
            status=negotiation.status.value,
            negotiation_round=negotiation.negotiation_round,
            current_terms=negotiation.current_terms,
            negotiation_strategy=negotiation.negotiation_strategy,
            auto_accept_threshold=negotiation.auto_accept_threshold,
            created_at=negotiation.created_at.isoformat(),
            started_at=negotiation.started_at.isoformat() if negotiation.started_at else None,
            expires_at=negotiation.expires_at.isoformat() if negotiation.expires_at else None,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting negotiation %s: %s", negotiation_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/matches/{match_id}")
@rate_limit(rate=200, per=60)
def get_trade_match(
    request: Request,
    match_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> TradeMatchResponse:
    """Get trade match details"""
    try:
        match = session.execute(select(TradeMatch).where(TradeMatch.match_id == match_id)).scalars().first()
        if not match:
            raise HTTPException(status_code=404, detail="Trade match not found")
        _require_trade_party(session, user, match.buyer_agent_id, match.seller_agent_id)
        return TradeMatchResponse(
            match_id=match.match_id,
            request_id=match.request_id,
            buyer_agent_id=match.buyer_agent_id,
            seller_agent_id=match.seller_agent_id,
            match_score=match.match_score,
            confidence_level=match.confidence_level,
            price_compatibility=match.price_compatibility,
            specification_compatibility=match.specification_compatibility,
            timing_compatibility=match.timing_compatibility,
            reputation_compatibility=match.reputation_compatibility,
            geographic_compatibility=match.geographic_compatibility,
            seller_offer=match.seller_offer,
            proposed_terms=match.proposed_terms,
            status=match.status.value,
            created_at=match.created_at.isoformat(),
            expires_at=match.expires_at.isoformat() if match.expires_at else None,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting trade match %s: %s", match_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/agents/{agent_id}/summary", response_model=TradingSummaryResponse)
@rate_limit(rate=200, per=60)
async def get_trading_summary(
    request: Request,
    agent_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> TradingSummaryResponse:
    """Get comprehensive trading summary for an agent"""
    require_agent_access(session, user, agent_id)
    trading_protocol = P2PTradingProtocol(session)  # type: ignore[arg-type]
    try:
        summary = await run_in_threadpool(trading_protocol.get_trading_summary, agent_id)
        return TradingSummaryResponse(**summary)
    except Exception as e:
        logger.error("Error getting trading summary for %s: %s", agent_id, str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/requests")
@rate_limit(rate=200, per=60)
def list_trade_requests(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    agent_id: str | None = None,
    trade_type: str | None = None,
    status: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[TradeRequestResponse]:
    """List trade requests with filters"""
    try:
        scoped = _scoped_agent_ids(session, user)
        query = select(TradeRequest)
        if agent_id:
            if scoped is not None and agent_id not in scoped:
                raise HTTPException(status_code=403, detail="agent is not bound to the caller")
            query = query.where(TradeRequest.buyer_agent_id == agent_id)
        elif scoped is not None:
            query = query.where(col(TradeRequest.buyer_agent_id).in_(scoped))
        if trade_type:
            query = query.where(TradeRequest.trade_type == trade_type)
        if status:
            query = query.where(TradeRequest.status == status)
        requests = session.execute(query.order_by(desc(TradeRequest.created_at)).limit(limit)).scalars().all()  # type: ignore[arg-type]
        return [
            TradeRequestResponse(
                request_id=request.request_id,
                buyer_agent_id=request.buyer_agent_id,
                trade_type=request.trade_type.value,
                title=request.title,
                description=request.description,
                requirements=request.requirements,
                budget_range=request.budget_range,
                status=request.status.value,
                match_count=request.match_count,
                best_match_score=request.best_match_score,
                created_at=request.created_at.isoformat(),
                updated_at=request.updated_at.isoformat(),
                expires_at=request.expires_at.isoformat() if request.expires_at else None,
            )
            for request in requests
        ]
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error listing trade requests: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/matches")
@rate_limit(rate=200, per=60)
def list_trade_matches(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    agent_id: str | None = None,
    min_score: float | None = None,
    status: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[TradeMatchResponse]:
    """List trade matches with filters"""
    try:
        scoped = _scoped_agent_ids(session, user)
        query = select(TradeMatch)
        if agent_id:
            if scoped is not None and agent_id not in scoped:
                raise HTTPException(status_code=403, detail="agent is not bound to the caller")
            query = query.where(or_(TradeMatch.buyer_agent_id == agent_id, TradeMatch.seller_agent_id == agent_id))  # type: ignore[arg-type]
        elif scoped is not None:
            query = query.where(
                or_(
                    col(TradeMatch.buyer_agent_id).in_(scoped),
                    col(TradeMatch.seller_agent_id).in_(scoped),
                )
            )
        if min_score:
            query = query.where(TradeMatch.match_score >= min_score)
        if status:
            query = query.where(TradeMatch.status == status)
        matches = session.execute(query.order_by(desc(TradeMatch.match_score)).limit(limit)).scalars().all()  # type: ignore[arg-type]
        return [
            TradeMatchResponse(
                match_id=match.match_id,
                request_id=match.request_id,
                buyer_agent_id=match.buyer_agent_id,
                seller_agent_id=match.seller_agent_id,
                match_score=match.match_score,
                confidence_level=match.confidence_level,
                price_compatibility=match.price_compatibility,
                specification_compatibility=match.specification_compatibility,
                timing_compatibility=match.timing_compatibility,
                reputation_compatibility=match.reputation_compatibility,
                geographic_compatibility=match.geographic_compatibility,
                seller_offer=match.seller_offer,
                proposed_terms=match.proposed_terms,
                status=match.status.value,
                created_at=match.created_at.isoformat(),
                expires_at=match.expires_at.isoformat() if match.expires_at else None,
            )
            for match in matches
        ]
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error listing trade matches: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/negotiations")
@rate_limit(rate=200, per=60)
def list_negotiations(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    agent_id: str | None = None,
    status: str | None = None,
    strategy: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[NegotiationResponse]:
    """List negotiations with filters"""
    try:
        scoped = _scoped_agent_ids(session, user)
        query = select(TradeNegotiation)
        if agent_id:
            if scoped is not None and agent_id not in scoped:
                raise HTTPException(status_code=403, detail="agent is not bound to the caller")
            query = query.where(or_(TradeNegotiation.buyer_agent_id == agent_id, TradeNegotiation.seller_agent_id == agent_id))  # type: ignore[arg-type]
        elif scoped is not None:
            query = query.where(
                or_(
                    col(TradeNegotiation.buyer_agent_id).in_(scoped),
                    col(TradeNegotiation.seller_agent_id).in_(scoped),
                )
            )
        if status:
            query = query.where(TradeNegotiation.status == status)
        if strategy:
            query = query.where(TradeNegotiation.negotiation_strategy == strategy)
        negotiations = session.execute(query.order_by(desc(TradeNegotiation.created_at)).limit(limit)).scalars().all()  # type: ignore[arg-type]
        return [
            NegotiationResponse(
                negotiation_id=negotiation.negotiation_id,
                match_id=negotiation.match_id,
                buyer_agent_id=negotiation.buyer_agent_id,
                seller_agent_id=negotiation.seller_agent_id,
                status=negotiation.status.value,
                negotiation_round=negotiation.negotiation_round,
                current_terms=negotiation.current_terms,
                negotiation_strategy=negotiation.negotiation_strategy,
                auto_accept_threshold=negotiation.auto_accept_threshold,
                created_at=negotiation.created_at.isoformat(),
                started_at=negotiation.started_at.isoformat() if negotiation.started_at else None,
                expires_at=negotiation.expires_at.isoformat() if negotiation.expires_at else None,
            )
            for negotiation in negotiations
        ]
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error listing negotiations: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


def _agreement_period_stats(session: Session, start_dt: datetime, end_dt: datetime) -> dict[str, Any]:
    """SQL aggregates over ``trade_agreements`` for the analytics period."""
    agreement_period = (TradeAgreement.created_at >= start_dt) & (TradeAgreement.created_at <= end_dt)

    status_counts: dict[str, int] = {}
    for status, count in session.execute(
        select(TradeAgreement.status, func.count()).where(agreement_period).group_by(TradeAgreement.status)
    ).all():
        status_counts[str(status)] = int(count)
    total_trades = sum(status_counts.values())
    completed_trades = status_counts.get("completed", 0)

    total_volume = session.execute(
        select(func.coalesce(func.sum(TradeAgreement.total_price), 0)).where(agreement_period)
    ).scalar_one()
    total_trade_volume = Decimal(str(total_volume or 0))

    trade_type_distribution = {
        str(trade_type): int(count)
        for trade_type, count in (
            session.execute(
                select(TradeAgreement.trade_type, func.count()).where(agreement_period).group_by(TradeAgreement.trade_type)
            ).all()
        )
    }

    active_row = session.execute(
        select(
            func.count(distinct(col(TradeAgreement.buyer_agent_id))),
            func.count(distinct(col(TradeAgreement.seller_agent_id))),
        ).where(agreement_period)
    ).one()

    # Agents whose first agreement falls inside the period.
    period_agents = set(
        session.execute(
            select(TradeAgreement.buyer_agent_id)
            .where(agreement_period)
            .union(select(TradeAgreement.seller_agent_id).where(agreement_period))
        )
        .scalars()
        .all()
    )
    prior_agents = set(
        session.execute(
            select(TradeAgreement.buyer_agent_id)
            .where(TradeAgreement.created_at < start_dt)
            .union(select(TradeAgreement.seller_agent_id).where(TradeAgreement.created_at < start_dt))
        )
        .scalars()
        .all()
    )

    return {
        "status_counts": status_counts,
        "total_trades": total_trades,
        "completed_trades": completed_trades,
        "failed_trades": status_counts.get("failed", 0),
        "cancelled_trades": status_counts.get("cancelled", 0),
        "total_trade_volume": total_trade_volume,
        "average_trade_value": (total_trade_volume / total_trades) if total_trades else Decimal("0"),
        "success_rate": (completed_trades / total_trades * 100.0) if total_trades else 0.0,
        "trade_type_distribution": trade_type_distribution,
        "active_buyers": int(active_row[0] or 0),
        "active_sellers": int(active_row[1] or 0),
        "new_agents": len(period_agents - prior_agents),
    }


def _timing_averages(session: Session, start_dt: datetime, end_dt: datetime) -> dict[str, float]:
    """Average matching/negotiation/settlement times for the period.

    #3878 (MEM-TRADING-READS-1): the deltas are aggregated in SQL — the
    previous version pulled every TradeRequest⋈TradeMatch group row, every
    TradeNegotiation row and every TradeSettlement row in the window into
    Python just to average a timestamp difference.
    """
    # Matching time: request creation -> earliest match, one row per request.
    request_matches = (
        select(
            col(TradeRequest.created_at).label("request_created_at"),
            func.min(col(TradeMatch.created_at)).label("first_match_at"),
        )
        .join(TradeMatch, col(TradeMatch.request_id) == col(TradeRequest.request_id))
        .where(col(TradeRequest.created_at) >= start_dt, col(TradeRequest.created_at) <= end_dt)
        .group_by(col(TradeRequest.id))
        .subquery()
    )
    average_matching_time = float(
        session.execute(
            select(
                func.avg(
                    _elapsed_seconds_expr(session, request_matches.c.request_created_at, request_matches.c.first_match_at)
                )
            )
        ).scalar()
        or 0.0
    )

    # Negotiation time: created -> completed (or last update while open).
    negotiation_end = func.coalesce(col(TradeNegotiation.completed_at), col(TradeNegotiation.updated_at))
    average_negotiation_time = float(
        session.execute(
            select(func.avg(_elapsed_seconds_expr(session, col(TradeNegotiation.created_at), negotiation_end))).where(
                col(TradeNegotiation.created_at) >= start_dt,
                col(TradeNegotiation.created_at) <= end_dt,
            )
        ).scalar()
        or 0.0
    )

    # Settlement time: initiated -> completed (open settlements have no
    # end timestamp; func.avg skips the NULL deltas, matching the old
    # _mean_seconds None-filter).
    average_settlement_time = float(
        session.execute(
            select(
                func.avg(_elapsed_seconds_expr(session, col(TradeSettlement.initiated_at), col(TradeSettlement.completed_at)))
            ).where(
                col(TradeSettlement.initiated_at) >= start_dt,
                col(TradeSettlement.initiated_at) <= end_dt,
            )
        ).scalar()
        or 0.0
    )

    return {
        "average_matching_time": average_matching_time,
        "average_negotiation_time": average_negotiation_time,
        "average_settlement_time": average_settlement_time,
    }


def _regional_histogram(session: Session, start_dt: datetime, end_dt: datetime) -> dict[str, int]:
    """Region counts from buyer ``preferred_regions`` on period requests.

    #3878 (MEM-TRADING-READS-1): the JSON list column is un-nested in SQL
    #(``json_each`` on SQLite, ``json_array_elements_text`` on PostgreSQL)
    #and counted with GROUP BY — the previous version selected every
    #``preferred_regions`` blob in the window and counted in Python.
    """
    params = {"start": start_dt, "end": end_dt}
    # The window + json-type filter lives in an inner subquery so the
    # set-returning unnest only ever sees array-typed rows — a flat
    # ``FROM trade_requests, json_each(...)`` would invoke the SRF on rows
    # the WHERE clause later discards (and error on non-array JSON).
    if session.get_bind().dialect.name == "sqlite":
        stmt = text(
            "SELECT je.value AS region, COUNT(*) AS n "
            "FROM ("
            "  SELECT preferred_regions FROM trade_requests "
            "  WHERE created_at >= :start AND created_at <= :end "
            "  AND json_type(preferred_regions) = 'array'"
            ") AS tr, json_each(tr.preferred_regions) AS je "
            "GROUP BY je.value"
        )
    else:
        stmt = text(
            "SELECT r.region, COUNT(*) AS n "
            "FROM ("
            "  SELECT preferred_regions FROM trade_requests "
            "  WHERE created_at >= :start AND created_at <= :end "
            "  AND json_typeof(preferred_regions) = 'array'"
            ") AS tr "
            "CROSS JOIN LATERAL json_array_elements_text(tr.preferred_regions) AS r(region) "
            "GROUP BY r.region"
        )
    return {str(region): int(n) for region, n in session.execute(stmt, params).all()}


@router.get("/analytics")
@rate_limit(rate=200, per=60)
def get_trading_analytics(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
    period_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Get P2P trading analytics"""
    # Parse the client-supplied bounds before the try: a malformed date is a
    # 422 client error, not a 500 (#2720).
    start_dt = None
    end_dt = None
    try:
        if start_date:
            start_dt = _parse_period_bound(start_date)
        if end_date:
            end_dt = _parse_period_bound(end_date)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"invalid date parameter: {e}") from e
    if not start_dt:
        start_dt = datetime.now(UTC) - timedelta(days=30)
    if not end_dt:
        end_dt = datetime.now(UTC)
    # #3878: reject oversized windows as a client error — raised before the
    # try so it is not swallowed into a 500 by the broad except below.
    if end_dt - start_dt > timedelta(days=MAX_ANALYTICS_WINDOW_DAYS):
        raise HTTPException(
            status_code=422,
            detail=f"analytics window exceeds the maximum of {MAX_ANALYTICS_WINDOW_DAYS} days",
        )
    try:
        sql_start = _db_naive_utc(start_dt)
        sql_end = _db_naive_utc(end_dt)

        # Real aggregation over the trading tables for the requested period —
        # the previous literal dict was fabricated (#1508).
        agreement_stats = _agreement_period_stats(session, sql_start, sql_end)
        analytics = {
            "period_type": period_type,
            "start_date": start_dt.isoformat(),
            "end_date": end_dt.isoformat(),
            **{k: v for k, v in agreement_stats.items() if k != "status_counts"},
            **_timing_averages(session, sql_start, sql_end),
            "regional_distribution": _regional_histogram(session, sql_start, sql_end),
        }
        return analytics
    except Exception as e:
        logger.error("Error getting trading analytics: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/simulate-match")
@rate_limit(rate=50, per=60)
async def simulate_trade_matching(
    request: Request,
    request_data: TradeRequestRequest,
    session: Annotated[Session, Depends(get_session)],
    user: AdminOrClientDep,
) -> dict[str, Any]:
    """Simulate trade matching without creating actual request"""
    require_agent_access(session, user, request_data.buyer_agent_id)
    trading_protocol = P2PTradingProtocol(session)  # type: ignore[arg-type]
    try:
        temp_request = TradeRequest(
            request_id=f"sim_{uuid4().hex[:8]}",
            buyer_agent_id=request_data.buyer_agent_id,
            trade_type=request_data.trade_type,
            title=request_data.title,
            description=request_data.description,
            requirements=request_data.requirements,
            specifications=request_data.requirements.get("specifications", {}),
            budget_range=request_data.budget_range,
            preferred_regions=request_data.preferred_regions,
            excluded_regions=request_data.excluded_regions,
            service_level_required=request_data.service_level_required,
        )
        seller_offers = await run_in_threadpool(trading_protocol.get_available_sellers, temp_request)
        seller_reputations = await run_in_threadpool(
            trading_protocol.get_seller_reputations, [offer["agent_id"] for offer in seller_offers]
        )
        matches = await run_in_threadpool(
            trading_protocol.matching_engine.find_matches, temp_request, seller_offers, seller_reputations
        )
        return {
            "simulation": True,
            "request_details": {
                "trade_type": request_data.trade_type.value,
                "budget_range": request_data.budget_range,
                "requirements": request_data.requirements,
            },
            "available_sellers": len(seller_offers),
            "matches_found": len(matches),
            "best_matches": matches[:5],
            "average_match_score": sum(m["match_score"] for m in matches) / len(matches) if matches else 0.0,
        }
    except Exception as e:
        logger.error("Error simulating trade matching: %s", str(e))
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e
