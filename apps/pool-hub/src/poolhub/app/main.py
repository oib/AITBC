from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.database.readiness import wait_for_database_ready_async
from aitbc.middleware import RequestValidationMiddleware, register_request_validation_error_handler
from aitbc.rate_limiting import RateLimitMiddleware, client_ip_for_rate_limit

from ..database import close_engine, create_engine, get_engine, get_lock_engine, get_session_factory
from ..redis_cache import close_redis, create_redis
from ..services.reward_gate import reward_enablement_blockers
from ..services.reward_scheduler import RewardDistributionScheduler, build_reward_client
from ..services.sla_collector import SLACollectorScheduler
from ..settings import settings
from .routers import health_router, match_router, metrics_router
from .routers.miners import router as miners_router
from .routers.parameters import router as parameters_router
from .routers.services import router as services_router
from .routers.sla import router as sla_router
from .routers.ui import router as ui_router
from .routers.validation import router as validation_router

configure_logging(level="INFO", service_name="pool-hub", to_file=True)
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    create_engine()
    create_redis()
    # Schema is Alembic's job — do NOT call Base.metadata.create_all here
    # (#3213). Startup create_all built every model table, so a restart ahead
    # of `alembic upgrade head` created alembic-owned tables outside migration
    # tracking: hub and hub1 got a `reward_shares` table the g7h8i9j0k1l2
    # revision then failed to create, wedging both databases at a7f2c9d1e4b6
    # and leaving reward_payouts without its #3058 columns. Migrations run via
    # update.sh/run-migrations.sh before services restart (same idiom as
    # coordinator-api and trading). h8i9j0k1l2m3 moved the last
    # create_all-only table (service_configs) into the migration chain, so
    # alembic now owns the whole schema. Only the optional citext extension
    # stays here — no revision owns it.
    from sqlalchemy import text

    engine = get_engine()
    # #4615: postgresql@<cluster> reports active before accepting connections.
    await wait_for_database_ready_async(engine, service="pool-hub")
    async with engine.begin() as conn:
        # Enable citext extension if available (optional, ignore errors)
        try:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
        except SQLAlchemyError:
            pass  # Extension not available — not required
    logger.info("Database engine ready (schema managed by Alembic)")

    # V23-101: the scheduler was defined with start()/stop() and a loop, and
    # constructed nowhere -- so SLA metrics were only ever collected when someone
    # POSTed /v1/sla/metrics/collect by hand.  The flag defaults off; see
    # settings.py for why it is the operator's decision to make.
    # (#3077 removed the billing scheduler: it POSTed to /api/billing/* routes
    # coordinator-api does not serve, so every event went nowhere.)
    schedulers: list[SLACollectorScheduler] = []
    reward_scheduler: RewardDistributionScheduler | None = None
    if settings.enable_sla_collection:
        sla_scheduler = SLACollectorScheduler(get_session_factory())
        await sla_scheduler.start(settings.sla_collection_interval_seconds)
        schedulers.append(sla_scheduler)

    # #3058: the reward flag is now a real gate, not dead config. The
    # scheduler starts only when the flag is set AND every enablement
    # blocker is clear — a misconfigured flip fails closed with the reasons
    # logged, and the pipeline stays dead.
    if settings.enable_reward_distribution:
        blockers = reward_enablement_blockers(settings)
        if blockers:
            logger.error(
                "Reward distribution REFUSED to start — enablement blockers: %s",
                "; ".join(blockers),
            )
        else:
            reward_scheduler = RewardDistributionScheduler(
                get_session_factory(),
                get_engine(),
                lambda: build_reward_client(settings),
                settings.reward_poll_interval_seconds,
                lock_engine=get_lock_engine(),
            )
            await reward_scheduler.start()
    if not schedulers and reward_scheduler is None:
        logger.info("No background schedulers enabled (POOLHUB_ENABLE_SLA_COLLECTION / POOLHUB_ENABLE_REWARD_DISTRIBUTION)")

    try:
        yield
    finally:
        for scheduler in reversed(schedulers):
            await scheduler.stop()
        if reward_scheduler is not None:
            await reward_scheduler.stop()
        await close_engine()
        await close_redis()


app = FastAPI(**settings.asgi_kwargs(), lifespan=lifespan)

# #1676: literal NaN/Infinity JSON must answer a serializable 422, not 500.
register_request_validation_error_handler(app)

# #1544: pool-hub had no rate limiting at all. Two anonymous write endpoints —
# POST /v1/match and first-time POST /v1/miners/register — accept unauthenticated
# Postgres+Redis writes, so they get a tighter per-IP budget via a second,
# include_paths-scoped limiter stacked on the general mutating-endpoint one.
# Read methods are never counted (miner heartbeats are POSTs but authenticated
# and well under the general budget); health/metrics paths are exempt. Keyed by
# client_ip_for_rate_limit so nginx-proxied callers get per-client buckets
# instead of one shared loopback bucket.
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_EXEMPT_PATHS = ["/health", "/v1/health", "/metrics", "/live", "/ready"]
_ANONYMOUS_WRITE_PATHS = ["/v1/match", "/v1/miners/register"]
app.add_middleware(
    RateLimitMiddleware,
    rate=settings.rate_limit_requests,
    per=settings.rate_limit_window_seconds,
    key_func=client_ip_for_rate_limit,
    methods=_MUTATING_METHODS,
    exclude_paths=_EXEMPT_PATHS,
    error_message="Pool hub rate limit exceeded",
)
app.add_middleware(
    RateLimitMiddleware,
    rate=settings.rate_limit_anonymous_requests,
    per=settings.rate_limit_window_seconds,
    key_func=client_ip_for_rate_limit,
    methods=_MUTATING_METHODS,
    include_paths=_ANONYMOUS_WRITE_PATHS,
    error_message="Pool hub anonymous endpoint rate limit exceeded",
)
# #3908: internal credential APIs had no app-level body envelope — every
# POST body was buffered unbounded. Payloads here are small JSON (match,
# miner register, SLA), so 5MB is generous headroom.
app.add_middleware(RequestValidationMiddleware, max_request_size=5 * 1024 * 1024)

app.include_router(match_router, prefix="/v1")
app.include_router(health_router)
app.include_router(metrics_router)
app.include_router(services_router, prefix="/v1")
app.include_router(miners_router, prefix="/v1")
app.include_router(ui_router)
app.include_router(validation_router, prefix="/v1")
app.include_router(sla_router, prefix="/v1")
app.include_router(parameters_router, prefix="/v1")


def create_app() -> FastAPI:
    return app
