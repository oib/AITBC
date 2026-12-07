"""Background compute worker for the Edge API Service.

The worker polls the ``compute_requests`` queue, executes queued requests,
creates ``ComputeResult`` records, and updates request status.  By default it
uses a lightweight stub executor so the end-to-end ``submit -> queue -> result``
flow works without an external inference backend.  A real Ollama executor can
be enabled with ``EDGE_WORKER_EXECUTOR=ollama``.
"""

import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import case, delete, update
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger

from ..config import settings
from ..schemas.serve import ComputeRequest, ComputeResult
from ..storage import get_session

logger = get_logger(__name__)

# Default result cache TTL; mirrors ComputeResult.cache_ttl default.
DEFAULT_CACHE_TTL_SECONDS = 3600

# Non-terminal request states — terminal rows must not be overwritten (#1811 / #1424).
_REQUEST_ACTIVE_STATUSES = ("queued", "running")


def _island_id() -> str:
    """Return a stable island ID for this edge node."""
    return settings.island_id or "default"


def _extract_prompt(input_data: dict[str, Any]) -> str:
    """Extract a text prompt from request input data."""
    if not input_data:
        return ""
    for key in ("prompt", "text", "input", "query"):
        value = input_data.get(key)
        if isinstance(value, str):
            return value
    return json.dumps(input_data)


def _execute_stub(request: ComputeRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """Simulate a compute execution and return deterministic output."""
    output_data = {
        "result": "ok",
        "model": request.model_name,
        "gpu_id": request.gpu_id,
        "input_data": request.input_data,
        "message": f"Simulated execution of {request.model_name} on {request.gpu_id}",
    }
    metrics = {
        "gpu_utilization": 0,
        "memory_used_mb": 0,
        "simulated": True,
    }
    return output_data, metrics


# AUDIT-EDGE-OLLAMA-EXECUTOR-GUARDS (#2905): request.model_name and the
# extracted prompt are buyer-controlled. Ollama auto-pulls unknown models,
# so the model must exist in /api/tags before /api/generate runs, and the
# prompt is char-capped — the same guards the miner executor applies
# (agent_task_executor._ollama_model_available / _OLLAMA_MAX_PROMPT_CHARS).
_OLLAMA_MAX_PROMPT_CHARS = int(os.environ.get("EDGE_OLLAMA_MAX_PROMPT_CHARS", "32000"))


async def _ollama_model_available(client: httpx.AsyncClient, model: str) -> bool:
    """True when *model* (or its ``:latest`` alias) is present in /api/tags.

    Fails closed: a tags-probe error raises rather than letting an
    unverifiable model reach /api/generate (auto-pull pins disk/GPU).
    """
    resp = await client.get(f"{settings.ollama_url}/api/tags")
    resp.raise_for_status()
    names = {str(m.get("name") or "") for m in resp.json().get("models", []) if isinstance(m, dict)}
    return model in names or f"{model}:latest" in names


async def _execute_ollama(request: ComputeRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """Execute a request against a local Ollama instance."""
    prompt = _extract_prompt(request.input_data)
    if len(prompt) > _OLLAMA_MAX_PROMPT_CHARS:
        raise ValueError(f"ollama prompt is {len(prompt)} chars, over the {_OLLAMA_MAX_PROMPT_CHARS} cap")
    async with httpx.AsyncClient(timeout=180.0) as client:
        if not await _ollama_model_available(client, request.model_name):
            raise ValueError(f"ollama model {request.model_name!r} is not installed on this node")
        payload = {
            "model": request.model_name,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.7, "num_predict": 128},
        }
        resp = await client.post(f"{settings.ollama_url}/api/generate", json=payload)
        resp.raise_for_status()
        data = resp.json()

    output_data = {
        "response": data.get("response", ""),
        "model": request.model_name,
        "done": data.get("done", False),
    }
    metrics = {
        "prompt_eval_count": data.get("prompt_eval_count", 0),
        "eval_count": data.get("eval_count", 0),
        "total_duration_ns": data.get("total_duration", 0),
    }
    return output_data, metrics


async def _execute_request(
    request: ComputeRequest,
) -> tuple[dict[str, Any], dict[str, Any], float, bool, str | None]:
    """Run a single compute request and return output/metrics/status."""
    start = time.time()
    try:
        executor = settings.edge_worker_executor.lower()
        if executor == "ollama":
            output_data, metrics = await _execute_ollama(request)
        else:
            if executor != "stub":
                logger.warning("Unknown edge worker executor %r, using stub", executor)
            output_data, metrics = _execute_stub(request)

        execution_time = time.time() - start
        metrics["execution_time_seconds"] = round(execution_time, 4)
        return output_data, metrics, execution_time, True, None
    except Exception as exc:
        execution_time = time.time() - start
        error = str(exc)
        output_data = {"error": error}
        metrics = {"execution_time_seconds": round(execution_time, 4)}
        logger.exception("Compute request %s execution failed", request.request_id)
        return output_data, metrics, execution_time, False, error


async def _mark_request_status(
    request_id: str,
    status: str,
    started_at: datetime | None = None,
    error: str | None = None,
    from_statuses: tuple[str, ...] = _REQUEST_ACTIVE_STATUSES,
) -> bool:
    """Conditionally update the status of a compute request (#1811 CAS).

    ``from_statuses`` is the set of states the row must currently be in for
    the write to land — the terminal markers keep the active pair, while the
    worker's queued->running claim passes ``("queued",)`` so a row already
    claimed or cancelled loses (#4403).
    """
    values: dict[str, Any] = {"status": status, "updated_at": datetime.now(UTC)}
    if started_at is not None:
        values["started_at"] = started_at
    if error is not None:
        values["error"] = error

    async with get_session() as session:
        stmt = (
            update(ComputeRequest)
            .where(
                col(ComputeRequest.request_id) == request_id,
                col(ComputeRequest.status).in_(from_statuses),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        result = await session.execute(stmt)
        await session.commit()
        if getattr(result, "rowcount", 0) != 1:
            existing = await session.execute(select(ComputeRequest).where(col(ComputeRequest.request_id) == request_id))
            row = existing.scalar_one_or_none()
            if row is None:
                logger.warning("Request %s not found while updating status", request_id)
            else:
                logger.info(
                    "Skipped stale compute request status update for %s (current=%s, attempted=%s)",
                    request_id,
                    row.status,
                    status,
                )
            return False
        return True


async def _execute_and_store(request_id: str) -> None:
    """Execute a queued request and persist the result."""
    # #4403: claim with the same conditional UPDATE the #1811 terminal
    # markers use, restricted to "queued" — a cancel (or a second worker)
    # committed between the queue poll and now wins, and this call stops
    # instead of overwriting the terminal state and running anyway.
    if not await _mark_request_status(request_id, "running", started_at=datetime.now(UTC), from_statuses=("queued",)):
        return

    async with get_session() as session:
        result = await session.execute(select(ComputeRequest).where(ComputeRequest.request_id == request_id))
        request = result.scalar_one_or_none()
        if request is None:
            logger.warning("Request %s not found after claim", request_id)
            return

        output_data, metrics, _execution_time, success, error = await _execute_request(request)

        # A cancel may have landed while the request executed: cancel_compute_
        # request commits "cancelled" from another session. The terminal write
        # is itself conditional (#4403) — status='running' in the WHERE means a
        # cancel committed before this UPDATE keeps its state. The
        # ComputeResult is still stored — get_compute_result does not consult
        # request status.
        now = datetime.now(UTC)
        result_status = "completed" if success else "failed"
        status_update = await session.execute(
            update(ComputeRequest)
            .where(
                col(ComputeRequest.request_id) == request_id,
                col(ComputeRequest.status) == "running",
            )
            .values(
                status=result_status,
                completed_at=now,
                updated_at=now,
                error=None if success else error,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(status_update, "rowcount", 0) != 1:
            logger.info(
                "Compute request %s finished but was cancelled meanwhile; keeping that status",
                request_id,
            )

        compute_result = ComputeResult(
            result_id=f"res_{uuid4().hex[:8]}",
            request_id=request_id,
            island_id=_island_id(),
            gpu_id=request.gpu_id,
            result={"output": output_data, "status": result_status},
            output_data=output_data,
            metrics=metrics,
            status=result_status,
            extra_data={"executor": settings.edge_worker_executor},
            created_at=now,
            expires_at=now + timedelta(seconds=DEFAULT_CACHE_TTL_SECONDS),
        )
        session.add(compute_result)
        await session.commit()

    logger.info(
        "Compute request %s finished with status %s (executor=%s)",
        request_id,
        result_status,
        settings.edge_worker_executor,
    )


# #3735: priority is a real scheduling input. Rows predating validation (or
# written by older versions) rank below every known level.
_PRIORITY_ORDER = case(
    (col(ComputeRequest.priority) == "urgent", 0),
    (col(ComputeRequest.priority) == "high", 1),
    (col(ComputeRequest.priority) == "normal", 2),
    (col(ComputeRequest.priority) == "low", 3),
    else_=4,
)


async def process_queued_requests() -> int:
    """Poll the queue and process queued requests, highest priority first.

    The read is bounded by ``edge_worker_batch_size`` — it used to load
    every queued row into memory on each poll (#3735).
    """
    async with get_session() as session:
        result = await session.execute(
            select(ComputeRequest)
            .where(ComputeRequest.status == "queued")
            .order_by(_PRIORITY_ORDER, col(ComputeRequest.created_at))
            .limit(settings.edge_worker_batch_size)
        )
        queued = list(result.scalars().all())

    if not queued:
        return 0

    count = 0
    for request in queued:
        request_id = request.request_id
        try:
            await _execute_and_store(request_id)
            count += 1
        except Exception as exc:
            logger.exception("Failed to process queued request %s: %s", request_id, exc)
            try:
                await _mark_request_status(request_id, "failed", error=str(exc))
            except Exception as mark_exc:
                logger.exception("Could not mark request %s as failed: %s", request_id, mark_exc)
    return count


async def _requeue_interrupted_requests() -> int:
    """Return requests orphaned in ``running`` to the queue (#1640).

    ``_execute_and_store`` commits ``status="running"`` before executing; a
    crash between that commit and the result write leaves the row ``running``
    forever because ``process_queued_requests`` only selects ``queued``.
    This worker executes requests serially, so at startup any ``running`` row
    is by definition orphaned by a previous process — safe to requeue.
    """
    async with get_session() as session:
        result = await session.execute(select(ComputeRequest).where(ComputeRequest.status == "running"))
        stale = list(result.scalars().all())
        for req in stale:
            req.status = "queued"
            req.started_at = None
            req.updated_at = datetime.now(UTC)
        if stale:
            await session.commit()
    return len(stale)


async def _purge_expired_results() -> int:
    """Delete ComputeResult rows past their ``expires_at`` (#1641).

    ``get_compute_result`` filters expired rows at read time, but nothing
    removed them — the table grew without bound. Runs once per worker loop
    iteration; the DELETE is a no-op scan once the table is small.
    """
    async with get_session() as session:
        result = await session.execute(
            delete(ComputeResult).where(ComputeResult.expires_at <= datetime.now(UTC))  # type: ignore[arg-type]
        )
        await session.commit()
        return getattr(result, "rowcount", 0) or 0


async def run_compute_worker() -> None:
    """Main worker loop."""
    if not settings.edge_worker_enabled:
        logger.info("Edge compute worker is disabled")
        return

    requeued = await _requeue_interrupted_requests()
    if requeued:
        logger.warning("Edge compute worker requeued %d request(s) orphaned in 'running'", requeued)

    logger.info(
        "Starting edge compute worker (executor=%s, poll_interval=%s)",
        settings.edge_worker_executor,
        settings.edge_worker_poll_interval,
    )
    while True:
        try:
            processed = await process_queued_requests()
            if processed:
                logger.info("Edge compute worker processed %d request(s)", processed)
            purged = await _purge_expired_results()
            if purged:
                logger.info("Edge compute worker purged %d expired result(s)", purged)
        except Exception:
            logger.exception("Edge compute worker iteration failed")
        await asyncio.sleep(settings.edge_worker_poll_interval)
