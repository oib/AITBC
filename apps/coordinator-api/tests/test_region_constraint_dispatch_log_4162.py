"""#4162 GPU-REGION-CONSTRAINT-SILENT-QUEUE-1: a job whose constraints no
online miner can satisfy used to sit QUEUED forever with zero log output —
``_satisfies_constraints`` returned False silently while the payment and
provider-binding gates logged their rejections. The claim path now resolves
a ``_constraint_block_reason`` and logs it at info level like
``_dispatch_block_reason``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.schemas import Constraints, JobCreate, MinerRegister


PROVIDER = "0x1111111111111111111111111111111111111111"


@pytest.fixture
def job_service(db_session):
    return JobService(db_session)


def _miner(db_session, miner_id: str, region: str | None) -> Miner:
    payload = MinerRegister(capabilities={}, concurrency=1, region=region, wallet_address=PROVIDER)
    miner = MinerService(db_session).register(miner_id, payload)
    miner.status = "ONLINE"
    miner.inflight = 0
    db_session.add(miner)
    db_session.commit()
    db_session.refresh(miner)
    return miner


def _queued_job(job_service, db_session, constraints: Constraints) -> tuple[Job, JobPayment]:
    req = JobCreate(
        payload={"type": "inference", "prompt": "test prompt"},
        ttl_seconds=900,
        constraints=constraints,
        payment_amount=Decimal("0.001"),
        payment_currency="AITBC",
        provider_address=PROVIDER,
    )
    job = job_service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("0.001"),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data={"provider_address": PROVIDER},
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.payment_id = payment.id
    job.payment_status = "escrowed"
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job, payment


def test_region_mismatch_reason_names_both_regions(job_service, db_session):
    """The reported defect: region constraint vs miner region must produce an
    actionable reason, not a silent False."""
    miner = _miner(db_session, "miner-earth", "earth")
    job, _ = _queued_job(job_service, db_session, Constraints(region="mars"))

    reason = job_service._constraint_block_reason(job, miner)

    assert reason is not None
    assert "mars" in reason and "earth" in reason
    assert job_service._satisfies_constraints(job, miner) is False


def test_matching_region_passes_constraint_check(job_service, db_session):
    miner = _miner(db_session, "miner-mars", "mars")
    job, _ = _queued_job(job_service, db_session, Constraints(region="mars"))

    assert job_service._constraint_block_reason(job, miner) is None
    assert job_service._satisfies_constraints(job, miner) is True


def test_gpu_and_reputation_reasons_are_specific(job_service, db_session):
    miner = _miner(db_session, "miner-plain", None)
    gpu_job, _ = _queued_job(job_service, db_session, Constraints(gpu="H100"))
    rep_job, _ = _queued_job(job_service, db_session, Constraints(min_reputation=0.99))

    gpu_reason = job_service._constraint_block_reason(gpu_job, miner)
    rep_reason = job_service._constraint_block_reason(rep_job, miner)

    assert gpu_reason is not None and "H100" in gpu_reason
    assert rep_reason is not None and "reputation" in rep_reason


def test_claim_path_logs_constraint_rejection(job_service, db_session, caplog):
    """End-to-end pin: the dispatch claim emits the info-level rejection the
    audit found missing — a stuck job is now visible in the journal."""
    miner = _miner(db_session, "miner-earth-2", "earth")
    job, payment = _queued_job(job_service, db_session, Constraints(region="mars"))

    with caplog.at_level(logging.INFO, logger="coordinator_api.contexts.infrastructure.services.jobs"):
        claimed = job_service._try_claim_queued_job(
            job,
            miner,
            {payment.id: payment},
            [miner],
            0.5,
            {},
            datetime.now(UTC),
            [],
        )

    assert claimed is None
    assert any("does not satisfy miner" in record.getMessage() and "mars" in record.getMessage() for record in caplog.records)
