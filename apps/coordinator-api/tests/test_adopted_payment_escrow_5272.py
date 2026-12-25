"""#5272 pins — closing a payment from the chain closes its escrow entry too.

The adoption paths of the settlement reconciler (#5135/#5163/#5183) move the
payment and the job to mirror a sealed chain settlement, but never touched
the ``payment_escrows`` row — so ``escrow_locked`` in the economy figures
counted money as locked that had already moved, forever: the sweep only
looks at pending rows, nothing ever repairs it. Done when: closing from the
chain closes the escrow entry in the same save, and a test compares
``escrow_locked`` before and after, for release and refund.

The harness is a real sqlite db with real rows — not a mock shape — and the
locked figure is measured with the exact select the economy endpoint runs
(contexts/analytics/services/economy.py). Only the chain answers are faked.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import func
from sqlmodel import Session, SQLModel, create_engine, select

from aitbc_shared import JobPayment, PaymentEscrow
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.settlement_reconciler import (
    SettlementReconciler,
)


def _locked_amount(session: Session) -> float:
    """The exact aggregation economy.py reports as escrow_locked."""
    locked_q = select(func.coalesce(func.sum(PaymentEscrow.amount), 0)).where(
        PaymentEscrow.is_active == True,  # noqa: E712
        PaymentEscrow.is_released == False,  # noqa: E712
        PaymentEscrow.is_refunded == False,  # noqa: E712
    )
    return float(session.exec(locked_q).one())


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _FakeClient:
    """The chain answering transaction probes type-aware, exactly as the
    real node does (the 5163/5183 harness shape)."""

    def __init__(self, routes):
        self.routes = routes

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        tx_type = (params or {}).get("transaction_type")
        if tx_type and "/rpc/transactions" in url:
            outcome = self.routes.get(tx_type, _FakeResp(200, []))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return _FakeResp(404)


def _sealed(tx_hash, job_id="job-1", height=42):
    return {"transaction_hash": tx_hash, "status": "confirmed", "block_height": height, "job_id": job_id}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


def _seed(engine, *, status: str, escrow_amount: float = 100.0) -> str:
    with Session(engine) as session:
        payment = JobPayment(
            id="pay-1",
            job_id="job-1",
            amount=escrow_amount,
            status=status,
            meta_data={},
            updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2),
        )
        session.add(payment)
        session.add(
            Job(
                id="job-1",
                client_id="client-1",
                payload={},
                payment_id="pay-1",
                payment_status=status,
            )
        )
        session.add(
            PaymentEscrow(
                payment_id="pay-1",
                amount=escrow_amount,
                address="escrow-addr",
                is_active=True,
                is_released=False,
                is_refunded=False,
            )
        )
        session.commit()
    return "pay-1"


def _reconciler(engine):
    return SettlementReconciler(min_age_seconds=1, session_factory=lambda: Session(engine))


def _patch_chain(routes):
    client = _FakeClient(routes)
    settings = SimpleNamespace(blockchain_rpc_url="http://rpc.test")
    return (
        patch("coordinator_api.contexts.payments.services.payments.settings", settings),
        patch("coordinator_api.contexts.payments.services.settlement_reconciler.httpx.AsyncClient", return_value=client),
    )


async def _run_failed_audit(engine, routes):
    p1, p2 = _patch_chain(routes)
    with p1, p2:
        return await _reconciler(engine)._audit_failed_settlements()


async def _run_disputed_audit(engine, routes):
    p1, p2 = _patch_chain(routes)
    with p1, p2:
        return await _reconciler(engine)._audit_disputed_settlements()


@pytest.mark.asyncio
async def test_failed_settlement_release_adoption_closes_escrow_locked(db):
    """The audit's release row: a settlement_failed payment adopted onto a
    sealed ESCROW_RELEASE stops counting as locked — the figure moves in the
    same save, not eventually."""
    _seed(db, status="settlement_failed", escrow_amount=100.0)
    with Session(db) as session:
        assert _locked_amount(session) == 100.0  # before: fully locked
    await _run_failed_audit(db, {"ESCROW_RELEASE": _FakeResp(200, [_sealed("0xrelease")])})
    with Session(db) as session:
        payment = session.get(JobPayment, "pay-1")
        escrow = session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-1")).one()
        assert payment.status == "released"
        assert payment.transaction_hash == "0xrelease"
        assert escrow.is_released is True
        assert escrow.released_at is not None
        assert _locked_amount(session) == 0.0  # after: nothing locked


@pytest.mark.asyncio
async def test_failed_settlement_refund_adoption_closes_escrow_locked(db):
    """The refund direction: adopted onto a sealed ESCROW_REFUND the escrow
    row closes refunded — and inactive, exactly as the normal refund writes it."""
    _seed(db, status="settlement_failed", escrow_amount=100.0)
    with Session(db) as session:
        assert _locked_amount(session) == 100.0
    await _run_failed_audit(db, {"ESCROW_REFUND": _FakeResp(200, [_sealed("0xrefund")])})
    with Session(db) as session:
        payment = session.get(JobPayment, "pay-1")
        escrow = session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-1")).one()
        assert payment.status == "refunded"
        assert escrow.is_refunded is True
        assert escrow.is_active is False
        assert escrow.refunded_at is not None
        assert _locked_amount(session) == 0.0


@pytest.mark.asyncio
async def test_disputed_release_adoption_closes_escrow_locked(db):
    """The disputed scan's release direction closes the same way."""
    _seed(db, status="disputed", escrow_amount=100.0)
    with Session(db) as session:
        assert _locked_amount(session) == 100.0
    await _run_disputed_audit(db, {"ESCROW_RELEASE": _FakeResp(200, [_sealed("0xrelease")])})
    with Session(db) as session:
        payment = session.get(JobPayment, "pay-1")
        escrow = session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-1")).one()
        assert payment.status == "released"
        assert escrow.is_released is True
        assert _locked_amount(session) == 0.0


@pytest.mark.asyncio
async def test_disputed_refund_adoption_closes_escrow_locked(db):
    """The disputed scan's refund direction closes the same way."""
    _seed(db, status="disputed", escrow_amount=100.0)
    await _run_disputed_audit(db, {"ESCROW_REFUND": _FakeResp(200, [_sealed("0xrefund")])})
    with Session(db) as session:
        payment = session.get(JobPayment, "pay-1")
        escrow = session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-1")).one()
        assert payment.status == "refunded"
        assert escrow.is_refunded is True
        assert escrow.is_active is False
        assert _locked_amount(session) == 0.0


@pytest.mark.asyncio
async def test_no_sealed_settlement_leaves_escrow_untouched(db):
    """Control: with nothing sealed on chain the audit changes nothing —
    the row stays locked, correctly, because the money has not moved."""
    _seed(db, status="settlement_failed", escrow_amount=100.0)
    await _run_failed_audit(db, {})
    with Session(db) as session:
        payment = session.get(JobPayment, "pay-1")
        escrow = session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-1")).one()
        assert payment.status == "settlement_failed"
        assert escrow.is_released is False
        assert escrow.is_refunded is False
        assert _locked_amount(session) == 100.0
