from __future__ import annotations

import time
from typing import Annotated

from aitbc.aitbc_logging import get_logger
from fastapi import APIRouter, Depends, Response, status
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from poolhub.repositories.miner_repository import MinerRepository
from poolhub.settings import settings

from ..deps import db_session_dep, redis_dep
from ..prometheus import miners_online_gauge
from ..schemas import HealthResponse

logger = get_logger(__name__)

# Health probes must degrade to ok=False, never raise: DB driver errors,
# redis driver errors, and transport-level timeouts are the expected surface.
_OPS_ERRORS = (SQLAlchemyError, RedisError, OSError, TimeoutError)

# No prefix here (V23-96).  ``main.py`` includes this router with no prefix of its
# own, and every other service in the repo answers /health at the root — a health
# check is infrastructure, not versioned API surface.  This router carried
# prefix="/v1" while the include added nothing, which is the one combination that
# leaves /health returning 404.
router = APIRouter(tags=["health"])

# #3898: /health is rate-limit exempt, so every probe used to pay an
# O(miners) list_active_miners scan. Cache the last successful count for a
# short window — failures are never cached (a stale "ok" must not mask an
# outage, and the gauge keeps its last real value either way).
_MINERS_ONLINE_TTL_S = 15.0
_miners_online_cache: tuple[float, int] | None = None


@router.get("/health", response_model=HealthResponse, summary="Pool Hub health status")
# /v1/health is the path the deployed service has been answering on; kept working
# so existing probes do not break, but out of the schema so it is not advertised.
@router.get("/v1/health", response_model=HealthResponse, include_in_schema=False)
async def health_endpoint(
    response: Response,
    session: Annotated[AsyncSession, Depends(db_session_dep)],
    redis: Annotated[Redis, Depends(redis_dep)],
) -> HealthResponse:
    db_ok = True
    redis_ok = True
    # #3226: this endpoint is unauthenticated and proxied publicly — driver
    # exceptions carry host/port/database/role names, so the public body gets
    # a short code and the detail goes to the log only.
    db_error: str | None = None
    redis_error: str | None = None

    try:
        await session.execute(text("SELECT 1"))
    except _OPS_ERRORS as exc:
        db_ok = False
        db_error = "db_unreachable"
        logger.warning("health db probe failed: %s", exc)

    try:
        await redis.ping()
    except _OPS_ERRORS as exc:
        redis_ok = False
        redis_error = "redis_unreachable"
        logger.warning("health redis probe failed: %s", exc)

    # This is another query against the same session, so it fails whenever the
    # SELECT 1 above failed.  Guarding it is the whole point: unguarded, the
    # handler raised past the db_error it had just recorded and answered 500 with
    # no body, in exactly the outage this endpoint exists to describe (V23-96).
    miners_online: int | None = None
    miners_error: str | None = None
    global _miners_online_cache
    now = time.monotonic()
    if _miners_online_cache is not None and now - _miners_online_cache[0] < _MINERS_ONLINE_TTL_S:
        miners_online = _miners_online_cache[1]
    else:
        try:
            active_miners = await MinerRepository(session, redis).list_active_miners()
        except _OPS_ERRORS as exc:
            miners_error = "miners_query_failed"
            logger.warning("health miners probe failed: %s", exc)
        else:
            miners_online = len(active_miners)
            _miners_online_cache = (now, miners_online)
            # prometheus Gauge.set() is synchronous
            # Only on success: setting the gauge to 0 on failure is
            # indistinguishable from every miner having left.
            miners_online_gauge.set(miners_online)  # ratchet: unawaited-async

    healthy = db_ok and redis_ok and miners_error is None
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status="ok" if healthy else "degraded",
        db=db_ok,
        redis=redis_ok,
        miners_online=miners_online,
        db_error=db_error,
        redis_error=redis_error,
        miners_error=miners_error,
        # #4419: "configured" means first-time registration is key-gated;
        # "unconfigured" means it 503s — a node that cannot admit miners.
        miner_registration="configured" if settings.miner_registration_key else "unconfigured",
    )
