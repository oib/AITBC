"""Pins for #3726: running GPU queue jobs have fail/cancel/timeout exits.

Before this change a job that reached ``running`` could only leave through
``/complete`` — ``CANCELLED`` was never assigned and a dead worker left the
row ``running`` forever.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from gpu_service.domain.gpu_market import GPUJobQueue, GPUJobStatus
from gpu_service.services.edge_gpu_service import EdgeGPUService, JobStateError
from gpu_service.storage import engine


def _gpu_id() -> str:
    return f"test-gpu-{uuid.uuid4().hex[:8]}"


async def _session() -> AsyncSession:
    return AsyncSession(engine, expire_on_commit=False)


async def _queued_job(svc: EdgeGPUService, gpu_id: str) -> GPUJobQueue:
    return await svc.queue_job(gpu_id, "client", 1, {"task": "t"})


@pytest.mark.asyncio
async def test_fail_job_running_to_failed() -> None:
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        job = await _queued_job(svc, gpu_id)
        running = await svc.get_next_queued_job(gpu_id)
        assert running is not None and running.id == job.id

        failed = await svc.fail_job(job.id)
        assert failed is not None
        assert failed.status == GPUJobStatus.FAILED
        assert failed.completed_at is not None


@pytest.mark.asyncio
async def test_fail_job_rejects_queued_and_terminal() -> None:
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        job = await _queued_job(svc, gpu_id)
        with pytest.raises(JobStateError):
            await svc.fail_job(job.id)

        await svc.get_next_queued_job(gpu_id)
        await svc.fail_job(job.id)
        with pytest.raises(JobStateError):
            await svc.fail_job(job.id)


@pytest.mark.asyncio
async def test_fail_job_missing_returns_none() -> None:
    async with await _session() as session:
        svc = EdgeGPUService(session)
        assert await svc.fail_job("jobq_missing") is None


@pytest.mark.asyncio
async def test_cancel_queued_and_running() -> None:
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        queued = await _queued_job(svc, gpu_id)
        cancelled = await svc.cancel_job(queued.id)
        assert cancelled is not None
        assert cancelled.status == GPUJobStatus.CANCELLED

        running_job = await _queued_job(svc, gpu_id)
        await svc.get_next_queued_job(gpu_id)
        cancelled_running = await svc.cancel_job(running_job.id)
        assert cancelled_running is not None
        assert cancelled_running.status == GPUJobStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_terminal_raises() -> None:
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        job = await _queued_job(svc, gpu_id)
        await svc.get_next_queued_job(gpu_id)
        await svc.complete_job(job.id)
        with pytest.raises(JobStateError):
            await svc.cancel_job(job.id)


@pytest.mark.asyncio
async def test_stale_running_job_failed_on_next_dequeue() -> None:
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        stale = await _queued_job(svc, gpu_id)
        fresh = await _queued_job(svc, gpu_id)

        # Pop both so they are RUNNING, then age the first past the timeout.
        first = await svc.get_next_queued_job(gpu_id)
        second = await svc.get_next_queued_job(gpu_id)
        assert {first.id, second.id} == {stale.id, fresh.id}

        old_started = datetime.now(UTC) - timedelta(hours=2)
        # Whichever popped first gets the stale timestamp.
        await session.execute(update(GPUJobQueue).where(GPUJobQueue.id == first.id).values(started_at=old_started))
        await session.commit()

        # Next dequeue sweeps the stale RUNNING row to FAILED.
        nxt = await svc.get_next_queued_job(gpu_id)
        assert nxt is None  # nothing QUEUED left

        await session.refresh(first)
        assert first.status == GPUJobStatus.FAILED
        await session.refresh(second)
        assert second.status == GPUJobStatus.RUNNING


@pytest.mark.asyncio
async def test_cas_terminal_loses_when_state_moved() -> None:
    """#4402: the conditional UPDATE's rowcount is the race verdict — a job
    that already reached a terminal state cannot be transitioned again, so
    a sweep or cancel racing a completion cannot overwrite it."""
    gpu_id = _gpu_id()
    async with await _session() as session:
        svc = EdgeGPUService(session)
        job = await _queued_job(svc, gpu_id)
        await svc.get_next_queued_job(gpu_id)
        await svc.complete_job(job.id)
        assert await svc._cas_terminal(job.id, (GPUJobStatus.RUNNING,), GPUJobStatus.FAILED) == 0
        await session.refresh(job)
        assert job.status == GPUJobStatus.COMPLETED


@pytest.mark.asyncio
async def test_routes_registered() -> None:
    from gpu_service.main import app

    paths = {r.path for r in app.routes}
    assert "/v1/gpu/queue/{job_id}/fail" in paths
    assert "/v1/gpu/queue/{job_id}/cancel" in paths
