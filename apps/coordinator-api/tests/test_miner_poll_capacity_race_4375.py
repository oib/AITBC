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


N_RELEASES = 8


@pytest.fixture
def loaded_miner(db_engine) -> tuple[str, list[str]]:
    """A proven cap-8 miner carrying N_RELEASES RUNNING jobs.

    ``jobs_completed`` is seeded high so ``effective_concurrency`` grants
    the declared cap (the #4301 ramp floors unproven miners at 2).
    """
    with Session(db_engine) as session:
        service = MinerService(session)
        miner = service.register("release-miner", MinerRegister(capabilities={}, concurrency=N_RELEASES))
        miner.jobs_completed = N_RELEASES
        jobs = JobService(session)
        job_ids: list[str] = []
        for i in range(N_RELEASES):
            job = jobs.create_job(
                client_id="client1",
                req=JobCreate(payload={"type": "inference", "prompt": f"rel-{i}"}, ttl_seconds=900),
            )
            job.state = "RUNNING"
            job.assigned_miner_id = miner.id
            session.add(job)
            session.commit()
            job_ids.append(job.id)
        miner.inflight = N_RELEASES
        session.add(miner)
        session.commit()
        return miner.id, job_ids


class TestConcurrentReleaseDecrement:
    def test_concurrent_releases_decrement_atomically(self, db_engine, loaded_miner):
        """N simultaneous release() calls on inflight=N: every decrement
        must land. The old ORM read-modify-write let each releaser write
        ``stale-1`` back — a lost update that leaves phantom occupied
        slots (or, racing a poll reservation, clobbers the +1)."""
        miner_id, job_ids = loaded_miner
        barrier = threading.Barrier(N_RELEASES)
        errors: list[BaseException] = []

        def worker(job_id: str) -> None:
            try:
                with Session(db_engine) as session:
                    barrier.wait(timeout=10)
                    # Production order: the route flips job state to
                    # COMPLETED/FAILED in its own commit, then release()
                    # only touches the miner row.
                    job = session.get(Job, job_id)
                    job.state = "COMPLETED"
                    session.add(job)
                    session.commit()
                    MinerService(session).release(miner_id, success=True)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(jid,)) for jid in job_ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"release workers raised: {errors!r}"
        assert _running_count(db_engine, miner_id) == 0
        with Session(db_engine) as session:
            miner = session.get(Miner, miner_id)
        assert miner is not None
        assert miner.inflight == 0, (
            f"miner.inflight={miner.inflight} after {N_RELEASES} concurrent "
            "releases drained all RUNNING jobs — decrements were lost"
        )

    def test_release_does_not_clobber_poll_reservation(self, db_engine):
        """release() racing poll()'s atomic +1: the release's floored
        decrement must compose with the reservation, never overwrite it.

        cap=2 miner at inflight=1 (one RUNNING job) plus QUEUED work. One
        thread completes+releases the running job while another polls.
        Repeated across fresh miners — each round is a separate chance
        for the stale read-modify-write to clobber the reservation."""
        rounds = 8
        clobbered = 0
        for round_no in range(rounds):
            with Session(db_engine) as session:
                service = MinerService(session)
                miner = service.register(f"rvp-{round_no}", MinerRegister(capabilities={}, concurrency=2))
                miner.jobs_completed = 4  # proven cap = 2
                jobs = JobService(session)
                held = jobs.create_job(
                    client_id="client1",
                    req=JobCreate(payload={"type": "inference", "prompt": f"held-{round_no}"}, ttl_seconds=900),
                )
                held.state = "RUNNING"
                held.assigned_miner_id = miner.id
                queued = jobs.create_job(
                    client_id="client1",
                    req=JobCreate(payload={"type": "inference", "prompt": f"queued-{round_no}"}, ttl_seconds=900),
                )
                miner.inflight = 1
                session.add_all([held, queued, miner])
                session.commit()
                miner_id = miner.id

            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def releaser(miner_id: str = miner_id, barrier: threading.Barrier = barrier, errors: list = errors) -> None:
                try:
                    with Session(db_engine) as session:
                        barrier.wait(timeout=10)
                        job = session.exec(
                            select(Job).where(Job.assigned_miner_id == miner_id, Job.state == "RUNNING")
                        ).first()
                        job.state = "COMPLETED"
                        session.add(job)
                        session.commit()
                        MinerService(session).release(miner_id, success=True)
                except BaseException as e:  # noqa: BLE001
                    errors.append(e)

            def poller(miner_id: str = miner_id, barrier: threading.Barrier = barrier, errors: list = errors) -> None:
                try:
                    with Session(db_engine) as session:
                        barrier.wait(timeout=10)
                        MinerService(session).poll(miner_id, 0)
                except BaseException as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=releaser), threading.Thread(target=poller)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

            assert not errors, f"round {round_no} workers raised: {errors!r}"
            with Session(db_engine) as session:
                miner = session.get(Miner, miner_id)
                running = len(session.exec(select(Job).where(Job.assigned_miner_id == miner_id, Job.state == "RUNNING")).all())
            # Whatever the interleaving, inflight must equal live RUNNING
            # assignments — a stale release write leaves inflight below
            # the truth (phantom free slot → over-assignment).
            if miner.inflight != running:
                clobbered += 1
        assert clobbered == 0, f"{clobbered}/{rounds} release-vs-poll rounds left inflight != RUNNING count"
