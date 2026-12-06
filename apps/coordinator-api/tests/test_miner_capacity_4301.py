"""MINER-CAPACITY-SELFREPORT-1 (#4301): miner capacity claims need a
verifiable binding.

Residual of #1597 (P1 #19): ``MinerRegister.concurrency`` was an unchecked
self-report (clamped to 64 but otherwise arbitrary), ``Heartbeat.inflight``
overwrote server-side slot occupancy with a client-supplied number — a
miner could report ``inflight=0`` while holding assignments and bypass the
concurrency gate — and ``Heartbeat.status`` accepted arbitrary strings no
consumer filters on.

Pins: heartbeat inflight is recounted from RUNNING job rows (server truth),
status is constrained to the ONLINE/OFFLINE vocabulary, and the schedulable
cap ramps with verified completions via ``effective_concurrency``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coordinator_api.contexts.infrastructure.domain import Job, Miner, effective_concurrency
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.schemas import JobCreate, MinerHeartbeat, MinerRegister


@pytest.fixture
def miner_service(db_session):
    return MinerService(db_session)


@pytest.fixture
def job_service(db_session):
    return JobService(db_session)


def _register(miner_service, miner_id: str, concurrency: int = 8) -> Miner:
    return miner_service.register(miner_id, MinerRegister(capabilities={}, concurrency=concurrency))


def _running_job(db_session, job_service, miner_id: str) -> Job:
    job = job_service.create_job(
        client_id="client1",
        req=JobCreate(payload={"type": "inference", "prompt": "x"}, ttl_seconds=900),
    )
    job.state = "RUNNING"
    job.assigned_miner_id = miner_id
    db_session.add(job)
    db_session.commit()
    return job


class TestHeartbeatInflightIsServerTruth:
    def test_inflight_zero_cannot_hide_running_job(self, db_session, miner_service, job_service):
        """The headline bypass: claim inflight=0 while a RUNNING job is
        assigned — pre-fix the gate saw 0 and kept dispatching."""
        miner = _register(miner_service, "cap-miner-1")
        _running_job(db_session, job_service, miner.id)

        miner_service.heartbeat(miner.id, MinerHeartbeat(inflight=0, status="ONLINE"))

        db_session.refresh(miner)
        assert miner.inflight == 1

    def test_inflight_huge_cannot_overstate_capacity(self, db_session, miner_service):
        miner = _register(miner_service, "cap-miner-2")

        miner_service.heartbeat(miner.id, MinerHeartbeat(inflight=999, status="ONLINE"))

        db_session.refresh(miner)
        assert miner.inflight == 0

    def test_recount_heals_leaked_slot(self, db_session, miner_service, job_service):
        """A job that expired without reaching release() leaks inflight under
        the old self-report model; the recount drops it on the next beat."""
        miner = _register(miner_service, "cap-miner-3")
        miner.inflight = 5  # leaked slots from expired jobs
        db_session.add(miner)
        db_session.commit()

        miner_service.heartbeat(miner.id, MinerHeartbeat(inflight=0, status="ONLINE"))

        db_session.refresh(miner)
        assert miner.inflight == 0


class TestHeartbeatStatusConstrained:
    def test_unknown_status_rejected_by_schema(self):
        with pytest.raises(ValidationError):
            MinerHeartbeat(status="BANANA")

    def test_dict_payload_unknown_status_rejected(self, miner_service, db_session):
        miner = _register(miner_service, "cap-miner-4")
        with pytest.raises(ValidationError):
            miner_service.heartbeat(miner.id, {"status": "BUSY", "inflight": 0})

    def test_offline_status_accepted(self, db_session, miner_service):
        miner = _register(miner_service, "cap-miner-5")
        miner_service.heartbeat(miner.id, MinerHeartbeat(status="OFFLINE"))
        db_session.refresh(miner)
        assert miner.status == "OFFLINE"


class TestEffectiveConcurrencyRamp:
    def _miner(self, concurrency: int, jobs_completed: int) -> Miner:
        return Miner(id="m", concurrency=concurrency, jobs_completed=jobs_completed)

    def test_unproven_miner_capped_at_floor(self):
        assert effective_concurrency(self._miner(64, 0)) == 2

    def test_ramp_tracks_completions(self):
        assert effective_concurrency(self._miner(64, 1)) == 2
        assert effective_concurrency(self._miner(64, 5)) == 5

    def test_declared_binds_once_proven(self):
        assert effective_concurrency(self._miner(4, 100)) == 4
        assert effective_concurrency(self._miner(1, 0)) == 1

    def test_poll_gate_uses_effective_cap(self, db_session, miner_service, job_service):
        """Declared 64 but unproven: with 2 slots occupied the gate must hold
        even though declared concurrency says there is room."""
        miner = _register(miner_service, "cap-miner-6", concurrency=64)
        miner.inflight = 2
        miner.jobs_completed = 0
        db_session.add(miner)
        db_session.commit()
        job_service.create_job(
            client_id="client1",
            req=JobCreate(payload={"type": "inference", "prompt": "x"}, ttl_seconds=900),
        )

        assert miner_service.poll(miner.id, 0) is None

    def test_proven_miner_gets_declared_cap(self, db_session, miner_service, job_service):
        miner = _register(miner_service, "cap-miner-7", concurrency=8)
        miner.inflight = 2
        miner.jobs_completed = 10
        db_session.add(miner)
        db_session.commit()
        job_service.create_job(
            client_id="client1",
            req=JobCreate(payload={"type": "inference", "prompt": "x"}, ttl_seconds=900),
        )

        assigned = miner_service.poll(miner.id, 0)
        assert assigned is not None
