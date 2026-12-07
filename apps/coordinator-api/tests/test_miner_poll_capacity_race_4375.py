"""AUDIT-MINER-POLL-CAPACITY-RACE-1 (#4375): concurrent polls can
over-assign a miner past ``effective_concurrency``.

``MinerService.poll()`` is check-then-act across two commits: it reads
``miner.inflight``, gates on ``effective_concurrency``, claims a job via
the per-job QUEUED->RUNNING CAS (which serializes the *job* row, not the
miner's capacity slot), and only then increments ``inflight``. Each
``POST /v1/miners/poll`` gets its own Session, so N simultaneous polls
can all read ``inflight`` below cap before any increment lands — every
one claims a distinct job and each writes ``inflight += 1`` from the
same stale read (a lost update that also under-counts the counter).

This pin drives ``MinerService.poll`` from N threads, each on its own
Session against the file-backed ``db_engine`` (the #1904 fixture — real
per-connection handles, the same shape ``run_in_threadpool`` workers
get in production), and asserts RUNNING assignments never exceed the
miner's effective cap.
"""

from __future__ import annotations

import threading

import pytest
from sqlmodel import Session, select

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.schemas import JobCreate, MinerRegister

N_POLLS = 8


@pytest.fixture
def seeded(db_engine) -> tuple[str, int]:
    """One miner at cap 1 (declared concurrency=1) plus N QUEUED jobs."""
    with Session(db_engine) as session:
        miner = MinerService(session).register("race-miner", MinerRegister(capabilities={}, concurrency=1))
        jobs = JobService(session)
        for i in range(N_POLLS):
            jobs.create_job(
                client_id="client1",
                req=JobCreate(
                    payload={"type": "inference", "prompt": f"race-{i}"},
                    ttl_seconds=900,
                ),
            )
        session.commit()
        return miner.id, N_POLLS


def _running_count(engine, miner_id: str) -> int:
    with Session(engine) as session:
        return len(session.exec(select(Job).where(Job.assigned_miner_id == miner_id, Job.state == "RUNNING")).all())


class TestConcurrentPollCapacity:
    def test_concurrent_polls_never_exceed_cap(self, db_engine, seeded):
        """8 simultaneous polls against a cap-1 miner: at most ONE job may
        be assigned RUNNING. Pre-fix the stale inflight read lets several
        claims through and the counter lost-updates on top."""
        miner_id, _ = seeded
        barrier = threading.Barrier(N_POLLS)
        errors: list[BaseException] = []
        assigned: list[object] = []

        def worker() -> None:
            try:
                with Session(db_engine) as session:
                    barrier.wait(timeout=10)
                    job = MinerService(session).poll(miner_id, 0)
                    if job is not None:
                        assigned.append(job)
            except BaseException as e:  # noqa: BLE001
                # Surface any worker fault — a swallowed error would
                # silently shrink the poll count and fake a pass.
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(N_POLLS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"poll workers raised: {errors!r}"
        running = _running_count(db_engine, miner_id)
        assert running <= 1, (
            f"cap=1 miner ended with {running} RUNNING jobs "
            f"({len(assigned)} poll() calls returned a job) — "
            "concurrent polls claimed past effective_concurrency"
        )
        # Counter honesty: inflight must equal actual RUNNING assignments.
        with Session(db_engine) as session:
            miner = session.get(Miner, miner_id)
        assert miner is not None
        assert miner.inflight == running, f"miner.inflight={miner.inflight} but {running} RUNNING jobs assigned"
