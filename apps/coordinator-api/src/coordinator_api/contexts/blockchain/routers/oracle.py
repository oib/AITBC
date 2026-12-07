"""
Oracle Router - Price feed API endpoints

Provides:
- Price queries
- Price history
- Admin price setting
"""

from __future__ import annotations

import logging
import math
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, field_validator

from ....auth import AdminDep
from ..services.oracle_service import get_oracle_service
from aitbc.rate_limiting import rate_limit

router = APIRouter(prefix="/oracle", tags=["oracle"])

# Expected failure surface for the oracle endpoints: the service's own
# helpers can surface httpx transport errors and decimal parse failures on
# top of the usual data-shape/runtime errors. BaseExceptions still
# propagate; HTTPException is re-raised explicitly where it can occur.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    InvalidOperation,
)


class SetPriceRequest(BaseModel):
    """Request to set a price"""

    pair: str
    price: Decimal
    confidence: float = 1.0
    source: str = "manual"
    # #4343: operator-set override lifetime — the price is served ahead of
    # automated feeds until this many seconds pass (default 24 h, max 30 d).
    ttl_seconds: int = 24 * 3600

    @field_validator("confidence")
    @classmethod
    def _confidence_finite_in_unit_interval(cls, v: float) -> float:
        # #2819: NaN/inf/out-of-range confidence must 422 here, not reach
        # the feed and propagate to every price consumer.
        if not math.isfinite(v) or not 0.0 <= v <= 1.0:
            raise ValueError("confidence must be finite and within [0, 1]")
        return v

    @field_validator("ttl_seconds")
    @classmethod
    def _ttl_within_bounds(cls, v: int) -> int:
        if not 60 <= v <= 30 * 24 * 3600:
            raise ValueError("ttl_seconds must be within [60, 2592000]")
        return v


class PriceResponse(BaseModel):
    """Price response"""

    pair: str
    price: Decimal
    source: str
    timestamp: str
    confidence: float


@router.get("/price/{pair}", response_model=PriceResponse, summary="Get price for pair")
async def get_price(request: Request, pair: str) -> dict[str, Any]:
    """Get current price for a trading pair (e.g., ETH/USD)"""
    try:
        oracle = get_oracle_service()
        price = await oracle.get_price(pair)

        if not price:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Price not available for {pair}")

        return price

    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/prices", summary="Get all prices")
async def get_all_prices(request: Request) -> dict[str, Any]:
    """Get all available trading pair prices"""
    try:
        oracle = get_oracle_service()
        prices = await oracle.get_all_prices()

        return {
            "prices": prices,
            "count": len(prices),
            "timestamp": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        }

    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.post("/price", summary="Set price (admin)")
@rate_limit(rate=30, per=60)
async def set_price(request: Request, req: SetPriceRequest, user: AdminDep) -> dict[str, Any]:
    """
    Set a manual price override for a trading pair (admin function).

    The override is served ahead of the automated feeds until
    ``ttl_seconds`` expires (default 24 h) and is persisted across
    restarts — it is not a five-minute cache entry (#4343, #4377).
    """
    try:
        oracle = get_oracle_service()
        result = await oracle.set_price(
            pair=req.pair,
            price=req.price,
            confidence=req.confidence,
            source=req.source,
            ttl_seconds=req.ttl_seconds,
        )

        return {"success": True, **result}

    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/health", summary="Health check")
def oracle_health(request: Request) -> dict[str, Any]:
    """Check oracle service health"""
    return {"status": "healthy", "service": "oracle"}


@router.get("/oracle/health", summary="Oracle health check")
async def health_check(request: Request) -> dict[str, Any]:
    """Check oracle service health"""
    try:
        oracle = get_oracle_service()
        prices = await oracle.get_all_prices()

        return {"status": "healthy", "available_pairs": len(prices), "pairs": list(prices.keys())}
    except _OPS_ERRORS as e:
        return {"status": "unhealthy", "error": str(e)}
