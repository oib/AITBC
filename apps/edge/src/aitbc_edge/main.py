"""Main FastAPI application for Edge API Service"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from aitbc.middleware import RequestValidationMiddleware, register_request_validation_error_handler, setup_cors
from fastapi.responses import JSONResponse

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.health_checks import create_simple_health_response
from aitbc.async_tasks import create_task_with_logging
from aitbc.exceptions import AITBCError
from sqlalchemy.exc import SQLAlchemyError

configure_logging(level="INFO", service_name="edge", to_file=True)

from .clients.blockchain_rpc import BlockchainRPCClient
from .config import advertised_endpoint, settings
from .routers import database_router as database
from .routers import edge_gpu_router as edge_gpu
from .routers import gpu_router as gpu
from .routers import islands_router as islands
from .routers import metrics_router as metrics
from .routers import serve_router as serve
from .services.compute_worker import run_compute_worker
from .storage import init_db

logger = get_logger(__name__)

# Expected operational failure surface across heartbeat (aitbc HTTP client),
# edge registration (httpx RPC client), and the readiness DB probe.
_OPS_ERRORS = (
    AITBCError,
    httpx.HTTPError,
    SQLAlchemyError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)


async def _register_edge_node_on_blockchain() -> None:
    """Register this edge node on the blockchain on startup (v0.6.6).

    Retries with backoff because the blockchain node may still be starting
    when the edge service comes up (systemd starts both in parallel).
    The /rpc/edge/register endpoint is idempotent (upsert), so retries are safe.
    """
    import socket

    # EDGE-UNREGISTER-1/#3926: the startup upsert flips status back to
    # "active", so a decommissioned edge must not re-announce itself — pair
    # POST /rpc/edge/deregister with this flag (or a stopped/masked unit).
    if os.getenv("EDGE_SKIP_REGISTER", "").strip().lower() in {"1", "true", "yes", "on"}:
        logger.info("EDGE_SKIP_REGISTER set — skipping blockchain edge registration")
        return

    node_id = os.getenv("EDGE_NODE_ID", os.getenv("NODE_ID", f"edge-{socket.gethostname()}"))
    payload = {
        "node_id": node_id,
        # The address OTHER hosts use to reach this node -- deliberately not
        # settings.app_host, which is the local bind and is normally loopback.
        # EDGE_PUBLIC_URL wins when a TLS proxy fronts the service; otherwise
        # EDGE_ADVERTISE_HOST/hostname + app_port (#3733).
        "endpoint": advertised_endpoint(),
        "region": os.getenv("EDGE_REGION", ""),
        "gpu_count": 0,
        "total_vram": 0,
        "capabilities": [],
        "registered_by": os.getenv("WALLET_ADDRESS", "edge-admin"),
    }
    # 5 attempts × 3s = up to 15s of patience for the blockchain node to finish
    # starting. Ceiling: if the blockchain node takes >15s to accept connections,
    # registration fails until next edge restart. Upgrade path: a systemd
    # After=aitbc-blockchain-node.service ordering unit.
    max_attempts = 5
    # BlockchainRPCClient attaches X-API-Key from BLOCKCHAIN_RPC_API_KEY;
    # /rpc/edge/register sits behind the rpc's verify_rpc_api_key, so a bare
    # SharedHttpClient.post gets refused with 403.
    async with BlockchainRPCClient(api_key=settings.blockchain_rpc_api_key) as rpc_client:
        for attempt in range(1, max_attempts + 1):
            try:
                await rpc_client.register_edge(payload, timeout=10.0)
                logger.info("Edge node registered on blockchain: %s", node_id)
                return
            except _OPS_ERRORS as e:
                if attempt < max_attempts:
                    logger.debug("Edge registration attempt %d/%d failed: %s", attempt, max_attempts, e)
                    await asyncio.sleep(3)
                else:
                    logger.warning("Failed to register edge node on blockchain after %d attempts: %s", max_attempts, e)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifespan context manager for startup/shutdown"""
    logger.info("Starting Edge API Service")
    await init_db()
    logger.info("Database initialized")
    # v0.10.2: start background compute worker that executes queued requests
    worker_task = create_task_with_logging(run_compute_worker(), name="edge_compute_worker")
    # v0.6.6: Register edge node on blockchain
    await _register_edge_node_on_blockchain()
    yield
    worker_task.cancel()
    logger.info("Shutting down Edge API Service")


app = FastAPI(
    title="Edge API Service",
    description="REST API for AITBC island and edge operations",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)
setup_cors(app, allow_origins=settings.cors_origins)
# #2778: no body-size cap existed at this layer (the api-gateway caps at
# 10 MB) — RecordMetricsRequest.metrics and SubmitComputeRequest.input_data
# are unbounded dicts persisted verbatim and json.dumps'ed into prompts.
app.add_middleware(RequestValidationMiddleware, max_request_size=10 * 1024 * 1024)


def _payment_policy_state() -> str:
    """#4420: paid-compute admission state for /health, without leaking values.

    ``/v1/serve/requests`` 503s "Edge payment policy is not configured" when
    payment verification is on but either escrow key is unset — surfacing that
    on /health lets monitoring alert before customers hit it. The provider
    wallet is a payment destination and never leaves the service.
    """
    if not settings.require_payment_verification:
        return "disabled"
    if settings.edge_escrow_provider_wallet and settings.edge_min_escrow_ait is not None:
        return "configured"
    return "unconfigured"


@app.get("/health")
def health_check() -> dict[str, str]:
    """Health check endpoint"""
    return create_simple_health_response("edge-api", version="0.1.0", payment_policy=_payment_policy_state())


@app.get("/ready", response_model=None)
async def readiness_check() -> dict[str, str] | JSONResponse:
    """Readiness check - verifies the service database answers a query.

    Every router this app serves reads through ``get_session``; a dead
    database means every one of them fails, so it is the readiness gate.
    The reason stays in the log: a dependency error can carry a DSN, and
    /ready is unauthenticated.
    """
    try:
        from sqlalchemy import text

        from .storage import get_session

        async with get_session() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ready", "service": "edge-api", "version": "0.1.0"}
    except _OPS_ERRORS:
        logger.exception("Readiness check failed")
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "service": "edge-api", "error": "readiness check failed"},
        )


app.include_router(islands, prefix=f"{settings.api_prefix}/islands", tags=["islands"])
app.include_router(gpu, prefix=f"{settings.api_prefix}/gpu", tags=["gpu"])
app.include_router(edge_gpu, prefix=f"{settings.api_prefix}/edge-gpu", tags=["edge-gpu"])
app.include_router(database, prefix=f"{settings.api_prefix}/database", tags=["database"])
app.include_router(serve, prefix=f"{settings.api_prefix}/serve", tags=["serve"])
app.include_router(metrics, prefix=f"{settings.api_prefix}/metrics", tags=["metrics"])


@app.exception_handler(Exception)
def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Global exception handler"""
    logger.error("Unhandled exception: %s", exc)
    return JSONResponse(
        status_code=500, content={"error": "Internal server error", "detail": "Internal error - see server logs"}
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "aitbc_edge.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=os.getenv("UVICORN_RELOAD", "false").lower() in ("true", "1", "yes"),
        log_level="critical",
        access_log=False,
        log_config=None,
    )
