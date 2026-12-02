"\nRouter to create market offers from registered miners\n"

from typing import Annotated, Any

from aitbc_shared import MarketOffer
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import rate_limit

from ....auth import AdminDep
from ....contexts.infrastructure.domain import Miner
from ....schemas import MarketOfferView
from ....storage import get_session
from decimal import Decimal

logger = get_logger(__name__)
router = APIRouter(tags=["market-offers"])

# Miners are walked in keyset batches so a large fleet does not load every
# ONLINE row into memory in one query (#3840 MEM-COORD-SQL-ALL-1).
_SYNC_OFFERS_BATCH_SIZE = 500


@router.post("/market/sync-offers", summary="Create offers from registered miners")
@rate_limit(rate=30, per=60)
def sync_offers(
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
    *,
    request: Request,
) -> dict[str, Any]:
    """Create market offers from all registered miners"""
    created_offers = []
    offer_objects = []
    last_id = ""
    while True:
        miners = (
            session.execute(
                select(Miner)
                .where(Miner.status == "ONLINE", Miner.id > last_id)
                .order_by(Miner.id)
                .limit(_SYNC_OFFERS_BATCH_SIZE)
            )
            .scalars()
            .all()
        )
        if not miners:
            break
        last_id = miners[-1].id
        for miner in miners:
            existing = session.execute(select(MarketOffer).where(MarketOffer.provider == miner.id)).scalars().first()
            if not existing:
                capabilities = miner.capabilities or {}
                offer = MarketOffer(
                    provider=miner.id,
                    provider_kind=miner.provider_kind or "compute_gpu",
                    capacity=miner.concurrency or 1,
                    price=capabilities.get("pricing_per_hour", Decimal("0.5")),
                    gpu_model=capabilities.get("gpu", None),
                    gpu_memory_gb=capabilities.get("gpu_memory_gb", None),
                    gpu_count=capabilities.get("gpu_count", 1),
                    cuda_version=capabilities.get("cuda_version", None),
                    price_per_hour=capabilities.get("pricing_per_hour", Decimal("0.5")),
                    region=miner.region or None,
                    attributes={"supported_models": capabilities.get("supported_models", [])},
                )
                session.add(offer)
                offer_objects.append(offer)
    session.commit()
    for offer in offer_objects:
        created_offers.append(offer.id)
    return {"status": "ok", "created_offers": len(created_offers), "offer_ids": created_offers}


@router.get("/market/miner-offers", summary="List all miner offers", response_model=list[MarketOfferView])
def list_miner_offers(
    session: Annotated[Session, Depends(get_session)],
    limit: int = Query(default=100, ge=1, le=500),
) -> list[MarketOfferView]:
    """List all offers created from miners"""
    offers = session.execute(select(MarketOffer).limit(limit)).scalars().all()
    filtered_offers = [offer for offer in offers if offer.provider.startswith("miner_")]
    result = []
    for offer in filtered_offers:
        miner = session.get(Miner, offer.provider)
        attrs = offer.attributes or {}
        offer_view = MarketOfferView(
            id=offer.id,
            provider=offer.provider,
            provider_kind=offer.provider_kind or "compute_gpu",
            provider_id=offer.provider,
            provider_name=f"Miner {offer.provider}" if miner else "Unknown Miner",
            capacity=offer.capacity,
            price=offer.price,
            gpu_model=attrs.get("gpu_model", "Unknown"),
            gpu_memory_gb=attrs.get("gpu_memory_gb", 0),
            cuda_version=attrs.get("cuda_version", "Unknown"),
            supported_models=attrs.get("supported_models", []),
            region=attrs.get("region", "unknown"),
            status=offer.status,
            created_at=offer.created_at,
            sla=offer.sla or "",
        )
        result.append(offer_view)
    return result


@router.get("/offers", summary="List all market offers (Fixed)")
def list_all_offers(
    session: Annotated[Session, Depends(get_session)],
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List all market offers - Fixed version to avoid AttributeError"""
    try:
        from sqlmodel import select

        offers = session.execute(select(MarketOffer).limit(limit)).scalars().all()
        result = []
        for offer in offers:
            attrs = offer.attributes or {}
            offer_data = {
                "id": offer.id,
                "provider": offer.provider,
                "capacity": offer.capacity,
                "price": offer.price,
                "status": offer.status,
                "created_at": offer.created_at.isoformat(),
                "gpu_model": attrs.get("gpu_model", "Unknown"),
                "gpu_memory_gb": attrs.get("gpu_memory_gb", 0),
                "cuda_version": attrs.get("cuda_version", "Unknown"),
                "supported_models": attrs.get("supported_models", []),
                "region": attrs.get("region", "unknown"),
            }
            result.append(offer_data)
        return result
    except Exception as e:
        logger.error("Error listing offers: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
