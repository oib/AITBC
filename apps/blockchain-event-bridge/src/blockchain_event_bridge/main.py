"""Main FastAPI application for blockchain event bridge."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from prometheus_client import make_asgi_app

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.health_checks import create_simple_health_response
from aitbc.middleware import register_request_validation_error_handler

configure_logging(level="INFO", service_name="blockchain-event-bridge", to_file=True)

from .bridge import BlockchainEventBridge
from .config import settings

logger = get_logger(__name__)
bridge_instance: BlockchainEventBridge | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifespan context manager for startup/shutdown."""
    global bridge_instance
    logger.info("Starting %s...", settings.app_name)
    bridge_instance = BlockchainEventBridge(settings)
    await bridge_instance.start()
    logger.info("%s started successfully", settings.app_name)
    yield
    logger.info("Shutting down %s...", settings.app_name)
    if bridge_instance:
        await bridge_instance.stop()
    logger.info("%s shut down successfully", settings.app_name)


app = FastAPI(
    title=settings.app_name,
    description="Bridge between AITBC blockchain events and agent triggers",
    version="0.1.0",
    lifespan=lifespan,
)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)
metrics_app = make_asgi_app()
app.mount("/metrics", metrics_app)


@app.get("/health")
def health_check() -> dict[str, object]:
    """Health check endpoint.

    Reports unhealthy when a subscriber task has ended or the block-event
    stream has gone stale (#3750) — ``bridge_running`` alone hid a ~2h
    outage on hub.
    """
    if bridge_instance is None:
        return {"status": "unhealthy", "service": "blockchain-event-bridge", "bridge_running": False}
    details = bridge_instance.health_details()
    healthy = bool(details.pop("healthy"))
    return create_simple_health_response(
        "blockchain-event-bridge",
        status="healthy" if healthy else "unhealthy",
        **details,
    )


@app.get("/")
def root() -> dict[str, object]:
    """Root endpoint."""
    return {"service": settings.app_name, "version": "0.1.0", "status": "running"}
