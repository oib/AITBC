"""#5185: a settlement_failed payment with a stored ruling is finished, not stranded.

The auto-adjudication/ruling machinery stores the operator's decision
(``operator_ruling`` in the payment meta) before any money moves. When
the ruled refund's envelope drops — recorded but never sealed — the row
ends ``settlement_failed`` … and every path stops: the stuck-escrow
sweeper takes ``settlement_failed`` only for terminal job states, never
for a COMPLETED job, and the admin ``retry-release`` route re-arms the
RELEASE without reading the ruling — one click pays the provider the
operator ruled against.

Done when: the sweeper finishes a stored ruling in settlement_failed
(the first audit row ends ``refunded`` without an operator), and
retry-release refuses when the stored ruling is a refund, naming the
refund command.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from aitbc.auth import create_access_token
from aitbc_shared import JobPayment, PaymentEscrow

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-1', 'admin')}"}


def _make_row(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    state: str = "COMPLETED",
    payment_status: str = "settlement_failed",
    ruling: str | None = "refund",
) -> tuple[Job, JobPayment]:
    old = datetime.now(UTC) - timedelta(seconds=3600)
    meta: dict = {}
    if ruling is not None:
        meta["operator_ruling"] = {"outcome": ruling, "ruled_at": old.isoformat(), "operator": "op-1"}
    job = Job(
        id=job_id,
        client_id="client-1",
        state=state,
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=payment_id,
        payment_status=payment_status,
        requested_at=old,
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-1",
        amount=Decimal("0.001"),
        currency="AITBC",
        status=payment_status,
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=old,
        updated_at=old,
        meta_data=meta,
    )
    escrow = PaymentEscrow(
        payment_id=payment_id,
        amount=Decimal("0.001"),
        currency="AITBC",
        address="escrow_address_for_payment",
        is_active=True,
        is_released=False,
        is_refunded=False,
    )
    session.add(job)
    session.add(payment)
    session.add(escrow)
    session.commit()
    return job, payment


def _mark_refunded(session: Session, payment_id: str) -> None:
    payment = session.get(JobPayment, payment_id)
    payment.status = "refunded"
    payment.refund_transaction_hash = "0xrefund"
    payment.refunded_at = datetime.now(UTC)
    session.add(payment)
    session.commit()


def test_sweep_finishes_refund_ruling_in_settlement_failed(db_engine):
    """ATTACK (the audit's first row): COMPLETED job, ruling 'refund',
    payment settlement_failed after the refund envelope dropped. The
    sweep must re-drive the refund — no operator involved — and the row
    ends refunded."""
    with Session(db_engine) as session:
        _make_row(session, "job-5185-rf", "pay-5185-rf", ruling="refund")

        async def _refund(client_id, job_id, payment_id, reason, *, is_admin=False):
            _mark_refunded(session, payment_id)
            return True

        with patch(f"{_SWEEPER}.PaymentService") as svc_cls:
            svc_cls.return_value.refund_payment = AsyncMock(side_effect=_refund)
            svc_cls.return_value.release_payment = AsyncMock(return_value=False)
            sweeper = StuckEscrowSweeper(batch_size=50, min_age_seconds=0, session_factory=lambda: session)
            asyncio.run(sweeper.run_once())
        payment = session.get(JobPayment, "pay-5185-rf")
    assert payment is not None and payment.status == "refunded", (
        f"the ruled refund was never re-driven — row stays {payment.status if payment else 'missing'}"
    )


def test_sweep_redrives_release_ruling_instead_of_refunding(db_engine):
    """ATTACK (the mirror): a stored RELEASE ruling in settlement_failed
    must re-drive the release — never the refund. Without the ruling
    read, the refund path pays exactly the side the operator ruled
    against."""
    with Session(db_engine) as session:
        _make_row(session, "job-5185-rl", "pay-5185-rl", ruling="release")

        async def _release(client_id, job_id, payment_id, reason):
            payment = session.get(JobPayment, payment_id)
            payment.status = "released"
            session.add(payment)
            session.commit()
            return True

        with patch(f"{_SWEEPER}.PaymentService") as svc_cls:
            refund_mock = AsyncMock(return_value=True)
            svc_cls.return_value.refund_payment = refund_mock
            svc_cls.return_value.release_payment = AsyncMock(side_effect=_release)
            sweeper = StuckEscrowSweeper(batch_size=50, min_age_seconds=0, session_factory=lambda: session)
            asyncio.run(sweeper.run_once())
        payment = session.get(JobPayment, "pay-5185-rl")
    assert refund_mock.await_count == 0, "the sweep refunded a payment the operator ruled to RELEASE"
    assert payment is not None and payment.status == "released", (
        f"the ruled release was never re-driven — row is {payment.status if payment else 'missing'}"
    )


def test_settlement_failed_without_ruling_is_left_alone(db_engine):
    """CONTROL: settlement_failed with no stored ruling stays operator
    territory — the #5099 design — the sweeper must not guess."""
    with Session(db_engine) as session:
        _make_row(session, "job-5185-none", "pay-5185-none", ruling=None)
        with patch(f"{_SWEEPER}.PaymentService") as svc_cls:
            refund_mock = AsyncMock(return_value=True)
            release_mock = AsyncMock(return_value=True)
            svc_cls.return_value.refund_payment = refund_mock
            svc_cls.return_value.release_payment = release_mock
            sweeper = StuckEscrowSweeper(batch_size=50, min_age_seconds=0, session_factory=lambda: session)
            asyncio.run(sweeper.run_once())
        payment = session.get(JobPayment, "pay-5185-none")
    assert refund_mock.await_count == 0 and release_mock.await_count == 0
    assert payment is not None and payment.status == "settlement_failed"


class TestRetryReleaseRulingGate:
    def test_retry_release_refuses_a_refund_ruling(self, client: TestClient, db_session) -> None:
        """ATTACK (the audit's last row): the stored ruling is a refund,
        the operator clicks retry-release — pre-fix the release fires
        and the provider is paid against the ruling."""
        _make_row(db_session, "job-5185-retry", "pay-5185-retry", ruling="refund")
        resp = client.post("/v1/admin/payments/job-5185-retry/retry-release", headers=_headers())
        assert resp.status_code == 409, f"expected the ruling refusal, got {resp.status_code}: {resp.text[:200]}"
        assert "refund" in resp.json()["detail"].lower(), "the refusal must name the refund command"

    def test_retry_release_without_ruling_still_arms(self, client: TestClient, db_session) -> None:
        """CONTROL: no ruling stored — the route re-arms exactly as
        before (release outcome itself is chain-dependent; the gate is
        what this pin watches)."""
        _make_row(db_session, "job-5185-arm", "pay-5185-arm", ruling=None)
        with patch("coordinator_api.contexts.infrastructure.routers.admin.PaymentService") as svc_cls:
            svc_cls.return_value.release_payment = AsyncMock(return_value=True)
            resp = client.post("/v1/admin/payments/job-5185-arm/retry-release", headers=_headers())
        assert resp.status_code == 200, f"the no-ruling path must be unchanged: {resp.status_code}: {resp.text[:200]}"
