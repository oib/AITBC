"""In-process example job executor (#1651).

The examples ``aitbc_ai`` service is not deployed fleet-wide; this module
demonstrates the submit → run → receipt flow with simulated inference only.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlmodel import SQLModel

from aitbc.aitbc_logging import get_logger
from aitbc.database.readiness import wait_for_database_ready_async

from .domain.jobs import Job, JobReceipt, JobState
from .storage import AsyncSessionLocal, engine, get_session

logger = get_logger(__name__)


def execute_jobs_enabled() -> bool:
    return os.getenv("AITBC_AI_EXECUTE_JOBS", "true").lower() == "true"


POLL_INTERVAL_SEC = float(os.getenv("AITBC_AI_EXECUTOR_POLL_SEC", "0.25"))
EXAMPLE_MINER_ID = os.getenv("AITBC_AI_EXAMPLE_MINER_ID", "example-miner")

_TERMINAL_STATES = {JobState.COMPLETED, JobState.FAILED, JobState.CANCELED, JobState.EXPIRED}


def receipt_secret() -> str:
    """HMAC key for job receipts (#3757).

    There is deliberately no shipped default: the previous fallback literal
    was public, so anyone could produce the service's own signature for any
    result — and nothing verifies receipts yet. The executor fails closed
    instead of signing with a key the whole internet knows.
    """
    secret = os.getenv("AITBC_AI_RECEIPT_SECRET", "")
    if not secret:
        raise RuntimeError(
            "AITBC_AI_RECEIPT_SECRET must be set when the ai-engine job executor runs "
            "(receipts are HMAC-signed and no public default is shipped — #3757)"
        )
    return secret


def receipt_signature(job_id: str, miner_id: str, result: dict) -> str:
    payload = f"{job_id}:{miner_id}:{json.dumps(result, sort_keys=True, separators=(',', ':'))}"
    return hmac.new(receipt_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()


def _job_expired(job: Job, now: datetime) -> bool:
    if job.expires_at is None:
        return False
    expires_at = job.expires_at if job.expires_at.tzinfo else job.expires_at.replace(tzinfo=UTC)
    return now >= expires_at


def _simulate_result(job: Job) -> tuple[dict | None, str | None]:
    if job.task_data.get("fail"):
        return None, str(job.task_data.get("error", "simulated failure"))
    prompt = job.task_data.get("prompt", "")
    return {
        "output": prompt,
        "task_type": job.task_type,
        "simulated": True,
        "notice": "Example executor: simulated inference only.",
    }, None


async def process_job(session, job: Job) -> None:
    """Transition one claimable job through RUNNING → terminal.

    #2912: every transition is an atomic guarded UPDATE. ``run_pending_once``
    and ``schedule_job`` can hold the same PENDING row concurrently, and
    ``cancel_job`` can land while a job is RUNNING — claims require
    ``state='pending'`` and the terminal write requires
    ``state='running'``, so a job is executed and receipted at most once
    and a cancelled job is never resurrected.
    """
    now = datetime.now(UTC)
    if _job_expired(job, now):
        await session.execute(
            update(Job).where(Job.id == job.id, Job.state == JobState.PENDING).values(state=JobState.EXPIRED, completed_at=now)
        )
        await session.commit()
        return

    claim = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.state == JobState.PENDING)
        .values(state=JobState.RUNNING, started_at=now, assigned_miner_id=EXAMPLE_MINER_ID)
    )
    await session.commit()
    if claim.rowcount != 1:
        return  # claimed by another worker, cancelled, or expired concurrently

    result, error = _simulate_result(job)
    finished = datetime.now(UTC)
    values: dict[str, Any] = {"completed_at": finished, "payment_status": "simulated"}
    receipt_row: JobReceipt | None = None
    if error:
        values.update(state=JobState.FAILED, error=error, result=None)
    else:
        metrics = {"duration_ms": max(0, int((finished - now).total_seconds() * 1000))}
        signature = receipt_signature(job.id, EXAMPLE_MINER_ID, result or {})
        receipt_row = JobReceipt(
            job_id=job.id,
            miner_id=EXAMPLE_MINER_ID,
            result=result or {},
            metrics=metrics,
            signature=signature,
        )
        values.update(
            state=JobState.COMPLETED,
            result=result,
            error=None,
            receipt_id=receipt_row.id,
            receipt={
                "id": receipt_row.id,
                "miner_id": EXAMPLE_MINER_ID,
                "signature": signature,
                "simulated": True,
            },
        )
    if receipt_row is not None:
        session.add(receipt_row)
    terminal = await session.execute(update(Job).where(Job.id == job.id, Job.state == JobState.RUNNING).values(**values))
    if terminal.rowcount == 1:
        await session.commit()
    else:
        # The job left RUNNING mid-flight (e.g. cancelled) — leave the row
        # alone and drop the uncommitted receipt.
        await session.rollback()


async def run_pending_once() -> int:
    """Process at most one pending job; returns 1 if work was done."""
    async with get_session() as session:
        stmt = select(Job).where(Job.state == JobState.PENDING).order_by(Job.priority.desc(), Job.created_at.asc()).limit(1)
        result = await session.execute(stmt)
        job = result.scalar_one_or_none()
        if not job:
            return 0
        await process_job(session, job)
        return 1


async def run_executor_loop(stop: asyncio.Event) -> None:
    """Background poll for pending jobs."""
    while not stop.is_set():
        try:
            processed = await run_pending_once()
            if processed == 0:
                # #3755: asyncio.wait() takes Tasks/Futures only — a bare
                # stop.wait() coroutine raised TypeError on every idle tick
                # (Python 3.11+), ~4 tracebacks per second at the default
                # poll interval. wait_for on the coroutine is the portable
                # idle wait; TimeoutError just means "keep polling".
                try:
                    await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_SEC)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Example job executor tick failed")
            await asyncio.sleep(POLL_INTERVAL_SEC)


async def ensure_schema() -> None:
    # #4615: postgresql@<cluster> reports active before accepting connections.
    await wait_for_database_ready_async(engine, service="ai-engine")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

        # #3758: create_all never ALTERs — a jobs table created before the
        # payment_currency column existed would reject every insert. Add it
        # in place when missing.
        def _add_payment_currency(sync_conn) -> None:
            cols = {row[1] for row in sync_conn.exec_driver_sql("PRAGMA table_info(jobs)").fetchall()}
            if "payment_currency" not in cols:
                sync_conn.exec_driver_sql("ALTER TABLE jobs ADD COLUMN payment_currency VARCHAR DEFAULT 'aitbc_token'")

        await conn.run_sync(_add_payment_currency)


# #3755: scheduled one-shot tasks must stay referenced until they finish —
# a bare loop.create_task() result can be garbage-collected mid-run, and an
# unretrieved exception surfaces as 'Task exception was never retrieved'.
_SCHEDULED_TASKS: set[asyncio.Task[None]] = set()


def _reap_task(task: asyncio.Task[None], job_id: str) -> None:
    _SCHEDULED_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("scheduled executor task for job %s failed: %r", job_id, exc)


def schedule_job(job_id: str) -> None:
    """Fire-and-forget processing for a single job (used after submit)."""

    async def _one() -> None:
        async with AsyncSessionLocal() as session:
            result = await session.execute(select(Job).where(Job.id == job_id, Job.state == JobState.PENDING))
            job = result.scalar_one_or_none()
            if job:
                await process_job(session, job)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_one())
        _SCHEDULED_TASKS.add(task)
        task.add_done_callback(lambda t: _reap_task(t, job_id))
    except RuntimeError:
        pass
