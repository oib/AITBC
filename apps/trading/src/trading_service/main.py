"""
Trading Service main application.

The route handlers have been split into feature routers under
``trading_service.routers``; this file is now a thin app factory that
wires them together with middleware and lifecycle events.
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.middleware import (
    ErrorHandlerMiddleware,
    PerformanceLoggingMiddleware,
    RequestIDMiddleware,
    RequestValidationMiddleware,
    register_request_validation_error_handler,
)
from aitbc.rate_limiting import RateLimitMiddleware, client_ip_for_rate_limit

from .config import settings
from .dependencies import require_trading_api_key
from .routers import (
    exchange_compat_router,
    inter_chain_router,
    legacy_trading_router,
    offers_router,
    settlement_router,
    subscriptions_router,
    system_router,
    transactions_router,
)
from .services.gossip_client import GossipClient
from .services.lease_tracker import OfferLeaseTracker
from .state import set_gossip_client, set_lease_tracker, shutdown
from .storage import init_db

configure_logging(level="INFO", service_name="trading", to_file=True)
logger = get_logger(__name__)

# redis is an optional dependency (lazy-imported inside the gossip/lease
# services); fold its error base into the ops tuple only when importable.
try:
    from redis.exceptions import RedisError as _RedisError

    _REDIS_ERRORS: tuple[type[BaseException], ...] = (_RedisError,)
except ImportError:
    _REDIS_ERRORS = ()

# Expected failure surface for the startup fallbacks below: optional-dep
# import failures, Redis transport errors, and data-shape errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    *_REDIS_ERRORS,
)


# SECRET-RELOAD-1 (#1776): reload JWT/API-key secrets from env files on SIGHUP.
try:
    from aitbc.auth import install_auth_reload_signal as _install_auth_reload_signal
except ImportError:  # aitbc.auth unavailable in minimal test envs
    _install_auth_reload_signal = None  # type: ignore[assignment]
if _install_auth_reload_signal is not None:
    _install_auth_reload_signal()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifecycle events for the Trading Service."""
    logger.info("Starting Trading Service")
    await init_db()

    # v0.10.1 §B18: Initialize gossip client on startup
    try:
        gossip_client: Any = GossipClient(
            backend=settings.gossip_backend,
            redis_url=settings.gossip_broadcast_url,
        )
        await gossip_client.start()
        set_gossip_client(gossip_client)
        logger.info("Gossip client initialized (backend=%s)", settings.gossip_backend)
    except _OPS_ERRORS as e:
        logger.warning("Failed to initialize gossip client: %s — using fallback", e)

    # v0.10.1 §B19: Initialize lease tracker on startup
    try:
        lease_tracker: Any = OfferLeaseTracker(redis_url=settings.lease_tracker_redis_url)
        await lease_tracker.start()
        set_lease_tracker(lease_tracker)
        logger.info("Offer lease tracker initialized")
    except _OPS_ERRORS as e:
        logger.warning("Failed to initialize lease tracker: %s — using fallback", e)

    yield

    # v0.10.1 §B18/B19: Shutdown gossip client and lease tracker
    await shutdown()
    logger.info("Shutting down Trading Service")


app = FastAPI(
    title="AITBC Trading Service",
    description="Manages trading operations",
    version="0.1.0",
    lifespan=lifespan,
)
# #1676: literal NaN/Infinity JSON must answer a serializable 422, not 500.
register_request_validation_error_handler(app)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(PerformanceLoggingMiddleware)
app.add_middleware(RequestValidationMiddleware, max_request_size=10 * 1024 * 1024)
# #1544: this service had no rate limiting at all — every mutation relied on
# X-Trading-Api-Key alone while endpoints like /v1/exchange/create-payment
# spawn background tasks and /v1/trading/chains/register stores arbitrary
# endpoints later used for outbound RPCs. Scoped to mutating methods so
# explorer/dashboard GET polling is never throttled; probes and metrics are
# exempt. Keyed by client_ip_for_rate_limit (trusted-proxy aware) rather than
# the middleware's raw peer default, which collapses every nginx-proxied
# caller into one 127.0.0.1 bucket.
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
app.add_middleware(
    RateLimitMiddleware,
    rate=settings.rate_limit_requests,
    per=settings.rate_limit_window_seconds,
    key_func=client_ip_for_rate_limit,
    methods=_MUTATING_METHODS,
    exclude_paths=["/health", "/ready", "/live", "/metrics"],
    error_message="Trading rate limit exceeded",
)
app.add_middleware(ErrorHandlerMiddleware)

# Register feature routers in order of route specificity (static paths first).
# System/health endpoints remain public; all other trading routers require the API key.
app.include_router(system_router, dependencies=[])
app.include_router(legacy_trading_router, dependencies=[Depends(require_trading_api_key)])
app.include_router(transactions_router, dependencies=[Depends(require_trading_api_key)])
app.include_router(exchange_compat_router, dependencies=[])
app.include_router(inter_chain_router, dependencies=[Depends(require_trading_api_key)])
app.include_router(offers_router, dependencies=[Depends(require_trading_api_key)])
app.include_router(subscriptions_router, dependencies=[Depends(require_trading_api_key)])
app.include_router(settlement_router, dependencies=[Depends(require_trading_api_key)])


def main() -> None:
    import uvicorn

    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host = os.getenv("TRADING_BIND_HOST", "0.0.0.0")
    port = int(os.getenv("TRADING_BIND_PORT", "8104"))

    # MEM-WS-BOUNDS-1 (#3903): cap websocket message size — uvicorn's
    # 16MiB default lets one peer buffer huge frames per connection.
    uvicorn.run(app, host=host, port=port, log_level="critical", access_log=False, ws_max_size=1024 * 1024, log_config=None)


if __name__ == "__main__":
    main()
