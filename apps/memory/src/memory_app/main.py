"""Entry point for the memory service."""

import asyncio
import importlib.metadata
from datetime import UTC, datetime

from fastapi import FastAPI

from aitbc.middleware import RequestValidationMiddleware, register_request_validation_error_handler
from aitbc.aitbc_logging import configure_logging, get_logger

from .api import _auth_configured, router, validate_auth_settings
from .config import settings

configure_logging(level=settings.log_level, service_name="memory", to_file=True)
logger = get_logger(__name__)

try:
    APP_VERSION = importlib.metadata.version("aitbc")
except importlib.metadata.PackageNotFoundError:
    # src-layout checkout without an installed dist — pinned to the root
    # pyproject version by tests/test_leftovers_4088.py.
    APP_VERSION = "0.30.0"

app = FastAPI(title=settings.service_name, version=APP_VERSION)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)
app.include_router(router, prefix=settings.api_prefix)

# MEMORY-BODY-1 (#1652): the per-blob caps in config bound ``data``, but the
# route's encoded-length check runs only after FastAPI has read and parsed
# the whole request body — an unbounded JSON envelope (huge ``tags``, or a
# chunked body with no Content-Length) is a heap-exhaustion path the blob
# caps do not cover. The shared middleware enforces the cap on the bytes
# actually read and answers 413. Sized to the largest legal store payload
# (base64 inflates ~4/3) plus slack for the owner/tags envelope.
_MAX_REQUEST_BYTES = (settings.memory_max_blob_bytes * 4) // 3 + 1024 * 1024
app.add_middleware(RequestValidationMiddleware, max_request_size=_MAX_REQUEST_BYTES)

_sweep_task: asyncio.Task[None] | None = None


async def _expiry_sweep_loop() -> None:
    """Periodically drop TTL-expired records (#4085).

    Expiry used to be lazy only — an expired blob kept its heap and
    inflated /health until a write needed room or someone asked for the
    cid. The sweep frees them on a timer; a failed pass logs and the
    loop continues (the next write/access still expires lazily).
    """
    from .api import store

    while True:
        await asyncio.sleep(settings.memory_sweep_interval_seconds)
        try:
            store._evict_expired(datetime.now(UTC))
        except (KeyError, RuntimeError, ValueError) as e:
            logger.warning("memory expiry sweep failed: %s", e)


@app.on_event("startup")
async def startup() -> None:
    """Log service start."""
    logger.info("%s starting on %s:%s", settings.service_name, settings.app_host, settings.app_port)
    # #4082/#4083: validate all key material once at boot — a malformed
    # owner map or an unusable shared key refuses to start rather than
    # silently degrading or failing every request.
    try:
        validate_auth_settings()
    except ValueError as e:
        raise RuntimeError(f"invalid memory auth configuration: {e}") from e
    # #3029: surface the auth posture at boot — open mode is a deliberate
    # single-tenant choice, and unconfigured-without-opt-in refuses every
    # authenticated route, which an operator needs to see immediately.
    if not _auth_configured():
        if settings.memory_open_mode:
            logger.warning(
                "MEMORY OPEN MODE ACTIVE — no MEMORY_API_KEY/MEMORY_API_KEY_OWNERS configured; "
                "any caller can store/read/delete under any owner namespace"
            )
        else:
            logger.error(
                "memory auth NOT CONFIGURED and MEMORY_OPEN_MODE unset — /store, /retrieve and DELETE will refuse with 503"
            )
    # #4085: periodic TTL sweep — expired blobs no longer wait for a
    # write or a retrieve to free their heap.
    global _sweep_task
    if settings.memory_sweep_interval_seconds > 0:
        _sweep_task = asyncio.create_task(_expiry_sweep_loop())
        logger.info("memory expiry sweep every %ss", settings.memory_sweep_interval_seconds)


@app.on_event("shutdown")
async def shutdown() -> None:
    """Log service shutdown."""
    if _sweep_task is not None:
        _sweep_task.cancel()
    logger.info("%s shutting down", settings.service_name)


def main() -> None:
    """Run the memory service with uvicorn."""
    import uvicorn

    uvicorn.run("memory_app.main:app", host=settings.app_host, port=settings.app_port, log_level="critical", access_log=False)


if __name__ == "__main__":
    main()
