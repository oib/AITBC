"""Economy analytics routes — HUB2-ECON-1 (#3136)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlmodel import Session

from aitbc.rate_limiting import rate_limit

from ....storage import get_session
from ..services.economy import EconomyAnalyticsService

router = APIRouter(tags=["analytics"])


@router.get("/analytics/economy/summary", summary="Compute economy summary (actuals vs reference)")
@rate_limit(rate=100, per=60)
def economy_summary(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    days: int | None = Query(default=None, ge=1, le=3650, description="Restrict flow metrics to the last N days"),
) -> dict[str, Any]:
    """Return compute-economy figures.

    ``actuals`` contains only SQL aggregates over coordinator-api tables.
    ``reference`` carries simulated snapshots and chain-level metrics this
    service cannot measure — the two are never blended.
    """
    return EconomyAnalyticsService(session).summary(days=days)
