"""Inter-chain trading endpoints: chain discovery, trade lifecycle, matching."""

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import StrictInt

from ..dependencies import get_chain_discovery, get_inter_chain_service, get_matching_engine
from ..services.chain_discovery import ChainDiscoveryService
from ..services.inter_chain_service import InterChainTradeService
from ..services.matching_engine import MatchingEngine

router = APIRouter(tags=["inter-chain"])

# #1674: money-edge bounds for inter-chain trade creation. ``amount`` is
# integer compute-units (1 AIT = 36,000,000 units per the value model), so
# 1e15 units is ~27 billion AIT — far above any real trade while still
# rejecting fuzzed magnitudes. ``quantity`` counts items; 1e9 is already
# absurd. The price ceiling matches subscriptions._MAX_PRICE_FILTER.
_MAX_INTER_CHAIN_AMOUNT = 10**15
_MAX_INTER_CHAIN_QUANTITY = 10**9
_MAX_INTER_CHAIN_PRICE = Decimal("1000000000000000")


@router.get("/v1/trading/chains")
async def list_chains(
    svc: Annotated[ChainDiscoveryService, Depends(get_chain_discovery)],
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
):
    """List registered chains for inter-chain trading."""
    return await svc.list_chains(status=status, limit=limit)


@router.post("/v1/trading/chains/register")
async def register_chain(
    chain_id: Annotated[str, Body(embed=True)],
    endpoint: Annotated[str, Body(embed=True)],
    svc: Annotated[ChainDiscoveryService, Depends(get_chain_discovery)],
):
    """Register a new chain in the island registry."""
    try:
        return await svc.register_chain(chain_id=chain_id, endpoint=endpoint)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/v1/trading/chains/{chain_id}/health")
async def get_chain_health(
    chain_id: str,
    svc: Annotated[ChainDiscoveryService, Depends(get_chain_discovery)],
):
    """Get health metrics for a specific chain."""
    return await svc.get_chain_health(chain_id)


@router.post("/v1/trading/inter-chain/create")
async def create_inter_chain_trade(
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
    source_chain: Annotated[str, Body(embed=True)],
    dest_chain: Annotated[str, Body(embed=True)],
    sender: Annotated[str, Body(embed=True)],
    recipient: Annotated[str, Body(embed=True)],
    # StrictInt rejects bool/float/str/None coercions that lax ``int`` accepted
    # (True -> 1, 1e18 -> 1000000000000000000) — #1674.
    amount: Annotated[StrictInt, Body(embed=True)],
    offer_id: Annotated[str | None, Body(embed=True)] = None,
    price: Annotated[Decimal, Body(embed=True)] = Decimal("0"),
    quantity: Annotated[StrictInt | None, Body(embed=True)] = None,
):
    """Create a new inter-chain trade."""
    if amount <= 0 or amount > _MAX_INTER_CHAIN_AMOUNT:
        raise HTTPException(
            status_code=400,
            detail=f"Amount must be between 1 and {_MAX_INTER_CHAIN_AMOUNT}",
        )
    # #1608: Decimal("NaN") parses but raises InvalidOperation on compare.
    if not price.is_finite():
        raise HTTPException(status_code=400, detail="Price must be finite")
    if price < 0 or price > _MAX_INTER_CHAIN_PRICE:
        raise HTTPException(status_code=400, detail=f"Price must be between 0 and {_MAX_INTER_CHAIN_PRICE}")
    if quantity is not None and not 1 <= quantity <= _MAX_INTER_CHAIN_QUANTITY:
        raise HTTPException(
            status_code=400,
            detail=f"Quantity must be between 1 and {_MAX_INTER_CHAIN_QUANTITY}",
        )
    return await svc.create_trade(
        source_chain=source_chain,
        dest_chain=dest_chain,
        sender=sender,
        recipient=recipient,
        amount=amount,
        offer_id=offer_id,
        price=price,
        quantity=quantity or 0,
    )


@router.get("/v1/trading/inter-chain")
async def list_inter_chain_trades(
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
    status: str | None = None,
    source_chain: str | None = None,
    dest_chain: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List inter-chain trades with optional filters."""
    return await svc.list_trades(
        status=status,
        source_chain=source_chain,
        dest_chain=dest_chain,
        limit=limit,
        offset=offset,
    )


@router.get("/v1/trading/inter-chain/history")
async def get_inter_chain_trade_history(
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
    source_chain: str | None = None,
    dest_chain: str | None = None,
    limit: int = Query(50, ge=1, le=500),
):
    """Get inter-chain trade history."""
    return await svc.get_trade_history(
        source_chain=source_chain,
        dest_chain=dest_chain,
        limit=limit,
    )


@router.post("/v1/trading/inter-chain/match-all")
async def match_all_pending_trades(
    svc: Annotated[MatchingEngine, Depends(get_matching_engine)],
):
    """Attempt to match all pending inter-chain trades."""
    return await svc.match_all_pending()


@router.get("/v1/trading/inter-chain/{trade_id}")
async def get_inter_chain_trade(
    trade_id: str,
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
):
    """Get inter-chain trade details."""
    trade = await svc.get_trade(trade_id)
    if not trade:
        return JSONResponse(status_code=404, content={"error": "Trade not found"})
    return trade


@router.get("/v1/trading/inter-chain/{trade_id}/status")
async def get_inter_chain_trade_status(
    trade_id: str,
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
):
    """Get inter-chain trade status."""
    status = await svc.get_trade_status(trade_id)
    if not status:
        return JSONResponse(status_code=404, content={"error": "Trade not found"})
    return status


@router.post("/v1/trading/inter-chain/{trade_id}/cancel")
async def cancel_inter_chain_trade(
    trade_id: str,
    svc: Annotated[InterChainTradeService, Depends(get_inter_chain_service)],
):
    """Cancel an inter-chain trade.

    ``pending`` trades always cancel; ``matched`` trades cancel while no
    settlement exists (``settlement_phase == 'none'``, no ``escrow_id``) —
    since #2385 retired settlement no matched trade can acquire one, so
    every matched trade is exitable (#3286). The response carries the
    trade's current status either way.
    """
    trade = await svc.cancel_trade(trade_id)
    if not trade:
        return JSONResponse(status_code=404, content={"error": "Trade not found"})
    if trade.status != "cancelled":
        return JSONResponse(
            status_code=409,
            content={"error": f"Trade cannot be cancelled from status '{trade.status}'", "status": trade.status},
        )
    return {"trade_id": trade.trade_id, "status": trade.status}


@router.post("/v1/trading/inter-chain/{trade_id}/match")
async def match_inter_chain_trade(
    trade_id: str,
    svc: Annotated[MatchingEngine, Depends(get_matching_engine)],
):
    """Attempt to match an inter-chain trade with a counterparty."""
    result = await svc.match_trade(trade_id)
    if not result:
        return JSONResponse(status_code=404, content={"error": "Trade not found"})
    return result
