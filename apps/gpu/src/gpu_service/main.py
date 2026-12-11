"""
GPU Service main application
Manages GPU resource operations
"""

import asyncio
import os
import subprocess

import httpx
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from aitbc.auth import APIKeyAuthenticator  # noqa: E402
from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.health_checks import create_simple_health_response  # noqa: E402
from aitbc.exceptions import AITBCError  # noqa: E402
from aitbc.market import BlockchainRPCClient, OfferFSM, OfferStatus  # noqa: E402
from aitbc.utils.env import subprocess_env  # noqa: E402
from aitbc.middleware import (
    ErrorHandlerMiddleware,
    PerformanceLoggingMiddleware,
    RequestIDMiddleware,
    RequestValidationMiddleware,
    register_request_validation_error_handler,
)

from .config import settings  # noqa: E402
from .domain.gpu_market import BOOKABLE_GPU_STATUSES, GPUArchitecture  # noqa: E402
from .services.edge_gpu_service import EdgeGPUService, JobStateError, probe_cuda_version
from .storage import get_session, init_db

configure_logging(level="INFO", service_name="gpu", to_file=True)
# nvidia-smi probe surface after the FileNotFoundError/TimeoutExpired
# specials: subprocess execution plus output-parsing data-shape errors.
_SMI_ERRORS = (
    OSError,
    subprocess.SubprocessError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    LookupError,
)

# On-chain admission surface: the market RPC client (httpx transport/status,
# aitbc network errors) plus tx data-shape errors.
_RPC_ERRORS = (
    httpx.HTTPError,
    AITBCError,
    SQLAlchemyError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)

logger = get_logger(__name__)

# v0.6.6: Shared blockchain RPC client (chain-aware) and offer FSM
_rpc_client = BlockchainRPCClient(
    rpc_url=settings.blockchain_rpc_url,
    api_key=settings.blockchain_rpc_api_key,
)


def _admission_refusal(exc: Exception) -> tuple[int, Any] | None:
    """Return ``(status, detail)`` when `exc` carries a 4xx HTTP response — the node
    heard the transaction and refused it. 5xx and transport failures
    (connect/timeout, no response) return None so the caller may fall back to
    local storage; an admission refusal must never be masked as a local write
    (GPU-RELAYER-1, #385).
    """
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) is None:
        return None
    if 400 <= response.status_code < 500:
        try:
            detail: Any = response.json()
        except (ValueError, TypeError):
            detail = response.text
        return response.status_code, detail
    return None


# Map GPURegistry status strings to OfferStatus for FSM validation
_GPU_STATUS_TO_OFFER: dict[str, OfferStatus] = {
    "available": OfferStatus.AVAILABLE,
    "booked": OfferStatus.RESERVED,
    "online": OfferStatus.AVAILABLE,
    # AUDIT-EDGE-GPU-DELIST-RESURRECT (#2904): operator/deregister delists
    # get a terminal spelling outside BOOKABLE_GPU_STATUSES so the next
    # heartbeat cannot flip deliberately removed capacity back to
    # bookable. "offline" stays the liveness spelling only.
    "deregistered": OfferStatus.DELISTED,
    "in_use": OfferStatus.IN_USE,
}
_OFFER_TO_GPU_STATUS: dict[OfferStatus, str] = {
    OfferStatus.AVAILABLE: "available",
    OfferStatus.RESERVED: "booked",
    OfferStatus.IN_USE: "in_use",
    OfferStatus.DELISTED: "deregistered",
    OfferStatus.EXPIRED: "deregistered",
}

# Miner/GPU liveness (heartbeat / register / re-register / edge discovery)
# may only mark *uncommitted* GPUs bookable again — see BOOKABLE_GPU_STATUSES
# in domain.gpu_market (#1388).

# GPURegistry.price_per_hour is Numeric(20,8): at most 12 integer digits.
# The offer path stores caller-controlled values, so bound them before the
# local write (#1389).
_MAX_PRICE_PER_HOUR = Decimal("999999999999.99999999")


def _parse_price_per_hour(price_raw: Any) -> Decimal:
    """Validate a caller-supplied ``price_per_hour`` and return it as Decimal.

    Raises ValueError (carrying the 400 detail message) when the value is not
    Decimal-parseable, non-finite, negative, or wider than the
    GPURegistry.price_per_hour Numeric(20,8) column (#1389).
    """
    try:
        price = Decimal(str(price_raw))
    except InvalidOperation as exc:
        raise ValueError(f"invalid price_per_hour: {price_raw!r}") from exc
    if not price.is_finite() or price < 0 or price > _MAX_PRICE_PER_HOUR:
        raise ValueError(f"price_per_hour out of range: {price_raw!r} (expected 0 <= price <= {_MAX_PRICE_PER_HOUR})")
    return price


def _validate_gpu_offer(payload: dict[str, Any]) -> tuple[str, Decimal] | JSONResponse:
    """Validate a gpu_market offer before it writes a GPURegistry row (#1389).

    This path bypasses the OfferFSM validation PUT /v1/gpu/{id} applies. A
    registration is a new listing, so the only legal initial status is
    "available" — anything else ("booked", "bogus", ...) would persist a
    committed or off-vocabulary state no reservation flow produced. The
    signed payload is authoritative for price and status; unsigned outer
    status is ignored. Returns ``(status, price)`` or a 400 ``JSONResponse``.
    """
    offer_status = payload.get("status", "available")
    if offer_status != "available":
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    f"GPU offers must register with status 'available', got {offer_status!r}; "
                    "booked/in_use states are only reachable through the reservation flow"
                )
            },
        )
    if "price_per_hour" not in payload:
        return JSONResponse(
            status_code=400,
            content={"error": "signed payload must carry price_per_hour — the on-chain offer is authoritative"},
        )
    try:
        offer_price = _parse_price_per_hour(payload["price_per_hour"])
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    return offer_status, offer_price


def _validate_gpu_status_transition(current: str, new: str) -> str:
    """Validate a GPU status transition via OfferFSM (v0.6.6).

    Maps GPURegistry status strings to OfferStatus, validates the transition,
    and returns the new GPURegistry status string. Raises ValueError on invalid
    transitions or on status strings outside the OfferFSM map (#3715) — an
    unknown current state must not be treated as AVAILABLE (that let a
    deregistered GPU walk back to booked) and an unknown new status must not
    be stored verbatim. ``offline`` is a local nonterminal liveness state;
    the existing terminal ``deregistered`` state remains terminal.
    """
    if current == "offline" or new == "offline":
        if current == "offline" and new in ("available", "online"):
            return "available"
        if current == "offline" and new == "deregistered":
            return "deregistered"
        if current in BOOKABLE_GPU_STATUSES and new == "offline":
            return "offline"
        raise ValueError(f"Invalid GPU status transition: {current!r} -> {new!r}")
    current_offer = _GPU_STATUS_TO_OFFER.get(current)
    new_offer = _GPU_STATUS_TO_OFFER.get(new)
    if current_offer is None or new_offer is None:
        raise ValueError(f"Unknown GPU status (current={current!r}, new={new!r})")
    fsm = OfferFSM(current_offer)
    fsm.transition(new_offer)
    mapped = _OFFER_TO_GPU_STATUS.get(new_offer, new)
    return mapped


def discover_gpu_specs() -> dict[str, Any]:
    """Auto-discover GPU specifications using nvidia-smi"""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,driver_version,compute_cap,uuid",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env=subprocess_env(),
        )
        if result.returncode != 0:
            logger.warning("nvidia-smi failed: %s", result.stderr)
            return {}
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3 and int(parts[0]) == 0:
                return {
                    "model": parts[1],
                    "memory_gb": int(parts[2]) // 1024,
                    "driver_version": parts[3] if len(parts) > 3 else "",
                    "cuda_version": probe_cuda_version(),
                    "compute_capability": parts[4] if len(parts) > 4 else "",
                    "uuid": parts[5] if len(parts) > 5 else "",
                }
        return {}
    except FileNotFoundError:
        logger.warning("nvidia-smi not found - GPU discovery skipped")
        return {}
    except subprocess.TimeoutExpired:
        logger.warning("nvidia-smi timeout - GPU discovery skipped")
        return {}
    except _SMI_ERRORS as e:
        logger.error("Error running nvidia-smi: %s", e)
        return {}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifecycle events for the GPU Service."""
    logger.info("Starting GPU Service")
    await init_db()
    yield
    from .services.edge_gpu_service import close_redis_client

    await close_redis_client()
    logger.info("Shutting down GPU Service")


app = FastAPI(title="AITBC GPU Service", description="Manages GPU resource operations", version="0.1.0", lifespan=lifespan)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(PerformanceLoggingMiddleware)
app.add_middleware(RequestValidationMiddleware, max_request_size=10 * 1024 * 1024)
app.add_middleware(ErrorHandlerMiddleware)


class HealthResponse(BaseModel):
    """Health check response"""

    status: str
    service: str


@app.get("/health")
def health() -> HealthResponse:
    """Health check endpoint"""
    return HealthResponse(**create_simple_health_response("gpu-service"))


@app.get("/ready")
async def ready() -> dict[str, str]:
    """Readiness check - verifies database connectivity"""
    try:
        async with get_session() as session:
            from sqlalchemy import text

            await session.execute(text("SELECT 1"))
        return {"status": "ready", "service": "gpu-service"}
    except Exception:
        # A failed dependency check carries the DSN -- host, port, user -- and
        # /ready is unauthenticated, so the reason goes to the log, not the caller.
        logger.exception("Readiness check failed")
        return JSONResponse(  # type: ignore[return-value]
            status_code=503,
            content={"status": "not_ready", "service": "gpu-service", "error": "readiness check failed"},
        )


@app.get("/live")
def live() -> dict[str, str]:
    """Liveness check - verifies service is not stuck"""
    return {"status": "alive", "service": "gpu-service"}


@app.get("/v1/gpu/status")
def gpu_status() -> dict[str, str]:
    """Get GPU status"""
    return {"status": "operational", "service": "gpu-service", "message": "GPU service is running"}


require_gpu_api_key = APIKeyAuthenticator(
    expected_key=settings.api_key,
    auth_enabled=settings.auth_enabled,
    success_role="gpu_admin",
)


@app.get("/v1/gpu/discover")
def gpu_discover(
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> dict[str, Any]:
    """Auto-discover GPU specifications using nvidia-smi"""
    return discover_gpu_specs()


async def get_session_dep() -> AsyncIterator[AsyncSession]:
    """Get database session dependency"""
    async with get_session() as session:
        yield session


def get_edge_service(session: Annotated[AsyncSession, Depends(get_session_dep)]) -> EdgeGPUService:
    """Get edge GPU service instance"""
    return EdgeGPUService(session)


@app.get("/v1/gpu/{gpu_id}")
async def get_gpu(
    gpu_id: str,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Get a specific GPU by ID"""
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        result = await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))  # type: ignore[arg-type]
        gpu = result.scalar_one_or_none()
        if not gpu:
            return JSONResponse(status_code=404, content={"error": "GPU not found"})
        return {
            "id": gpu.id,
            "miner_id": gpu.miner_id,
            "model": gpu.model,
            "memory_gb": gpu.memory_gb,
            "cuda_version": gpu.cuda_version,
            "region": gpu.region,
            "price_per_hour": str(gpu.price_per_hour),
            "status": gpu.status,
            "capabilities": gpu.capabilities,
            "average_rating": gpu.average_rating,
            "total_reviews": gpu.total_reviews,
            "created_at": gpu.created_at.isoformat() if gpu.created_at else None,
        }
    except Exception:
        logger.exception("Error getting GPU %s", gpu_id)
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.delete("/v1/gpu/{gpu_id}")
async def delete_gpu(
    gpu_id: str,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Delete a specific GPU by ID"""
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        result = await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))  # type: ignore[arg-type]
        gpu = result.scalar_one_or_none()
        if not gpu:
            return JSONResponse(status_code=404, content={"error": "GPU not found"})
        await session.delete(gpu)
        await session.commit()
        return {"message": f"GPU {gpu_id} deleted successfully"}
    except Exception:
        await session.rollback()
        logger.exception("Error deleting GPU %s", gpu_id)
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.put("/v1/gpu/{gpu_id}")
async def update_gpu(
    gpu_id: str,
    gpu_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Update a specific GPU by ID"""
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        result = await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))  # type: ignore[arg-type]
        gpu = result.scalar_one_or_none()
        if not gpu:
            return JSONResponse(status_code=404, content={"error": "GPU not found"})
        if "price_per_hour" in gpu_data:
            # #1389: same bounds as the offer path — an unvalidated price can
            # exceed Numeric(20,8) or go negative/non-finite.
            try:
                gpu.price_per_hour = _parse_price_per_hour(gpu_data["price_per_hour"])
            except ValueError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
        if "status" in gpu_data:
            # v0.6.6: validate status transition via OfferFSM
            try:
                gpu.status = _validate_gpu_status_transition(gpu.status, gpu_data["status"])
            except ValueError as exc:
                # An illegal transition is a client error, not a 500.
                return JSONResponse(status_code=400, content={"error": str(exc)})
        await session.commit()
        await session.refresh(gpu)
        return {
            "id": gpu.id,
            "price_per_hour": str(gpu.price_per_hour),
            "status": gpu.status,
            "message": f"GPU {gpu_id} updated successfully",
        }
    except Exception:
        await session.rollback()
        logger.exception("Error updating GPU %s", gpu_id)
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.get("/v1/market/edge-gpu/profiles")
async def get_consumer_gpu_profiles(
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
    architecture: GPUArchitecture | None = None,
    edge_optimized: bool | None = None,
    min_memory_gb: int | None = None,
):
    """Get consumer GPU profiles"""
    return await svc.list_profiles(architecture=architecture, edge_optimized=edge_optimized, min_memory_gb=min_memory_gb)


# #3727: edge GPU metrics have a reader (EdgeGPUService.list_metrics /
# EdgeGPUMetrics table) but no writer — create_metric has no caller and no
# route, so this endpoint could only ever answer []. 501 is the honest
# answer until a bounded, authenticated metrics writer exists.
_EDGE_METRICS_NOT_IMPLEMENTED = (
    "Edge GPU metrics collection is not implemented in the GPU service. "
    "No metrics writer exists, so there is no data to return."
)


@app.get("/v1/market/edge-gpu/metrics/{gpu_id}")
async def get_edge_gpu_metrics(
    gpu_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
    limit: int = 100,
):
    """Get edge GPU metrics — not implemented (no writer exists)."""
    raise HTTPException(status_code=501, detail=_EDGE_METRICS_NOT_IMPLEMENTED)


@app.post("/v1/market/edge-gpu/scan/{miner_id}")
async def scan_edge_gpus(
    miner_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Scan and register edge GPUs for a miner"""
    return await svc.discover_and_register_edge_gpus(miner_id)


class OptimizeInferenceRequest(BaseModel):
    model_name: str
    request_data: dict[str, Any]


class QueueJobRequest(BaseModel):
    gpu_id: str
    client_id: str
    priority: int
    payload: dict[str, Any]


@app.post("/v1/market/edge-gpu/optimize/inference/{gpu_id}")
async def optimize_inference(
    gpu_id: str,
    request: OptimizeInferenceRequest,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    # #3082: every neighboring /v1 route gates on the shared GPU API key —
    # this one was the lone unauthenticated mutating surface. Gate it before
    # the placeholder grows real behavior.
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Optimize ML inference request for edge GPU — not implemented.

    #3723: the service method this delegated to always answered
    ``optimized: true`` without doing any optimization. 501 until a real
    optimizer exists.
    """
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.post("/v1/gpu/queue")
async def queue_gpu_job(
    request: QueueJobRequest,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> dict[str, Any]:
    """Enqueue a dynamic-priority GPU job"""
    job = await svc.queue_job(request.gpu_id, request.client_id, request.priority, request.payload)
    return {
        "job_id": job.id,
        "gpu_id": job.gpu_id,
        "client_id": job.client_id,
        "priority": job.priority,
        "status": job.status.value,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


@app.get("/v1/gpu/queue/{gpu_id}")
async def list_gpu_queue(
    gpu_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    status: str | None = None,
    limit: int = 100,
    authenticated: Annotated[dict[str, Any] | None, Depends(require_gpu_api_key)] = None,
) -> dict[str, Any]:
    """List GPU jobs ordered by priority"""
    jobs = await svc.list_queued_jobs(gpu_id, status=status, limit=limit)
    return {
        "gpu_id": gpu_id,
        "jobs": [
            {
                "job_id": j.id,
                "client_id": j.client_id,
                "priority": j.priority,
                "status": j.status.value,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in jobs
        ],
        "total": len(jobs),
    }


@app.post("/v1/gpu/queue/{gpu_id}/next")
async def next_gpu_queue(
    gpu_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> dict[str, Any]:
    """Pop the highest-priority queued job for a GPU"""
    job = await svc.get_next_queued_job(gpu_id)
    if not job:
        return {"gpu_id": gpu_id, "job": None}
    return {
        "gpu_id": gpu_id,
        "job": {
            "job_id": job.id,
            "client_id": job.client_id,
            "priority": job.priority,
            "status": job.status.value,
            "payload": job.payload,
            "started_at": job.started_at.isoformat() if job.started_at else None,
        },
    }


@app.post("/v1/gpu/queue/{job_id}/complete")
async def complete_gpu_queue(
    job_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> dict[str, Any] | tuple[dict[str, Any], int]:
    """Mark a running GPU job as completed"""
    try:
        job = await svc.complete_job(job_id)
    except JobStateError as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job not found"})
    return {
        "job_id": job.id,
        "status": job.status.value,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@app.post("/v1/gpu/queue/{job_id}/fail")
async def fail_gpu_queue(
    job_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> Any:
    """Mark a running GPU job as failed (#3726)."""
    try:
        job = await svc.fail_job(job_id)
    except JobStateError as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job not found"})
    return {
        "job_id": job.id,
        "status": job.status.value,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@app.post("/v1/gpu/queue/{job_id}/cancel")
async def cancel_gpu_queue(
    job_id: str,
    svc: Annotated[EdgeGPUService, Depends(get_edge_service)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
) -> Any:
    """Cancel a queued or running GPU job (#3726)."""
    try:
        job = await svc.cancel_job(job_id)
    except JobStateError as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job not found"})
    return {
        "job_id": job.id,
        "status": job.status.value,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


def _gpu_register_payload(signed_tx: dict[str, Any]) -> tuple[dict[str, Any], str, str] | JSONResponse:
    if signed_tx.get("type") != "GPU_REGISTER":
        return JSONResponse(status_code=400, content={"error": "GPU offer requires a signed GPU_REGISTER transaction"})
    payload = signed_tx.get("payload")
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "signed GPU_REGISTER payload must be an object"})
    gpu_id = payload.get("gpu_id")
    miner_id = payload.get("miner_id")
    if not isinstance(gpu_id, str) or not gpu_id.strip() or not isinstance(miner_id, str) or not miner_id.strip():
        return JSONResponse(status_code=400, content={"error": "signed payload must carry nonempty gpu_id and miner_id"})
    return payload, gpu_id, miner_id


def _existing_offer_refusal(existing_gpu: Any, miner_id: str) -> JSONResponse | None:
    """409 refusal for a gpu_id that already has a mirror row (#3718).

    The offer path upserts keyed on the signed ``gpu_id``, but a re-offer must
    never reset committed capacity — the upsert writes status 'available',
    which would silently un-book an in-flight reservation or resurrect a
    deregistered GPU. Only uncommitted rows (``BOOKABLE_GPU_STATUSES``:
    available/offline/online) may be refreshed. Returns ``None`` when the
    same-owner row is safe to upsert.
    """
    if existing_gpu.miner_id != miner_id:
        return JSONResponse(
            status_code=409,
            content={"error": "gpu_id already registered by a different miner"},
        )
    if existing_gpu.status not in BOOKABLE_GPU_STATUSES:
        return JSONResponse(
            status_code=409,
            content={"error": (f"gpu_id re-offer refused: existing status {existing_gpu.status!r} is committed or terminal")},
        )
    return None


async def _mirror_gpu_offer(
    session: AsyncSession,
    gpu_data: dict[str, Any],
    existing_gpu: Any,
    blockchain_tx_hash: str | None,
) -> dict[str, Any] | JSONResponse:
    """Upsert the local GPURegistry mirror after on-chain admission (#3718).

    ``existing_gpu`` is the row the pre-admission check in
    ``_handle_gpu_offer`` found for the signed ``gpu_id`` (``None`` on a first
    registration). The upsert refreshes only offer-declared fields —
    reputation (``average_rating``/``total_reviews``), ``hardware_uuid`` and
    ``cuda_version`` survive a same-owner re-offer. Committed rows never reach
    here: the caller refuses them before chain submission.

    On commit failure the GPU_REGISTER was already admitted on-chain, so the
    500 must carry ``blockchain_tx_hash`` — the caller needs it to reconcile
    the missing mirror row.
    """
    from .domain.gpu_market import GPURegistry

    if existing_gpu is None:
        session.add(GPURegistry(**gpu_data))
    else:
        for key, value in gpu_data.items():
            if key != "id":
                setattr(existing_gpu, key, value)
        session.add(existing_gpu)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("GPU mirror write failed after on-chain admission (tx %s)", blockchain_tx_hash)
        return JSONResponse(
            status_code=500,
            content={
                "error": "blockchain admitted the offer but the local mirror write failed",
                "blockchain_tx_hash": blockchain_tx_hash,
            },
        )
    response_data: dict[str, Any] = {
        "status": "success",
        "transaction_id": gpu_data["id"],
        "blockchain_registered": blockchain_tx_hash is not None,
    }
    if blockchain_tx_hash:
        response_data["blockchain_tx_hash"] = blockchain_tx_hash
    return response_data


async def _handle_gpu_offer(session: AsyncSession, transaction_data: dict[str, Any]) -> dict[str, Any] | JSONResponse:
    """gpu_market/offer: relay a signed GPU_REGISTER envelope and mirror the
    listing locally (#1389 validation lives in ``_validate_gpu_offer``)."""
    signed_tx = transaction_data.get("tx")
    if not isinstance(signed_tx, dict):
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    "signed transaction required: post {'type': 'gpu_market', 'action': 'offer', "
                    "'tx': <signed GPU_REGISTER envelope>} — the service holds no wallet key and "
                    "cannot rebuild or sign the envelope (GPU-RELAYER-1, #385). Build and sign "
                    "with `aitbc gpu onchain register` on the key-owning host."
                )
            },
        )
    parsed = _gpu_register_payload(signed_tx)
    if isinstance(parsed, JSONResponse):
        return parsed
    payload, gpu_id, miner_id = parsed

    offer_validation = _validate_gpu_offer(payload)
    if isinstance(offer_validation, JSONResponse):
        return offer_validation
    offer_status, offer_price = offer_validation

    # #3718: the mirror row is an upsert keyed on the signed gpu_id, but a
    # re-offer must never reset committed capacity. Refuse BEFORE spending an
    # on-chain GPU_REGISTER when the existing row belongs to a different miner
    # or sits in a committed/terminal status (booked/in_use/deregistered).
    # Only uncommitted rows (BOOKABLE_GPU_STATUSES) may be refreshed.
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    existing_gpu = (await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))).scalars().first()
    if existing_gpu is not None:
        offer_refusal = _existing_offer_refusal(existing_gpu, miner_id)
        if offer_refusal is not None:
            return offer_refusal

    logger.info(
        "Relaying signed GPU_REGISTER for %s from %s",
        gpu_id,
        signed_tx.get("from", ""),
    )
    blockchain_tx_hash = None
    try:
        result = await _rpc_client.submit_transaction(signed_tx)
        blockchain_tx_hash = result.get("transaction_hash")
        if blockchain_tx_hash:
            logger.info("GPU_REGISTER submitted on-chain: %s", blockchain_tx_hash)
    except _RPC_ERRORS as blockchain_error:
        refusal = _admission_refusal(blockchain_error)
        if refusal is not None:
            status_code, detail = refusal
            logger.warning("GPU_REGISTER refused at admission (%s): %s", status_code, detail)
            return JSONResponse(
                status_code=status_code,
                content={"error": "blockchain admission refused the signed transaction", "detail": detail},
            )
        if isinstance(blockchain_error, ValueError):
            # Client-side envelope refusal (e.g. missing chain_id —
            # BlockchainRPCClient.submit_transaction raises before any
            # HTTP call). The envelope can never be submitted as-is, so
            # a local row would only hide the caller's bug: relay it as
            # a 400, never as a transport fallback.
            logger.warning("GPU_REGISTER envelope rejected client-side: %s", blockchain_error)
            return JSONResponse(
                status_code=400,
                content={"error": "signed envelope rejected: " + str(blockchain_error)},
            )
        # AUDIT-EDGE-GPU-OFFER-TRANSPORT-BOOKABLE (#2906): a transport
        # failure means the chain never admitted the GPU_REGISTER — writing
        # a local 'available' row anyway mirrors capacity into edge
        # gpu_listings that paid work can buy against with no on-chain
        # backing. Fail closed: the caller sees the submission failure and
        # no bookable row exists. (If the envelope did land despite the
        # lost response, the safe direction is a missing mirror row, not
        # unbacked bookable capacity.)
        logger.warning("Blockchain submission failed (transport); refusing local mirror: %s", blockchain_error)
        return JSONResponse(
            status_code=503,
            content={"error": "blockchain submission failed; offer not mirrored locally"},
        )
    gpu_data = {
        "id": gpu_id,
        "miner_id": miner_id,
        "model": payload.get("model", "Unknown"),
        "memory_gb": payload.get("memory_gb", 0),
        "price_per_hour": offer_price,
        "status": offer_status,
        "region": payload.get("region", ""),
        "capabilities": payload.get("capabilities", []),
        "chain_id": signed_tx.get("chain_id", settings.default_chain_id),
    }
    return await _mirror_gpu_offer(session, gpu_data, existing_gpu, blockchain_tx_hash)


@app.post("/v1/transactions")
async def submit_transaction(
    transaction_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Submit GPU market transaction to blockchain"""
    transaction_type = transaction_data.get("type")
    action = transaction_data.get("action")
    if transaction_type != "gpu_market":
        return JSONResponse(status_code=400, content={"error": "Invalid transaction type for GPU service"})
    try:
        if action == "offer":
            return await _handle_gpu_offer(session, transaction_data)
        return JSONResponse(
            status_code=400, content={"error": f"Invalid action: {action}. Only 'offer' is currently supported"}
        )
    except Exception:
        await session.rollback()
        logger.exception("Transaction submission error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.get("/v1/transactions")
async def get_transactions(
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
    transaction_type: str | None = None,
    action: str | None = None,
    status: str | None = None,
    island_id: str | None = None,
    limit: int = Query(default=500, ge=1, le=1000),
):
    """Query GPU market transactions.

    This service's transaction table is the GPU offer registry: every row is an
    ``offer``. ``transaction_type`` must be ``gpu_market`` (same contract as
    POST /v1/transactions); ``action`` values other than ``offer`` match nothing.
    ``island_id`` filters on the row's ``miner_id`` — the registry has no separate
    island column. Results are bounded by ``limit`` (max 1000).
    """
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        if transaction_type is not None and transaction_type != "gpu_market":
            return JSONResponse(status_code=400, content={"error": "Invalid transaction type for GPU service"})
        if action is not None and action != "offer":
            return []

        stmt = select(GPURegistry)
        if status:
            stmt = stmt.where(GPURegistry.status == status)
        if island_id:
            stmt = stmt.where(GPURegistry.miner_id == island_id)
        stmt = stmt.order_by(GPURegistry.created_at.desc()).limit(limit)

        result = await session.execute(stmt)
        gpus = result.scalars().all()
        return [
            {
                "id": gpu.id,
                "action": "offer",
                "model": gpu.model,
                "memory_gb": gpu.memory_gb,
                "price_per_hour": str(gpu.price_per_hour),
                "status": gpu.status,
                "region": gpu.region,
                "miner_id": gpu.miner_id,
                "created_at": gpu.created_at.isoformat() if gpu.created_at else None,
            }
            for gpu in gpus
        ]
    except Exception:
        logger.exception("Transaction query error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


async def _find_owned_gpu_row(session: AsyncSession, gpu_id: str, miner_id: str, hardware_uuid: str | None) -> Any:
    """Find the GPURegistry row a registration may update, miner-scoped (#3722).

    ``hardware_uuid`` is canonical per physical GPU and ``id`` is the primary
    key — a match owned by a different miner is a 409 naming the real owner,
    never a silent rewrite. Returns the row, or None when nothing matches.
    """
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    if hardware_uuid:
        result = await session.execute(select(GPURegistry).where(GPURegistry.hardware_uuid == hardware_uuid))
        hw_match = result.scalar_one_or_none()
        if hw_match is not None and hw_match.miner_id != miner_id:
            return JSONResponse(
                status_code=409,
                content={
                    "error": f"hardware_uuid already registered by miner {hw_match.miner_id}",
                    "owner_miner_id": hw_match.miner_id,
                },
            )
        if hw_match is not None:
            return hw_match

    result = await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))
    id_match = result.scalar_one_or_none()
    if id_match is not None and id_match.miner_id != miner_id:
        return JSONResponse(
            status_code=409,
            content={
                "error": f"gpu_id already registered by miner {id_match.miner_id}",
                "owner_miner_id": id_match.miner_id,
            },
        )
    return id_match


@app.post("/v1/gpu/register")
async def register_gpu(
    gpu_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Register a GPU with the service and record on blockchain"""
    from uuid import uuid4

    from .domain.gpu_market import GPURegistry

    try:
        gpu_id = gpu_data.get("gpu_id", f"gpu_{uuid4().hex[:8]}")
        miner_id = gpu_data.get("miner_id", "default_miner")
        specs = gpu_data.get("specs", {})
        # dict.get is sync
        gpu_data.get("registered_by", "0x0000000000000000000000000000000000000000")  # ratchet: unawaited-async
        if not specs:
            logger.info("No specs provided, auto-discovering via nvidia-smi")
            specs = await asyncio.to_thread(discover_gpu_specs)
            if specs:
                logger.info("Auto-discovered GPU specs: %s", specs)
            else:
                logger.warning("GPU auto-discovery failed, using defaults")

        # Use the physical GPU UUID (from nvidia-smi) as the canonical key.
        # This prevents multiple registrations of the same hardware.
        hardware_uuid = specs.get("uuid") or gpu_data.get("hardware_uuid") or specs.get("hardware_uuid")

        match = await _find_owned_gpu_row(session, gpu_id, miner_id, hardware_uuid)
        if isinstance(match, JSONResponse):
            return match
        existing_gpu = match

        if existing_gpu:
            if specs:
                existing_gpu.model = specs.get("model", existing_gpu.model)
                existing_gpu.memory_gb = specs.get("memory_gb", existing_gpu.memory_gb)
                existing_gpu.cuda_version = specs.get("cuda_version", existing_gpu.cuda_version)
                existing_gpu.region = specs.get("region", existing_gpu.region)
                existing_gpu.chain_id = settings.default_chain_id
                existing_gpu.capabilities = specs.get("capabilities", existing_gpu.capabilities)
                if hardware_uuid:
                    existing_gpu.hardware_uuid = hardware_uuid
            # #1388: re-registering must not un-commit a booked/in_use GPU.
            if existing_gpu.status in BOOKABLE_GPU_STATUSES:
                existing_gpu.status = "available"
            gpu_id = existing_gpu.id
            await session.commit()
        else:
            new_gpu = GPURegistry(
                id=gpu_id,
                miner_id=miner_id,
                chain_id=settings.default_chain_id,
                model=specs.get("model", "Unknown"),
                memory_gb=specs.get("memory_gb", 0),
                cuda_version=specs.get("cuda_version", ""),
                region=specs.get("region", ""),
                price_per_hour=Decimal("0"),
                status="available",
                hardware_uuid=hardware_uuid,
                capabilities=specs.get("capabilities", []),
            )
            session.add(new_gpu)
            await session.commit()
        return {"gpu_id": gpu_id, "miner_id": miner_id, "status": "registered"}
    except Exception:
        await session.rollback()
        logger.exception("GPU registration error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.post("/v1/miners/register")
async def register_miner(
    miner_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Register or update a miner"""
    from uuid import uuid4

    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        miner_id = miner_data.get("miner_id", f"miner_{uuid4().hex[:8]}")
        result = await session.execute(select(GPURegistry).where(GPURegistry.miner_id == miner_id))
        existing_gpus = result.scalars().all()
        if existing_gpus:
            for gpu in existing_gpus:
                if gpu.status in BOOKABLE_GPU_STATUSES:
                    gpu.status = "available"
            await session.commit()
        # #3723: no session_token — nothing stores or checks one, so handing
        # one out implied an auth session that does not exist.
        return {"status": "ok", "miner_id": miner_id, "gpu_count": len(existing_gpus)}
    except Exception:
        logger.exception("Miner registration error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.post("/v1/miners/heartbeat")
async def miner_heartbeat(
    heartbeat_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Send miner heartbeat"""
    from sqlalchemy import update

    from .domain.gpu_market import GPURegistry

    try:
        miner_id = heartbeat_data.get("miner_id")
        stmt = (
            update(GPURegistry)
            .where(
                GPURegistry.miner_id == miner_id,  # type: ignore[arg-type]
                GPURegistry.status.in_(BOOKABLE_GPU_STATUSES),  # type: ignore[attr-defined]
            )
            .values(status="available")
        )
        await session.execute(stmt)
        await session.commit()
        return {"status": "ok"}
    except Exception:
        await session.rollback()
        logger.exception("Heartbeat error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.get("/v1/miners/{miner_id}/gpus")
async def get_miner_gpus(
    miner_id: str,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Get GPUs registered by a miner"""
    from sqlalchemy import select

    from .domain.gpu_market import GPURegistry

    try:
        result = await session.execute(select(GPURegistry).where(GPURegistry.miner_id == miner_id))  # type: ignore[arg-type]
        gpus = result.scalars().all()
        return [
            {
                "id": gpu.id,
                "model": gpu.model,
                "memory_gb": gpu.memory_gb,
                "status": gpu.status,
                "price_per_hour": str(gpu.price_per_hour),
                "region": gpu.region,
                "capabilities": gpu.capabilities,
                "cuda_version": gpu.cuda_version,
                "created_at": gpu.created_at.isoformat() if gpu.created_at else None,
            }
            for gpu in gpus
        ]
    except Exception:
        logger.exception("Get miner GPUs error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


# The miner job-dispatch loop is not implemented. These three endpoints read their inputs
# into nothing and discard them; submit_job_result previously answered
# {"status": "ok", "result": "accepted"}, so a miner was told its completed work had been
# accepted while the result was thrown away -- and would reasonably expect payment for it.
# 501 is the honest answer until dispatch exists: the route is defined, the functionality
# is not.
_JOB_DISPATCH_NOT_IMPLEMENTED = (
    "Miner job dispatch is not implemented in the GPU service. This endpoint accepted and "
    "silently discarded its payload. Job assignment, result submission and failure "
    "reporting are handled by the coordinator API."
)


@app.post("/v1/miners/poll")
def poll_jobs(poll_data: dict[str, Any], session: Annotated[AsyncSession, Depends(get_session_dep)]):
    """Poll for next job. Not implemented -- see _JOB_DISPATCH_NOT_IMPLEMENTED."""
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.post("/v1/miners/{job_id}/result")
def submit_job_result(job_id: str, result_data: dict[str, Any], session: Annotated[AsyncSession, Depends(get_session_dep)]):
    """Submit job result. Not implemented -- see _JOB_DISPATCH_NOT_IMPLEMENTED."""
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.post("/v1/miners/{job_id}/fail")
def submit_job_failure(job_id: str, fail_data: dict[str, Any], session: Annotated[AsyncSession, Depends(get_session_dep)]):
    """Submit job failure. Not implemented -- see _JOB_DISPATCH_NOT_IMPLEMENTED."""
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.post("/v1/miners/{miner_id}/earnings")
def get_miner_earnings(miner_id: str, session: Annotated[AsyncSession, Depends(get_session_dep)]):
    """Get miner earnings. Not implemented -- answering zeros would be a lie
    to anything billing on it (GPU-MINER-EARNINGS-ROUTE-RETURNS-ZEROS-1)."""
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.put("/v1/miners/{miner_id}/capabilities")
def update_miner_capabilities(
    miner_id: str,
    capabilities_data: dict[str, Any],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Update miner capabilities — not implemented.

    #3723: this route returned ``ok`` and discarded the payload. There is no
    miner-capabilities store; 501 until one exists.
    """
    raise HTTPException(status_code=501, detail=_JOB_DISPATCH_NOT_IMPLEMENTED)


@app.delete("/v1/miners/{miner_id}")
async def deregister_miner(
    miner_id: str,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    authenticated: Annotated[dict[str, Any], Depends(require_gpu_api_key)],
):
    """Deregister miner"""
    from sqlalchemy import func, select, update

    from .domain.gpu_market import GPURegistry

    try:
        # #3717: deregistration must not silently end live reservations —
        # the OfferFSM forbids RESERVED → DELISTED and the #1388 liveness
        # paths protect committed rows. Refuse while any GPU is booked or
        # in_use; uncommitted rows all go terminal together.
        committed = (
            select(func.count())
            .select_from(GPURegistry)
            .where(
                GPURegistry.miner_id == miner_id,  # type: ignore[arg-type]
                GPURegistry.status.in_(("booked", "in_use")),  # type: ignore[attr-defined]
            )
        )
        committed_count = (await session.execute(committed)).scalar_one()
        if committed_count:
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        f"Miner has {committed_count} committed GPU(s) "
                        "(booked/in_use); release or complete them before deregistering"
                    )
                },
            )
        stmt = (
            update(GPURegistry)
            .where(GPURegistry.miner_id == miner_id)  # type: ignore[arg-type]
            .values(status="deregistered")  # type: ignore[arg-type]
        )
        await session.execute(stmt)
        await session.commit()
        return {"status": "ok", "miner_id": miner_id, "message": "Miner deregistered"}
    except Exception:
        await session.rollback()
        logger.exception("Deregister miner error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


if __name__ == "__main__":
    import os

    import uvicorn

    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host = os.getenv("GPU_BIND_HOST", "0.0.0.0")
    port = int(os.getenv("GPU_BIND_PORT", "8101"))

    uvicorn.run(app, host=host, port=port, log_level="critical", access_log=False, log_config=None)
