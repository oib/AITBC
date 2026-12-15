"""B6: displaced job_payments sibling pruner."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.orphan_payment_pruner import (
    META_DISPLACED,
    META_SUPERSEDED_BY,
    OrphanPaymentPruner,
)


@pytest.fixture
def db_engine(tmp_path):
    """Pre-F2 schema: pruner tests model sibling job_payments rows per
    job_id, which #4521's UNIQUE(job_id) now forbids. Flip both uniqueness
    sources — the column flag and the ix_job_payments_job_id Index — only
    for this engine's create_all, then restore so other suites keep F2."""
    table = JobPayment.__table__
    col = table.c.job_id
    idx = next(i for i in table.indexes if i.name == "ix_job_payments_job_id")
    saved = (col.unique, idx.unique)
    col.unique = False
    idx.unique = False
    try:
        engine = create_engine(
            f"sqlite:///{tmp_path}/test.db",
            connect_args={"check_same_thread": False},
        )
        SQLModel.metadata.create_all(engine)
    finally:
        col.unique, idx.unique = saved
    yield engine
    engine.dispose()


def _job(session: Session, job_id: str, payment_id: str) -> Job:
    job = Job(
        id=job_id,
        client_id="client-1",
        state="COMPLETED",
        payload={"type": "inference"},
        constraints={},
        payment_id=payment_id,
        payment_status="released",
    )
    session.add(job)
    session.commit()
    return job


def _payment(session: Session, *, pid: str, job_id: str, status: str) -> JobPayment:
    row = JobPayment(id=pid, job_id=job_id, amount=Decimal("0.1"), status=status)
    session.add(row)
    session.commit()
    return row


@pytest.mark.unit
def test_dry_run_marks_escrowed_sibling_when_canonical_released(db_session: Session) -> None:
    _payment(db_session, pid="pay-live", job_id="job-a", status="released")
    _payment(db_session, pid="pay-stale", job_id="job-a", status="escrowed")
    _job(db_session, "job-a", "pay-live")

    pruner = OrphanPaymentPruner(
        db_session,
        escrow_lookup=lambda _jid: {"state": "released"},
    )
    result = pruner.prune(job_ids=["job-a"], dry_run=True)
    assert len(result.actions) == 1
    assert result.actions[0].payment_id == "pay-stale"
    assert result.actions[0].new_status == "failed"
    stale = db_session.get(JobPayment, "pay-stale")
    assert stale is not None
    assert stale.status == "escrowed"


@pytest.mark.unit
def test_execute_updates_sibling_not_canonical(db_session: Session) -> None:
    _payment(db_session, pid="pay-live", job_id="job-b", status="released")
    _payment(db_session, pid="pay-stale", job_id="job-b", status="escrowed")
    _job(db_session, "job-b", "pay-live")

    pruner = OrphanPaymentPruner(
        db_session,
        escrow_lookup=lambda _jid: {"state": "released"},
    )
    result = pruner.prune(job_ids=["job-b"], dry_run=False, marked_by="admin@test")
    assert len(result.actions) == 1

    live = db_session.get(JobPayment, "pay-live")
    stale = db_session.get(JobPayment, "pay-stale")
    assert live is not None and live.status == "released"
    assert stale is not None
    assert stale.status == "failed"
    assert stale.meta_data[META_DISPLACED] is True
    assert stale.meta_data[META_SUPERSEDED_BY] == "pay-live"


@pytest.mark.unit
def test_skips_when_chain_not_terminal(db_session: Session) -> None:
    _payment(db_session, pid="pay-live", job_id="job-c", status="released")
    _payment(db_session, pid="pay-stale", job_id="job-c", status="escrowed")
    _job(db_session, "job-c", "pay-live")

    pruner = OrphanPaymentPruner(
        db_session,
        escrow_lookup=lambda _jid: {"state": "locked"},
    )
    result = pruner.prune(job_ids=["job-c"], dry_run=False)
    assert result.actions == []
    assert any(s.get("reason") == "chain_escrow_not_terminal" for s in result.skipped)


@pytest.mark.unit
def test_failed_sibling_gets_meta_only(db_session: Session) -> None:
    _payment(db_session, pid="pay-live", job_id="job-d", status="released")
    _payment(db_session, pid="pay-old-fail", job_id="job-d", status="failed")
    _job(db_session, "job-d", "pay-live")

    pruner = OrphanPaymentPruner(
        db_session,
        escrow_lookup=lambda _jid: {"state": "released"},
    )
    pruner.prune(job_ids=["job-d"], dry_run=False)
    row = db_session.get(JobPayment, "pay-old-fail")
    assert row is not None
    assert row.status == "failed"
    assert row.meta_data.get(META_DISPLACED) is True


@pytest.mark.unit
def test_scan_all_finds_multi_payment_jobs(db_session: Session) -> None:
    _payment(db_session, pid="pay-e1", job_id="job-e", status="released")
    _payment(db_session, pid="pay-e2", job_id="job-e", status="escrowed")
    _job(db_session, "job-e", "pay-e1")
    _payment(db_session, pid="pay-only", job_id="job-single", status="released")
    _job(db_session, "job-single", "pay-only")

    pruner = OrphanPaymentPruner(
        db_session,
        escrow_lookup=lambda _jid: {"state": "released"},
    )
    result = pruner.prune(scan_all=True, limit=50, dry_run=True)
    assert result.scanned_jobs == 1
    assert len(result.actions) == 1
    ids = {a.job_id for a in result.actions}
    assert ids == {"job-e"}
