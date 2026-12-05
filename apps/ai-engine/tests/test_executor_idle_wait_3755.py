"""#3755 AUDIT-AI-EXECUTOR-IDLE-WAIT-TYPEERROR-1 — executor loop pins.

The idle wait was ``await asyncio.wait([stop.wait()], timeout=…)`` — a
bare coroutine where asyncio.wait demands Tasks/Futures, so on Python
3.11+ every idle 0.25 s tick raised TypeError into the generic handler
and logged a full traceback (~4/second with the default
AITBC_AI_EXECUTE_JOBS=true). ``schedule_job`` also discarded the
``create_task`` result, leaving the task reference-able only by the
event loop and its exception unretrieved.

Pinned here: idle ticks log nothing, the loop still processes a pending
job end-to-end, and scheduled tasks stay referenced until they finish.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

_DB_DIR = Path(tempfile.mkdtemp(prefix="aitbc_ai_idle_test_"))
os.environ.setdefault("AI_SERVICE_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_DIR / 'ai_idle.db'}")
os.environ["AITBC_AI_CLIENT_KEYS"] = "test-key-a:tenant-a,test-key-b:tenant-b"
os.environ["AITBC_AI_RECEIPT_SECRET"] = "test-receipt-secret-3757"
os.environ["AITBC_AI_EXECUTE_JOBS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "src"))

import aitbc_ai.executor as executor  # noqa: E402
from aitbc_ai.domain.jobs import Job, JobState  # noqa: E402
from aitbc_ai.storage import get_session  # noqa: E402


@pytest.fixture(autouse=True)
async def _fresh_schema():
    from sqlmodel import SQLModel

    from aitbc_ai.storage import engine

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
        await conn.run_sync(SQLModel.metadata.create_all)
    yield


async def _insert_pending_job() -> Job:
    async with get_session() as session:
        job = Job(
            client_id="tenant-a",
            task_type="inference",
            task_data={"prompt": "hi"},
            state=JobState.PENDING,
            created_at=datetime.now(UTC),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job


async def _job_state(job_id: str) -> JobState:
    async with get_session() as session:
        from sqlalchemy import select

        job = (await session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        return job.state


@pytest.mark.asyncio
async def test_idle_ticks_do_not_log_tick_failures(monkeypatch, caplog) -> None:
    """#3755: with no pending work the loop must poll silently — the bare
    coroutine in asyncio.wait raised TypeError into 'tick failed' every
    tick."""
    monkeypatch.setattr(executor, "POLL_INTERVAL_SEC", 0.05)
    stop = asyncio.Event()
    with caplog.at_level(logging.ERROR, logger="aitbc_ai.executor"):
        task = asyncio.ensure_future(executor.run_executor_loop(stop))
        await asyncio.sleep(0.35)  # ~7 idle ticks
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    tick_failures = [r for r in caplog.records if "tick failed" in r.getMessage()]
    assert not tick_failures, f"idle loop logged {len(tick_failures)} tick failures: {tick_failures[0].exc_info!r}"


@pytest.mark.asyncio
async def test_loop_processes_pending_job_then_stops(monkeypatch) -> None:
    """Guard: the fixed idle wait must not break the work path — a pending
    job is claimed, executed and receipted, then the loop exits on stop."""
    monkeypatch.setattr(executor, "POLL_INTERVAL_SEC", 0.05)
    job = await _insert_pending_job()
    stop = asyncio.Event()
    task = asyncio.ensure_future(executor.run_executor_loop(stop))
    for _ in range(100):
        if await _job_state(job.id) == JobState.COMPLETED:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert await _job_state(job.id) == JobState.COMPLETED


@pytest.mark.asyncio
async def test_schedule_job_keeps_task_referenced(monkeypatch) -> None:
    """#3755: schedule_job must retain the task until it completes — a
    discarded create_task can be GC'd mid-run and lose its exception."""
    release = asyncio.Event()
    # stand-in for process_job

    async def _slow_process(session, job):  # noqa: ARG001
        await release.wait()

    monkeypatch.setattr(executor, "process_job", _slow_process)
    await _insert_pending_job()
    executor.schedule_job(await _latest_pending_id())
    await asyncio.sleep(0)  # let the task start
    assert getattr(executor, "_SCHEDULED_TASKS", None), "scheduled task was not retained"
    release.set()
    for _ in range(100):
        if not getattr(executor, "_SCHEDULED_TASKS", set()):
            break
        await asyncio.sleep(0.02)
    assert not executor._SCHEDULED_TASKS


async def _latest_pending_id() -> str:
    async with get_session() as session:
        from sqlalchemy import select

        job = (
            await session.execute(select(Job).where(Job.state == JobState.PENDING).order_by(Job.created_at.desc()).limit(1))
        ).scalar_one()
        return job.id
