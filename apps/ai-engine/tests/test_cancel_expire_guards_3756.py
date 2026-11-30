"""#3756 AUDIT-AI-CANCEL-EXPIRE-OVERWRITE-COMPLETED-1 — stale-snapshot pins.

#2912 guarded only the executor's UPDATEs. ``cancel_job`` and the
``_expire_if_due`` read-path helper still wrote terminal states from a
stale ORM snapshot: a job the executor completed between the SELECT and
the commit was rewritten to CANCELED/EXPIRED while keeping its result
and signed receipt.

The race is reproduced deterministically with two sessions: session A
loads the PENDING row into its identity map, session B commits the
terminal transition, then A's stale object drives the write — exactly
the production interleaving, since SQLAlchemy returns the identity-mapped
instance without refreshing loaded attributes.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

_DB_DIR = Path(tempfile.mkdtemp(prefix="aitbc_ai_cancel_test_"))
os.environ.setdefault("AI_SERVICE_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_DIR / 'ai_cancel.db'}")
os.environ["AITBC_AI_CLIENT_KEYS"] = "test-key-a:tenant-a,test-key-b:tenant-b"
os.environ["AITBC_AI_EXECUTE_JOBS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "src"))

from aitbc_ai.domain.jobs import Job, JobState  # noqa: E402
from aitbc_ai.main import _expire_if_due, cancel_job  # noqa: E402
from aitbc_ai.storage import AsyncSessionLocal, get_session  # noqa: E402


@pytest.fixture(autouse=True)
async def _fresh_schema():
    from sqlmodel import SQLModel

    from aitbc_ai.storage import engine

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
        await conn.run_sync(SQLModel.metadata.create_all)
    yield


async def _insert_job(**overrides) -> Job:
    async with get_session() as session:
        job = Job(
            client_id="tenant-a",
            task_type="inference",
            task_data={"prompt": "hi"},
            state=JobState.PENDING,
            created_at=datetime.now(UTC),
            **overrides,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job


async def _complete_elsewhere(job_id: str) -> None:
    """Session B commits the terminal transition the stale snapshot missed."""
    async with get_session() as session:
        await session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(state=JobState.COMPLETED, result={"output": "done"}, completed_at=datetime.now(UTC))
        )
        await session.commit()


async def _stored_state(job_id: str) -> JobState:
    async with get_session() as session:
        job = (await session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        return job.state


@pytest.mark.asyncio
async def test_expire_if_due_does_not_overwrite_completed_job() -> None:
    """#3756: expiry write from a stale snapshot must lose to the stored
    COMPLETED state — result and receipt stay authoritative."""
    job = await _insert_job(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    session_a = AsyncSessionLocal()
    try:
        stale = (await session_a.execute(select(Job).where(Job.id == job.id))).scalar_one()
        assert stale.state == JobState.PENDING
        await _complete_elsewhere(job.id)

        expired = await _expire_if_due(session_a, stale)
    finally:
        await session_a.close()

    assert expired is False
    assert await _stored_state(job.id) == JobState.COMPLETED


@pytest.mark.asyncio
async def test_expire_if_due_still_expires_genuinely_pending_job() -> None:
    """Guard: a job still PENDING past expires_at does expire on read."""
    job = await _insert_job(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    async with get_session() as session:
        stale = (await session.execute(select(Job).where(Job.id == job.id))).scalar_one()
        assert await _expire_if_due(session, stale) is True
    assert await _stored_state(job.id) == JobState.EXPIRED


@pytest.mark.asyncio
async def test_cancel_does_not_overwrite_completed_job() -> None:
    """#3756: cancel from a stale snapshot must not rewrite a job the
    executor completed mid-flight — the route answers 400 and the stored
    COMPLETED state (with result) survives."""
    job = await _insert_job()
    session_a = AsyncSessionLocal()
    try:
        # Prime the identity map with the PENDING snapshot (scalar_one
        # consumes the row — a bare execute() leaves it unfetched), then
        # let session B complete the job — session A's object stays
        # stale, like production.
        stale = (await session_a.execute(select(Job).where(Job.id == job.id))).scalar_one()
        assert stale.state == JobState.PENDING
        await _complete_elsewhere(job.id)

        with pytest.raises(HTTPException) as ei:
            await cancel_job(session_a, job.id, "tenant-a")
    finally:
        await session_a.close()

    assert ei.value.status_code == 400
    assert await _stored_state(job.id) == JobState.COMPLETED


@pytest.mark.asyncio
async def test_cancel_still_cancels_pending_job() -> None:
    """Guard: a genuinely PENDING job still cancels normally."""
    job = await _insert_job()
    async with get_session() as session:
        view = await cancel_job(session, job.id, "tenant-a")
        assert view.state == JobState.CANCELED
    assert await _stored_state(job.id) == JobState.CANCELED
