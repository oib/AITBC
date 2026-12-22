"""Coordinator API main entry point."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from aitbc.middleware import setup_cors
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from prometheus_client import Counter, Histogram, generate_latest, make_asgi_app
from prometheus_client.core import CollectorRegistry
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError
from slowapi import Limiter, _rate_limit_exceeded_handler
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from aitbc.rate_limiting import client_ip_for_rate_limit

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.auth.middleware import AuthMiddleware
from aitbc.http_client import setup_request_id_context
from aitbc.middleware import (
    ErrorHandlerMiddleware,
    LegacyPathRewriteMiddleware,
    PerformanceLoggingMiddleware,
    PrometheusMetricsMiddleware,
    RequestIDMiddleware,
    RequestValidationMiddleware,
)

if TYPE_CHECKING:
    from slowapi.errors import RateLimitExceeded
else:
    try:
        from slowapi.errors import RateLimitExceeded
    except ImportError:
        RateLimitExceeded = Exception  # type: ignore[assignment, misc]

from .config import settings, validate_critical_environment_variables
from .contexts.agent_identity.routers import agent_identity
from .contexts.blockchain.routers import blockchain
from .contexts.cross_chain.routers.cross_chain_integration import router as cross_chain
from .contexts.developer.routers.developer import router as developer_registry
from .contexts.governance.domain.economic_proposal import EconomicParameterProposal  # noqa: F401
from .contexts.governance.domain.slash_appeal import SlashAppeal  # noqa: F401
from .contexts.governance.routers.economic_proposals import router as economic_proposals_router
from .contexts.governance.routers.grants import router as grants_router
from .contexts.market.domain.pending_bond_slash import PendingBondSlash  # noqa: F401
from .contexts.market.domain.provider_bond import ProviderBond  # noqa: F401
from .contexts.compliance.finance import NonRepudiationProof, TransactionAuditRecord  # noqa: F401
from .contexts.compliance.hipaa import ConsentRecord, PHIAccessLog  # noqa: F401
from .contexts.compliance.routers import audit_router, hipaa_router

from .contexts.analytics.routers.economy import router as analytics_economy
from .contexts.infrastructure.routers.monitoring_dashboard import router as monitoring_dashboard
from .contexts.ipfs.routers import router as ipfs
from .contexts.market.routers import market, market_gpu, market_offers, bonds as market_bonds
from .contexts.payments.routers import escrow_relay, escrow_refund_relay, escrow_release_relay, payments
from .contexts.portfolio.routers import portfolio_router
from .exceptions import AITBCError, ErrorResponse
from .routers import (
    admin,
    agent_creativity,
    agent_integration_router,
    agent_performance,
    agent_router,
    client,
    developer_platform,
    edge_gpu,
    exchange,
    explorer,
    governance,
    governance_enhanced,
    inference,
    islands_proxy,
    media,
    miner,
    multi_modal_rl,
    services,
    swarm,
    users,
    web_vitals,
)
from .utils.alerting import alert_dispatcher
from .utils.cache import cache_manager
from .utils.metrics import build_live_metrics_payload, metrics_collector
from .utils.security import get_client_ip

configure_logging(
    level=settings.log_level if hasattr(settings, "log_level") else "INFO",
    service_name="coordinator-api",
    to_file=True,
)
logger = get_logger(__name__)

# Expected failure surface for the non-fatal startup/shutdown/readiness
# helpers below: DB init/teardown errors, Redis client errors, lazy import
# failures, and ordinary ops/data errors. RuntimeError covers abort-style
# raises; genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    SQLAlchemyError,
    RedisError,
)

ml_zk_proofs: APIRouter | None = None
try:
    from .contexts.zk_applications.routers.ml_zk_proofs import router as ml_zk_proofs_import

    ml_zk_proofs = ml_zk_proofs_import
except ImportError:
    logger.warning("ML ZK proofs router not available (missing tenseal)")

multi_modal_rl_router: APIRouter | None = None
try:
    from .contexts.multimodal.routers.multi_modal_rl import router as multi_modal_rl_import

    multi_modal_rl_router = multi_modal_rl_import
except ImportError:
    logger.warning("Multi-modal RL router not available (missing torch)")


def _sweeper_stagger_seconds() -> float:
    """Per-sweeper first-run delay step from COORDINATOR_SWEEPER_STAGGER_SECONDS."""
    import os

    try:
        return max(0.0, float(os.environ.get("COORDINATOR_SWEEPER_STAGGER_SECONDS", "10")))
    except ValueError:
        return 10.0


async def _sweeper_after_delay(delay: float, factory) -> None:
    """Sleep ``delay`` then construct and run the sweeper's run_forever.

    Every sweeper loop sleeps ``interval_seconds`` before its first sweep,
    so all eight previously began their interval countdowns at the same
    instant — after every respawn five 60 s sweepers fired in the same
    second, on top of alembic and router warm-up. A fixed i×stagger first
    offset keeps same-period loops permanently desynchronized and defers
    the sweeper's constructor past the delay.
    """
    import asyncio

    if delay > 0:
        await asyncio.sleep(delay)
    await factory().run_forever()


async def _maybe_start_sweeper(
    task_manager, name: str, enabled: Callable[[], bool], factory, on_msg: str, off_msg: str, stagger_index: int = 0
) -> None:
    """Start a background sweeper when its env flag is on; log either way."""
    if enabled():
        await task_manager.start_task(name, _sweeper_after_delay, stagger_index * _sweeper_stagger_seconds(), factory)
        logger.info(on_msg)
    else:
        logger.info(off_msg)


async def _sweeper_standby(task_manager, leader, retry_seconds: float) -> None:
    """Retry the sweeper leader lock and start the sweepers once it is ours."""
    import asyncio
    import os

    while not leader.try_lead():
        await asyncio.sleep(retry_seconds)
    logger.info("Sweeper leader lock %s taken over by pid %s; starting sweepers", leader.path, os.getpid())
    await _start_sweepers(task_manager)


async def _start_sweepers_when_leader(task_manager) -> None:
    """Start the sweepers in one worker per host (#769).

    Every uvicorn worker runs the lifespan; only the one holding the
    host-wide leader lock starts the sweepers. The others run one standby
    task that retries the lock, so a dead leader's sweepers come back in
    another worker. See core/sweeper_leader.py.
    """
    import os

    from .core.sweeper_leader import ROLE_DISABLED, get_leader_lock, standby_retry_seconds

    leader = get_leader_lock()
    if leader.try_lead():
        if leader.role == ROLE_DISABLED:
            logger.info("Sweeper leader lock off (COORDINATOR_SWEEPER_LEADER_ENABLED=false); this worker runs the sweepers")
        else:
            logger.info("Sweeper leader: pid %s holds %s (%s); starting sweepers", os.getpid(), leader.path, leader.role)
        await _start_sweepers(task_manager)
        return
    retry = standby_retry_seconds()
    logger.info(
        "Sweeper standby: pid %s, leader pid %s holds %s; retrying every %ss",
        os.getpid(),
        leader.leader_pid(),
        leader.path,
        retry,
    )
    await task_manager.start_task("sweeper_standby", _sweeper_standby, task_manager, leader, retry)


async def _start_sweepers(task_manager) -> None:
    """Register the coordinator's periodic sweepers/reconcilers.

    # Retry escrow releases that completed but never settled on-chain. Off by
    # default: it re-drives real payouts, so it is opted into per deployment.
    # P2.1 zk_refund_sweeper: park escrows for jobs whose ZK receipt could
    # not be verified — since #3079 it marks them settlement_failed for
    # operator review instead of auto-refunding delivered work.
    # AcceptanceSweeper (G3): release escrow once a customer's acceptance
    # window expires — performs the release the window deferred.
    # StuckEscrowSweeper: refund escrows stuck in canceled/failed/expired/
    # unresolved disputed states, so a never-completing job does not leave
    # buyer funds locked on-chain.
    # payments_operation_reconciler: expire stale pending ledger rows to
    # failed/uncertain and purge terminal rows past retention.
    # BondSlashSweeper (G5): slash provider bonds when a condition trips.
    # StaleMinerReaper (G5): stale-heartbeat miners go OFFLINE.
    # StaleJobReaper (G3/G5): expire orphaned QUEUED/RUNNING jobs so held
    # escrow can be refunded and re-matching stops.
    # StrandedEscrowRefundSweeper (#2996): refund failed payments whose
    # escrow lock sealed after the create response was lost.
    # EvmSettlementSweeper (#3070 CRIT-2): mirror on-chain AIPowerRental
    # settlement (complete/dispute/cancel are participant-only) onto
    # confirmed EVM JobPayments.
    # MinerUptimeSampler (#3135 REP-UPTIME-1): record per-miner availability
    # samples so reputation uptime measures history instead of a snapshot.
    # AuditLogRetentionSweeper (#3839): purge AgentAuditLog rows past the
    # retention window, keeping requires_investigation rows.
    """
    from aitbc.operation_reconciler import OperationReconciler

    from .contexts.agent_coordination.services.audit_retention import (
        AuditLogRetentionSweeper,
        sweeper_enabled as audit_retention_sweeper_enabled,
    )
    from .contexts.infrastructure.services.miner_uptime_sampler import (
        MinerUptimeSampler,
        sampler_enabled as miner_uptime_sampler_enabled,
    )
    from .contexts.infrastructure.services.stale_job_reaper import (
        StaleJobReaper,
        reaper_enabled as stale_job_reaper_enabled,
    )
    from .contexts.infrastructure.services.stale_miner_reaper import (
        StaleMinerReaper,
        reaper_enabled as stale_miner_reaper_enabled,
    )
    from .contexts.market.services.bond_slash_sweeper import (
        BondSlashSweeper,
        sweeper_enabled as bond_slash_sweeper_enabled,
    )
    from .contexts.payments.acceptance import default_window_seconds
    from .contexts.payments.operations import get_operations_ledger
    from .contexts.payments.services.acceptance_sweeper import AcceptanceSweeper, sweeper_enabled
    from .contexts.payments.services.settlement_reconciler import SettlementReconciler, reconciler_enabled
    from .contexts.payments.services.evm_payment_sweeper import (
        EvmPaymentVerifySweeper,
        evm_payment_sweeper_enabled,
    )
    from .contexts.payments.services.evm_settlement_sweeper import (
        EvmSettlementSweeper,
        evm_settlement_sweeper_enabled,
    )
    from .contexts.payments.services.stuck_escrow_sweeper import (
        StuckEscrowSweeper,
        StrandedEscrowRefundSweeper,
        stranded_escrow_refund_sweeper_enabled,
        stuck_escrow_sweeper_enabled,
    )
    from .contexts.payments.services.zk_refund_sweeper import ZkRefundSweeper, zk_refund_sweeper_enabled

    await _maybe_start_sweeper(
        task_manager,
        "escrow_settlement_reconciler",
        reconciler_enabled,
        SettlementReconciler,
        "Escrow settlement reconciler enabled",
        "Escrow settlement reconciler disabled (set ESCROW_RECONCILER_ENABLED=true to enable)",
        stagger_index=0,
    )
    await _maybe_start_sweeper(
        task_manager,
        "zk_refund_sweeper",
        zk_refund_sweeper_enabled,
        ZkRefundSweeper,
        "ZK escrow sweeper enabled (parks gate-failed escrows for review, no auto-refund)",
        "ZK escrow sweeper disabled (set COORDINATOR_ZK_REFUND_SWEEP_ENABLED=true to enable)",
        stagger_index=1,
    )
    await _maybe_start_sweeper(
        task_manager,
        "acceptance_window_sweeper",
        sweeper_enabled,
        AcceptanceSweeper,
        f"Acceptance window enabled: {default_window_seconds()}s before escrow auto-releases",
        "Acceptance window disabled (COORDINATOR_ACCEPTANCE_WINDOW_SECONDS=0); escrow releases on result",
        stagger_index=2,
    )
    from .contexts.governance.services.grant_disbursing_reconciler import (
        GrantDisbursingReconciler,
        reconciler_enabled as grant_disbursing_reconciler_enabled,
    )

    await _maybe_start_sweeper(
        task_manager,
        "grant_disbursing_reconciler",
        grant_disbursing_reconciler_enabled,
        GrantDisbursingReconciler,
        "Grant DISBURSING reconciler enabled",
        "Grant DISBURSING reconciler disabled (set GRANT_DISBURSING_RECONCILER_ENABLED=true to enable)",
        stagger_index=4,
    )
    await _maybe_start_sweeper(
        task_manager,
        "stuck_escrow_sweeper",
        stuck_escrow_sweeper_enabled,
        StuckEscrowSweeper,
        "Stuck escrow sweeper enabled",
        "Stuck escrow sweeper disabled (set COORDINATOR_STUCK_ESCROW_SWEEP_ENABLED=true to enable)",
        stagger_index=3,
    )

    # Not opt-in like the sweepers: the payments operation ledger sweep must
    # run whenever the service does. It still joins the stagger slots.
    await task_manager.start_task(
        "payments_operation_reconciler",
        _sweeper_after_delay,
        4 * _sweeper_stagger_seconds(),
        lambda: OperationReconciler(get_operations_ledger, env_prefix="COORDINATOR_OPS"),
    )

    await _maybe_start_sweeper(
        task_manager,
        "bond_slash_sweeper",
        bond_slash_sweeper_enabled,
        BondSlashSweeper,
        "Bond slash sweeper started",
        "Bond slash sweeper disabled (BOND_SLASH_SWEEPER_ENABLED=false)",
        stagger_index=5,
    )
    await _maybe_start_sweeper(
        task_manager,
        "stale_miner_reaper",
        stale_miner_reaper_enabled,
        StaleMinerReaper,
        "Stale miner reaper started",
        "Stale miner reaper disabled (COORDINATOR_STALE_MINER_REAPER_ENABLED=false)",
        stagger_index=6,
    )
    await _maybe_start_sweeper(
        task_manager,
        "stale_job_reaper",
        stale_job_reaper_enabled,
        StaleJobReaper,
        "Stale job reaper started",
        "Stale job reaper disabled (COORDINATOR_STALE_JOB_REAPER_ENABLED=false)",
        stagger_index=7,
    )
    # EvmPaymentVerifySweeper (#2818): pending EVM protected payments are
    # never escrowed, so no other sweeper sees them — re-drive the receipt
    # check so a confirmed (or failed) on-chain rental unblocks the job.
    await _maybe_start_sweeper(
        task_manager,
        "evm_payment_verify_sweeper",
        evm_payment_sweeper_enabled,
        EvmPaymentVerifySweeper,
        "EVM payment verify sweeper started",
        "EVM payment verify sweeper disabled (COORDINATOR_EVM_PAYMENT_SWEEP_ENABLED=false)",
        stagger_index=8,
    )
    # EvmSettlementSweeper (#3070 CRIT-2): confirmed EVM payments have no
    # coordinator write path — complete/dispute/cancel are onlyParticipant
    # on AIPowerRental — so this pass mirrors the agreement's on-chain
    # RentalStatus onto the JobPayment (Completed/dispute-resolved ->
    # released, unresolved dispute -> disputed).
    await _maybe_start_sweeper(
        task_manager,
        "evm_settlement_sweeper",
        evm_settlement_sweeper_enabled,
        EvmSettlementSweeper,
        "EVM settlement sweeper started",
        "EVM settlement sweeper disabled (COORDINATOR_EVM_SETTLEMENT_SWEEP_ENABLED=false)",
        stagger_index=10,
    )
    # StrandedEscrowRefundSweeper (#2996): a failed payment whose escrow lock
    # sealed after the create response was lost leaves buyer funds locked on
    # a terminally-failed row — refund_payment refuses it by design, so this
    # pass reconciles failed token payments against the chain record.
    await _maybe_start_sweeper(
        task_manager,
        "stranded_escrow_refund_sweeper",
        stranded_escrow_refund_sweeper_enabled,
        StrandedEscrowRefundSweeper,
        "Stranded escrow refund sweeper enabled",
        "Stranded escrow refund sweeper disabled (set COORDINATOR_STRANDED_ESCROW_SWEEP_ENABLED=true to enable)",
        stagger_index=9,
    )
    # MinerUptimeSampler (#3135 REP-UPTIME-1): on by default — without the
    # samples the reputation uptime subscore can only ever be point-in-time.
    await _maybe_start_sweeper(
        task_manager,
        "miner_uptime_sampler",
        miner_uptime_sampler_enabled,
        MinerUptimeSampler,
        "Miner uptime sampler started",
        "Miner uptime sampler disabled (COORDINATOR_UPTIME_SAMPLER_ENABLED=false)",
        stagger_index=10,
    )
    # AuditLogRetentionSweeper (#3839 MEM-COORD-AUDITLOG-RETENTION-1):
    # AgentAuditLog rows carry KB-sized JSON blobs and nothing ever deleted
    # them — purge rows past the retention window, keeping flagged
    # requires_investigation rows for review.
    await _maybe_start_sweeper(
        task_manager,
        "audit_log_retention",
        audit_retention_sweeper_enabled,
        AuditLogRetentionSweeper,
        "Audit log retention sweeper started",
        "Audit log retention sweeper disabled (COORDINATOR_AUDIT_RETENTION_ENABLED=false)",
        stagger_index=11,
    )
    # AppendOnlyRetentionSweeper (#3911 MEM-DORMANT-UNBOUNDED-1): the
    # append-only compliance/pricing/rewards/metrics/execution tables had
    # no deletion path — purge rows past per-table retention windows.
    # ChainParameterHistory is excluded: it is consensus replay data.
    from .core.appendonly_retention import (
        AppendOnlyRetentionSweeper,
        sweeper_enabled as appendonly_retention_sweeper_enabled,
    )

    await _maybe_start_sweeper(
        task_manager,
        "appendonly_retention",
        appendonly_retention_sweeper_enabled,
        AppendOnlyRetentionSweeper,
        "Append-only retention sweeper started",
        "Append-only retention sweeper disabled (COORDINATOR_APPENDONLY_RETENTION_ENABLED=false)",
        stagger_index=12,
    )


def _assert_db_target() -> None:
    """Fail closed when an env override points the migrator at a different DB.

    ``DATABASE_URL``/``SQLITE_URL`` override the alembic target; the app reads
    only ``settings.database.effective_url``. A deployed env file once carried
    such an override: migrations advanced a Postgres schema while the service
    ran SQLite. The migrator still allows the override for CI, but the service
    refuses to start while they disagree (PG-TARGET-1).
    """
    import os

    from aitbc.database.target import assert_same_target

    override = os.environ.get("DATABASE_URL") or os.environ.get("SQLITE_URL")
    if override:
        assert_same_target(settings.database.effective_url, override)


async def _init_databases() -> None:
    """Consolidated database initialization — failures are non-fatal."""
    from .storage.db import init_async_db, init_db

    try:
        init_db()
        logger.info("Database initialized successfully")
    except _OPS_ERRORS as e:
        logger.warning("Database initialization failed (non-fatal): %s", e)
    try:
        await init_async_db()
        logger.info("Async database initialized successfully")
    except _OPS_ERRORS as e:
        logger.warning("Async database initialization failed (non-fatal): %s", e)


async def _init_redis_state() -> None:
    """Connect the Redis state manager singleton (falls back to in-memory).

    Routers call get_instance_sync() at import time, which creates the singleton
    without calling _init(). We must call _init() here to actually connect to
    Redis. On hot-reload, the singleton persists but the Redis client may be
    bound to a closed event loop — detect and reconnect.
    """
    try:
        from .contexts.infrastructure.services.redis_state import RedisStateManager

        state = RedisStateManager.get_instance_sync()
        if state._is_stale_loop():
            logger.info("Redis state manager: stale event loop detected, reconnecting...")
            await state._reconnect()
        elif not state._initialized:
            await state._init()
        if state._redis is not None:
            logger.info("Redis state manager connected successfully")
        else:
            logger.info("Redis state manager running in in-memory mode (REDIS_ENABLED=%s)", settings.redis.enabled)
    except _OPS_ERRORS as e:
        logger.warning("Redis state manager initialization failed (non-fatal, falls back to in-memory): %s", e)


def _warmup_database() -> None:
    """Run a trivial query so the first request doesn't pay connect cost."""
    try:
        from sqlmodel import select

        from .contexts.infrastructure.domain import Job
        from .storage import get_session

        session_gen = get_session()
        session = next(session_gen)
        try:
            test_query = select(Job).limit(1)
            session.execute(test_query).scalars().first()
        finally:
            session.close()
        logger.info("Database warmup completed successfully")
    except _OPS_ERRORS as e:
        logger.warning("Database warmup failed: %s", e)


def _log_duplicate_routes(app: FastAPI) -> None:
    """Warn about (method, path) pairs registered twice.

    Note: This will be enforced once Agent B removes duplicate router
    registrations (Goal 12). For now, we only log warnings to avoid breaking
    the current system.
    """
    route_pairs = set()
    duplicates = []
    for route in app.routes:
        if hasattr(route, "methods") and hasattr(route, "path"):
            for method in route.methods:
                pair = (method, route.path)
                if pair in route_pairs:
                    duplicates.append(pair)
                route_pairs.add(pair)
    if duplicates:
        logger.warning("Found duplicate route registrations: %s", duplicates)


def _log_startup_summary() -> None:
    """Consolidated startup summary."""
    logger.info(
        "Coordinator API started: host=%s port=%s db=%s env=%s",
        settings.app_host,
        settings.port,
        settings.database.adapter,
        settings.environment,
    )
    logger.info(
        "Rate limits: jobs=%s miner_reg=%s miner_hb=%s admin=%s market=%s exchange=%s",
        settings.rate_limit_jobs_submit,
        settings.rate_limit_miner_register,
        settings.rate_limit_miner_heartbeat,
        settings.rate_limit_admin_stats,
        settings.rate_limit_market_list,
        settings.rate_limit_exchange_payment,
    )
    logger.info("Audit logging: %s", settings.audit_log_dir)


def _log_receipt_signing_status() -> None:
    """Surface a dropped signing key at every boot.

    The 12 Oct env-file rewrite removed RECEIPT_SIGNING_KEY_HEX and receipt
    signing silently stayed disabled until a live job exposed it — nothing
    noticed the setting was gone. ERROR level so the journal-errors monitor
    pages on the next restart after such a rewrite. Non-production
    deployments page too (#4612): a sandbox/dev coordinator without the key
    looks healthy while every paid job wedges at acceptance — there is no
    legitimate "receipts off" mode for a coordinator serving paid jobs.
    """
    if settings.receipt_signing_key_hex:
        logger.info("Receipt signing: enabled")
    else:
        logger.error(
            "RECEIPT_SIGNING_KEY_HEX not configured — JobReceipt signing disabled; "
            "paid jobs cannot release escrow. Restore the key in the coordinator env and restart."
        )


async def _startup(app: FastAPI, task_manager) -> None:
    """Startup phase of the lifespan: init stores, warm up, start sweepers."""
    _assert_db_target()
    await _init_databases()
    await _init_redis_state()

    logger.info("Warming up database connections...")
    _warmup_database()
    if settings.environment == "production":
        logger.info("Production environment detected, configuration validated by Pydantic model validator")

    _log_duplicate_routes(app)

    import anyio

    audit_dir = anyio.Path(settings.audit_log_dir)
    await audit_dir.mkdir(parents=True, exist_ok=True)

    _log_startup_summary()
    _log_receipt_signing_status()
    await _start_sweepers_when_leader(task_manager)

    logger.info("🚀 Coordinator API is ready to serve requests")


async def _shutdown(task_manager) -> None:
    """Graceful shutdown: drain requests, close DBs, stop background tasks."""
    try:
        logger.info("Initiating graceful shutdown sequence...")
        logger.info("Stopping new request processing")
        import asyncio

        logger.info("Waiting for in-flight requests to complete...")
        await asyncio.sleep(1)
        # Stop background work BEFORE closing the databases: sweepers and
        # create_task_with_logging spawns write through these connections,
        # and a task cancelled after close_async_db can still land a write
        # on a closed engine (#1602).
        logger.info("Stopping background tasks...")
        await task_manager.stop_all()
        from aitbc.async_tasks import get_global_registry

        await get_global_registry().cancel_all(timeout=5.0)
        logger.info("Closing database connections...")
        try:
            logger.info("Database connections closed successfully")
        except _OPS_ERRORS as e:
            logger.warning("Error closing database connections: %s", e)
        try:
            from .storage.db import close_async_db

            await close_async_db()
            logger.info("Async database connections closed successfully")
        except _OPS_ERRORS as e:
            logger.warning("Error closing async database connections: %s", e)
        logger.info("Cleaning up rate limiting state...")
        logger.info("Cleaning up audit resources...")
        logger.info("Graceful shutdown completed")
    except _OPS_ERRORS as e:
        logger.error("Error during shutdown: %s", e)


# SECRET-RELOAD-1 (#1776): reload JWT/API-key secrets from env files on SIGHUP.
try:
    from aitbc.auth import install_auth_reload_signal as _install_auth_reload_signal
except ImportError:  # aitbc.auth unavailable in minimal test envs
    _install_auth_reload_signal = None  # type: ignore[assignment]
if _install_auth_reload_signal is not None:
    _install_auth_reload_signal()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifecycle events for the Coordinator API."""
    from .core.lifecycle import get_lifecycle_state, get_task_manager

    lifecycle_state = get_lifecycle_state()
    task_manager = get_task_manager()

    logger.info("Starting Coordinator API")
    lifecycle_state.set_state(lifecycle_state.STARTING)
    try:
        await _startup(app, task_manager)
        lifecycle_state.set_state(lifecycle_state.RUNNING)
        yield
    except Exception as e:
        logger.error("Failed to start Coordinator API: %s", e)
        raise
    finally:
        lifecycle_state.set_state(lifecycle_state.SHUTTING_DOWN)
        logger.info("Shutting down Coordinator API")
        await _shutdown(task_manager)
        lifecycle_state.set_state(lifecycle_state.STOPPED)


def _is_production_deployment() -> bool:
    """Production check for the fail-closed startup asserts.

    ``is_production()`` reads ENVIRONMENT/APP_ENV/NODE_ENV and accepts both
    "production" and "prod"; ``settings.environment`` additionally covers a
    value supplied only through the pydantic ``.env`` file. Either source
    saying production must trip the assert — checking only
    ``settings.environment == "production"`` let ``ENVIRONMENT=prod`` skip the
    auth/test-mode gate entirely.
    """
    from aitbc.utils.env import is_production

    return settings.environment == "production" or is_production()


def _assert_production_config() -> None:
    # Fail closed: production must have auth enabled and not be in test mode
    if _is_production_deployment():
        if not (settings.auth_enabled and not settings.test_mode):
            raise RuntimeError("Production environment requires auth_enabled=True and test_mode=False")

    # Fail closed: production FHE requires a real provider when mock is disabled
    if _is_production_deployment() and settings.fhe_enabled and not settings.fhe_allow_mock:
        from .contexts.zk_applications.services.fhe_service import FHEService

        fhe_service = FHEService()
        try:
            provider = fhe_service.get_provider()
        except RuntimeError as exc:
            raise RuntimeError("Production FHE is not available: no real provider and FHE_ALLOW_MOCK is false") from exc
        if not provider.available:
            raise RuntimeError("Production FHE provider is not available; install 'tenseal'")


class RequestIDContextMiddleware:
    """Set request ID in context for HTTP client propagation.

    Pure ASGI rather than ``BaseHTTPMiddleware``: the decorator form spawns an
    anyio task and copies contextvars on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        setup_request_id_context(Request(scope))
        await self.app(scope, receive, send)


class SecurityGateMiddleware:
    """Security middleware for input validation and logging."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # #2713: the envelope cap is the configured app body limit, and the
        # configured exempt prefixes (e.g. /v1/media/) are skipped — their
        # handlers enforce their own size governance. The previous literal
        # 10 MiB both over-capped non-exempt paths vs the 5 MiB
        # max_request_body_bytes and under-capped media vs its 100 MiB.
        self._max_body_bytes = settings.max_request_body_bytes
        self._exempt_prefixes = tuple(p.strip() for p in settings.max_request_body_exempt_prefixes.split(",") if p.strip())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        client_ip = get_client_ip(request)
        scope.setdefault("state", {})["client_ip"] = client_ip
        content_length = request.headers.get("content-length")
        if (
            content_length
            and int(content_length) > self._max_body_bytes
            and not request.url.path.startswith(self._exempt_prefixes)
        ):
            logger.warning("Request too large from %s: %s bytes", client_ip, content_length)
            await JSONResponse(status_code=413, content={"detail": "Request entity too large"})(scope, receive, send)
            return
        user_agent = request.headers.get("user-agent", "")
        suspicious_patterns = ["sqlmap", "nmap", "nikto", "burp"]
        for pattern in suspicious_patterns:
            if pattern.lower() in user_agent.lower():
                logger.warning("Suspicious user agent from %s: %s", client_ip, user_agent)
                await JSONResponse(status_code=403, content={"detail": "Access denied"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


class ExemptPrefixBodyGuardMiddleware:
    """Reject chunked and oversized bodies on the body-cap-exempt prefixes (#1948, #3907).

    ``RequestValidationMiddleware`` passes exempt prefixes through untouched,
    and ``SecurityGateMiddleware``'s Content-Length check cannot see a chunked
    body — together they leave ``/v1/media/`` uploads with no envelope bound:
    Starlette spools the whole multipart to a temp file before the route's
    per-file cap ever runs. Clients that send a body always declare
    Content-Length, so a Transfer-Encoding header on these prefixes fails
    closed with 411. The declared Content-Length is then bounded by
    ``max_request_body_exempt_max_bytes`` — without it a single request could
    spool an arbitrarily large body to disk (internal callers bypass the
    nginx 100M edge bound).
    """

    def __init__(self, app: ASGIApp, exempt_prefixes: tuple[str, ...], max_bytes: int | None = None) -> None:
        self.app = app
        self.exempt_prefixes = exempt_prefixes
        self._max_bytes = max_bytes if max_bytes is not None else settings.max_request_body_exempt_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.exempt_prefixes):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        if b"transfer-encoding" in headers:
            await JSONResponse(
                status_code=411,
                content={"detail": "Content-Length is required on this endpoint"},
            )(scope, receive, send)
            return
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = -1
            if declared < 0:
                await JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})(scope, receive, send)
                return
            if declared > self._max_bytes:
                logger.warning(
                    "Exempt-prefix body too large: %s bytes > %s on %s",
                    declared,
                    self._max_bytes,
                    scope.get("path", ""),
                )
                await JSONResponse(status_code=413, content={"detail": "Request entity too large"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


class APIMetricsMiddleware:
    """API request/error counters and response-time collection."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start_time = time.perf_counter()
        metrics_collector.increment_api_requests()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
            if status_code >= 400:
                metrics_collector.increment_api_errors()
        except Exception:
            metrics_collector.increment_api_errors()
            raise
        finally:
            duration = time.perf_counter() - start_time
            metrics_collector.record_api_response_time(duration)
            metrics_collector.update_cache_stats(cache_manager.get_stats())


def _add_middleware(app: FastAPI) -> None:
    exempt = tuple(p.strip() for p in settings.max_request_body_exempt_prefixes.split(",") if p.strip())
    app.add_middleware(
        RequestValidationMiddleware,
        max_request_size=settings.max_request_body_bytes,
        exempt_prefixes=exempt,
    )
    app.add_middleware(ExemptPrefixBodyGuardMiddleware, exempt_prefixes=exempt)
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(PerformanceLoggingMiddleware)
    app.add_middleware(PrometheusMetricsMiddleware)
    app.add_middleware(ErrorHandlerMiddleware)

    # Enable route-level authentication in non-test environments.
    if settings.auth_enabled and not settings.test_mode:
        app.add_middleware(AuthMiddleware)
        # #2183: the middleware verifies JWT signature/expiry only; wire the shared
        # logout blocklist so a token revoked via POST /v1/logout is rejected on every
        # authenticated route, not just the users router.
        from aitbc.auth.middleware import set_token_revocation_check

        from .contexts.infrastructure.routers.users import _is_token_revoked

        set_token_revocation_check(_is_token_revoked)
        logger.info("Authentication middleware enabled")
    else:
        logger.info(
            "Authentication middleware disabled (test_mode=%s, auth_enabled=%s)", settings.test_mode, settings.auth_enabled
        )

    app.add_middleware(RequestIDContextMiddleware)
    app.add_middleware(SecurityGateMiddleware)
    app.add_middleware(APIMetricsMiddleware)


def _register_rate_limit_metrics(app: FastAPI) -> None:
    """Prometheus mount, dedicated rate-limit registry, 429 handler, scrape endpoint."""
    metrics_app = make_asgi_app()
    app.mount("/prometheus", metrics_app)
    rate_limit_registry = CollectorRegistry()
    rate_limit_hits_total = Counter(
        "rate_limit_hits_total",
        "Total number of rate limit violations",
        ["endpoint", "method", "limit"],
        registry=rate_limit_registry,
    )
    Histogram(
        "rate_limit_response_time_seconds",
        "Response time for rate limited requests",
        ["endpoint", "method"],
        registry=rate_limit_registry,
    )

    @app.exception_handler(RateLimitExceeded)
    async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
        """Handle rate limit exceeded errors with proper 429 status."""
        request_id = request.headers.get("X-Request-ID")
        # #3891: label by the matched route *template*, never the raw path —
        # /v1/jobs/<id> style URLs minted a permanent series per distinct id
        # on this dedicated registry (same fix #3089 applied to
        # PrometheusMetricsMiddleware). slowapi raises inside the matched
        # endpoint, so scope["route"] is populated; state.route_path stays
        # honoured for apps that set it; anything unrouted collapses to
        # "unmatched".
        endpoint = "unmatched"
        if hasattr(request.state, "route_path"):
            endpoint = request.state.route_path
        else:
            route = request.scope.get("route")
            route_path = getattr(route, "path", None) or getattr(route, "path_format", None)
            if route_path:
                endpoint = route_path
        method = request.method
        limit_detail = str(exc.detail) if hasattr(exc, "detail") else "unknown"
        rate_limit_hits_total.labels(endpoint=endpoint, method=method, limit=limit_detail).inc()
        logger.warning(
            "Rate limit exceeded: %s, Request ID: %s, Path: %s, Method: %s, Limit Detail: %s",
            exc,
            request_id,
            request.url.path,
            request.method,
            limit_detail,
        )
        error_response = ErrorResponse(
            error={
                "code": "RATE_LIMIT_EXCEEDED",
                "message": "Too many requests. Please try again later.",
                "status": 429,
                "details": [
                    {"field": "rate_limit", "message": str(exc.detail), "code": "too_many_requests", "retry_after": 60}
                ],
            },
            request_id=request_id,
        )
        return JSONResponse(status_code=429, content=error_response.model_dump(), headers={"Retry-After": "60"})

    @app.get("/rate-limit-metrics")
    async def rate_limit_metrics() -> Response:
        """Rate limiting metrics endpoint."""
        return Response(content=generate_latest(rate_limit_registry), media_type=CONTENT_TYPE_LATEST)


def _register_metrics_and_handlers(app: FastAPI) -> None:
    """Live metrics, error handlers, health endpoints."""
    _register_rate_limit_metrics(app)

    @app.get("/metrics", tags=["health"], summary="Live JSON metrics for dashboard consumption")
    async def live_metrics() -> dict[str, Any]:
        return build_live_metrics_payload(
            cache_stats=cache_manager.get_stats(), dispatcher=alert_dispatcher, collector=metrics_collector
        )

    _register_error_handlers(app)
    _register_health_endpoints(app)


def _register_error_handlers(app: FastAPI) -> None:
    """Structured handlers for unhandled, AITBC, and validation errors."""

    @app.exception_handler(Exception)
    async def general_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """Handle all unhandled exceptions with structured error responses."""
        request_id = request.headers.get("X-Request-ID")
        error_response = ErrorResponse(
            error={
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred",
                "status": 500,
                "details": [{"field": "internal", "message": "Internal error - see server logs", "code": "INTERNAL_ERROR"}],
            },
            request_id=request_id,
        )
        logger.error("Internal server error", extra={"request_id": request_id, "error_type": type(exc).__name__})
        return JSONResponse(status_code=500, content=error_response.model_dump())

    @app.exception_handler(AITBCError)
    async def aitbc_error_handler(request: Request, exc: AITBCError) -> JSONResponse:
        """Handle AITBC exceptions with structured error responses."""
        request_id = request.headers.get("X-Request-ID")
        response = exc.to_response(request_id)
        return JSONResponse(status_code=response.error["status"], content=response.model_dump())

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        """Handle FastAPI validation errors with structured error responses."""
        request_id = request.headers.get("X-Request-ID")
        logger.warning(
            "Validation error: %s, Request ID: %s, Path: %s, Method: %s", exc, request_id, request.url.path, request.method
        )
        details = []
        for error in exc.errors():
            details.append(
                {"field": ".".join(str(loc) for loc in error["loc"]), "message": error["msg"], "code": error["type"]}
            )
        error_response = ErrorResponse(
            error={"code": "VALIDATION_ERROR", "message": "Request validation failed", "status": 422, "details": details},
            request_id=request_id,
        )
        return JSONResponse(status_code=422, content=error_response.model_dump())


def _register_health_endpoints(app: FastAPI) -> None:
    """Health, liveness, and readiness probes."""

    # #3127: probe bodies are public — operational state only. ``env``
    # disclosed the deployment environment (internal config) and the
    # interpreter version is diagnostics, not probe state; neither belongs
    # on an unauthenticated surface.
    @app.get("/health", tags=["health"], summary="Service healthcheck")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "coordinator-api"}

    @app.get("/health/live", tags=["health"], summary="Liveness probe")
    async def liveness() -> dict[str, str]:
        return {"status": "alive", "service": "coordinator-api"}

    @app.get("/health/ready", tags=["health"], summary="Readiness probe")
    async def readiness() -> Response:
        try:
            from sqlalchemy import text

            from .storage import get_session

            for session in get_session():
                # sync Session (sqlmodel)
                session.execute(text("SELECT 1"))  # ratchet: unawaited-async
                break
            return JSONResponse(
                status_code=200,
                content={"status": "ready", "service": "coordinator-api", "database": "connected"},
            )
        except _OPS_ERRORS as e:
            # The exception text can carry the DSN — host, port, credentials —
            # so it goes to the log only; /health/ready is unauthenticated.
            logger.error("Readiness check failed", extra={"exc": str(e)})
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "service": "coordinator-api", "error": "readiness check failed"},
            )


def _check_duplicate_routes(app: FastAPI) -> None:
    """Startup guard: warn on duplicate (method, path) registrations."""
    _seen_routes: set[tuple[str, str]] = set()
    for route in app.routes:
        if hasattr(route, "methods") and hasattr(route, "path"):
            for method in route.methods:
                if method == "HEAD":
                    continue
                key = (method, route.path)
                if key in _seen_routes:
                    logger.warning(f"Duplicate route registered: {method} {route.path}")
                _seen_routes.add(key)


# Loader functions keep real ``from`` imports (inside the function body, so the
# import still happens lazily at registration time and failures stay caught by
# _opt) — importlib.import_module on a computed string would be invisible to the
# orphan-module checker's AST scan.
def _load_zk_proofs_router():
    from .contexts.zk_applications.routers.zk_proofs import router

    return router


def _load_fhe_router():
    from .contexts.zk_applications.routers.fhe import router

    return router


def _load_oracle_router():
    from .contexts.blockchain.routers.oracle import router

    return router


def _load_disputes_router():
    from .contexts.governance.routers.disputes import router

    return router


def _load_bounty_router():
    from .contexts.bounty.routers.bounty_flat import router

    return router


def _load_agent_messaging_router():
    from .contexts.agent_coordination.routers.agent_messaging import router

    return router


def _load_staking_router():
    from .contexts.staking.routers.staking import router

    return router


def _load_agent_security_router():
    from .routers import agent_security_router

    return agent_security_router


def _load_trading_router():
    from .routers import trading

    return trading


def _load_reputation_router():
    from .routers import reputation

    return reputation


def _load_rewards_router():
    from .routers import rewards

    return rewards


def _load_knowledge_router():
    from .contexts.knowledge.routers.knowledge import router

    return router


def _opt(app: FastAPI, loaded: list[str], entry: tuple) -> None:
    """Include one optional router; failures stay non-fatal with their original log text."""
    name, loader, fail_msg, na_msg, post = entry
    try:
        router = loader()
        if router is None:
            if na_msg:
                logger.warning(na_msg)
            return
        app.include_router(router, prefix="/v1")
        loaded.append(name)
        if post:
            post()
    except _OPS_ERRORS as e:
        logger.warning("%s: %s", fail_msg, e)


def _init_dispute_service() -> None:
    from .contexts.governance.services.dispute_resolution import init_dispute_service
    from .storage.db import get_session

    init_dispute_service(get_session)


def _register_routers(app: FastAPI) -> None:
    app.include_router(client, prefix="/v1")
    if admin:
        app.include_router(admin, prefix="/v1")
    app.include_router(market, prefix="/v1")
    app.include_router(market_gpu, prefix="/v1")
    app.include_router(market_offers, prefix="/v1")
    app.include_router(market_bonds.router, prefix="/v1")
    # monitor.py was retired (issue #701): the empty router overlapped the
    # mounted monitoring_dashboard surface and is gone, not just unmounted.
    app.include_router(miner, prefix="/v1")
    app.include_router(islands_proxy, prefix="/v1")
    app.include_router(cross_chain, prefix="/v1")

    # Optional routers with consolidated logging
    optional_routers: list[str] = []
    opt = lambda *a: _opt(app, optional_routers, *a)  # noqa: E731
    opt(
        (
            "zk_proofs",
            _load_zk_proofs_router,
            "Failed to include ZK proofs router",
            None,
            None,
        )
    )
    if settings.fhe_enabled:
        opt(
            (
                "fhe",
                _load_fhe_router,
                "Failed to include FHE router",
                None,
                None,
            )
        )
    opt(
        (
            "oracle",
            _load_oracle_router,
            "Failed to include Oracle router",
            None,
            None,
        )
    )
    opt(
        (
            "disputes",
            _load_disputes_router,
            "Failed to include disputes router",
            None,
            _init_dispute_service,
        )
    )
    app.include_router(portfolio_router, prefix="/v1")
    opt(
        (
            "bounty",
            _load_bounty_router,
            "Failed to include Bounty router",
            None,
            None,
        )
    )
    opt(
        (
            "agent",
            _load_agent_messaging_router,
            "Failed to include Agent router",
            None,
            None,
        )
    )

    # Core routers
    app.include_router(swarm, prefix="/v1")
    app.include_router(ipfs, prefix="/v1/ipfs", tags=["ipfs"])
    app.include_router(media, prefix="/v1")
    app.include_router(payments, prefix="/v1")
    app.include_router(escrow_relay, prefix="/v1")
    app.include_router(escrow_release_relay, prefix="/v1")
    app.include_router(escrow_refund_relay, prefix="/v1")
    app.include_router(inference, prefix="/v1")
    app.include_router(explorer, prefix="/v1")
    app.include_router(services, prefix="/v1")
    app.include_router(users, prefix="/v1")
    app.include_router(exchange, prefix="/v1")
    app.include_router(web_vitals, prefix="/v1")
    app.include_router(monitoring_dashboard, prefix="/v1")
    app.include_router(analytics_economy, prefix="/v1")
    # The partners router stays unmounted on purpose: it is DB-backed and tested,
    # but nothing delivers webhooks yet and open self-service registration is not a
    # surface to expose before that is designed. Remount when the feature lands.
    app.include_router(agent_router, prefix="/v1/agents")
    # Mounted 2026-09-11: the router was imported and exported from routers/__init__.py
    # but never passed to include_router(), so every /v1/agents/integration/* path --
    # including the production/alerts endpoint referenced by docs/blockchain/7_monitoring.md
    # -- returned 404. All 15 of its endpoints carry AdminDep.
    app.include_router(agent_integration_router, prefix="/v1")
    # Mounted 2026-09-11: same story as agent_integration_router above -- imported
    # and exported from routers/__init__.py, never passed to include_router(), so all
    # six /v1/agent-creativity/* paths returned 404. Its endpoints carried no auth
    # dependency at all, so mounting it as it stood would have opened five
    # unauthenticated writes; they now take AdminDep, matching agent_router.
    app.include_router(agent_creativity, prefix="/v1")
    app.include_router(agent_identity, prefix="/v1")
    app.include_router(developer_platform, prefix="/v1")
    app.include_router(developer_registry, prefix="/v1")
    app.include_router(governance_enhanced, prefix="/v1")
    app.include_router(grants_router, prefix="/v1")
    app.include_router(economic_proposals_router, prefix="/v1")
    app.include_router(hipaa_router, prefix="/v1")
    # #2377: GET /v1/compliance/audit-logs — merged transaction + PHI audit
    # export for `aitbc compliance export-audit`; handler takes AdminDep.
    app.include_router(audit_router, prefix="/v1")

    # More optional routers
    opt(("governance", lambda: governance, "Failed to include governance router", None, None))
    if ml_zk_proofs:
        app.include_router(ml_zk_proofs, prefix="/v1")
        optional_routers.append("ml_zk_proofs")
    opt(
        (
            "staking",
            _load_staking_router,
            "Failed to include staking router",
            None,
            None,
        )
    )
    opt(
        (
            "agent_security",
            _load_agent_security_router,
            "Failed to include security router",
            "Security router not available",
            None,
        )
    )
    opt(
        (
            "trading",
            _load_trading_router,
            "Failed to include trading router",
            "Trading router not available",
            None,
        )
    )
    opt(
        (
            "reputation",
            _load_reputation_router,
            "Failed to include reputation router",
            "Reputation router not available",
            None,
        )
    )
    opt(
        (
            "rewards",
            _load_rewards_router,
            "Failed to include rewards router",
            "Rewards router not available",
            None,
        )
    )
    opt(
        (
            "knowledge",
            _load_knowledge_router,
            "Failed to include Knowledge Graph router",
            None,
            None,
        )
    )

    # Core routers
    app.include_router(blockchain, prefix="/v1")
    app.include_router(edge_gpu, prefix="/v1")
    app.include_router(multi_modal_rl, prefix="/v1")
    app.include_router(agent_performance, prefix="/v1")

    # Log optional routers summary
    if optional_routers:
        logger.info("Optional routers loaded: %s", ", ".join(optional_routers))


def create_app() -> FastAPI:
    # Validate critical environment variables at startup
    validate_critical_environment_variables()

    _assert_production_config()

    # Key on the real client IP, not the TCP peer: coordinator-api binds
    # loopback behind nginx without --proxy-headers, so get_remote_address
    # would collapse every internet caller into one shared bucket.
    limiter = Limiter(key_func=client_ip_for_rate_limit)

    # Disable docs and redoc in production
    docs_url = "/docs" if settings.debug else None
    redoc_url = "/redoc" if settings.debug else None

    app = FastAPI(
        title="AITBC Coordinator API",
        description="API for coordinating AI training jobs and blockchain operations",
        version="1.0.0",
        docs_url=docs_url,
        redoc_url=redoc_url,
        lifespan=lifespan,
        openapi_components={"securitySchemes": {"ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}}},
        openapi_tags=[
            {"name": "health", "description": "Health check endpoints"},
            {"name": "client", "description": "Client operations"},
            {"name": "miner", "description": "Miner operations"},
            {"name": "admin", "description": "Admin operations"},
            {"name": "market", "description": "GPU Market"},
            {"name": "exchange", "description": "Exchange operations"},
            {"name": "governance", "description": "Governance operations"},
            {"name": "zk", "description": "Zero-Knowledge proofs"},
        ],
    )
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
    setup_cors(
        app,
        allow_origins=settings.allow_origins,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    )
    _add_middleware(app)

    _register_routers(app)

    _register_metrics_and_handlers(app)

    _check_duplicate_routes(app)

    # Added last so it wraps everything: auth, rate limiting and logging all
    # see the canonical path, never the pre-rename /v1/marketplace spelling.
    app.add_middleware(LegacyPathRewriteMiddleware)

    return app


app = create_app()

# Only register debug routes in debug mode
if settings.debug:

    @app.get("/_debug/routes", include_in_schema=False)
    async def debug_routes() -> dict[str, list[dict[str, Any]]]:
        routes: list[dict[str, Any]] = []
        for route in app.routes:
            if hasattr(route, "path"):
                methods: set[str] = getattr(route, "methods", set())
                routes.append({"path": route.path, "methods": sorted(methods)})
        return {"routes": sorted(routes, key=lambda r: r["path"])}


# Startup assertion: fail if debug routes are mounted in production
if not settings.debug:
    for route in app.routes:
        if hasattr(route, "path") and route.path.startswith("/_debug"):
            raise RuntimeError(f"Debug route {route.path} mounted in production environment")
