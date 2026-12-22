"""#5077 pins — a buyer must never refund a market_host rental rail through
the coordinator payments route.

The auditor's defect: the coordinator rail of a hosted rental
(``payload.source == "market_host"``) is excluded from miners, so it never
carries a result — ``_result_is_delivered`` is always False and the
delivery gate never fires. Delivery is recorded only on the market job
(``provider_confirmed``), which the coordinator cannot read.

The fix refuses EVERY non-operator money-moving refund of a market_host
rail — not merely post-confirmation. Even a pre-delivery coordinator-side
refund corrupts the market's accounting: the market job payment keeps
reading escrowed and the rental token keeps being served while the money
is already gone. Settlement ownership of these rows belongs to the market
end-to-end (cancel → refund_pending → sweeper settles server-side);
the operator admin path is unchanged.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from aitbc_shared import JobPayment, PaymentEscrow

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.payments import PaymentService

CLIENT = "client-1"


def _plant(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    payload: dict | None = None,
    payment_status: str = "escrowed",
) -> None:
    job = Job(
        id=job_id,
        client_id=CLIENT,
        state="QUEUED",
        payload=payload or {},
        payment_id=payment_id,
        payment_status=payment_status,
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=CLIENT,
        amount=5,
        currency="AITBC",
        status=payment_status,
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=datetime.now(UTC),
    )
    escrow = PaymentEscrow(
        payment_id=payment_id,
        amount=5,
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


def _rail_payload(market_job_id: str = "mktjob_rental_1") -> dict:
    return {"type": "ipfs", "source": "market_host", "market_job_id": market_job_id}


def _locked_chain_mock(mock_client_cls) -> AsyncMock:
    """The node answers: escrow present and still locked (nothing moved)."""
    mock_client = AsyncMock()
    mock_client.get.return_value = {"state": "locked"}
    mock_client.get_json.return_value = []
    mock_client.post.return_value = {"success": True, "refund_tx_hash": "0xrefund"}
    mock_client_cls.return_value = mock_client
    return mock_client


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


@pytest.mark.unit
class TestRentalRailRefundGate:
    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_p1_buyer_refund_of_delivered_shape_rail_refused(self, mock_client_cls, payment_session):
        """#5077 the auditor's core repro: a market_host rail with no result
        (the permanent shape — rails never carry one) must not be
        buyer-refundable through the payments route."""
        _plant(payment_session, "job-rail-p1", "pay-rail-p1", payload=_rail_payload())
        mock_client = _locked_chain_mock(mock_client_cls)

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(service.refund_payment(CLIENT, "job-rail-p1", "pay-rail-p1", "buyer_requested"))

        assert exc_info.value.status_code == 403
        mock_client.post.assert_not_called()
        payment = payment_session.get(JobPayment, "pay-rail-p1")
        assert payment.status == "escrowed"

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_p2_normal_job_predelivery_refund_untouched(self, mock_client_cls, payment_session):
        """Control: a regular coordinator job with no delivery stays
        self-serve refundable pre-delivery — the gate is rail-specific."""
        _plant(payment_session, "job-normal-p2", "pay-normal-p2", payload={"type": "inference"})
        _locked_chain_mock(mock_client_cls)

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment(CLIENT, "job-normal-p2", "pay-normal-p2", "buyer_requested"))
        assert result is True

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_p3_disputed_rail_also_refused(self, mock_client_cls, payment_session):
        """The refusal covers every money-moving state, not only escrowed:
        ``disputed`` is a REFUNDABLE state coordinator-side, so a rail
        carrying it would reach the execution path — but adjudication of
        these rows is market-owned, and a state flip must not launder the
        side-door open. (``refund_pending`` never reaches the gate at
        all — it is not in REFUNDABLE_STATES.)"""
        _plant(payment_session, "job-rail-p3", "pay-rail-p3", payload=_rail_payload(), payment_status="disputed")
        mock_client = _locked_chain_mock(mock_client_cls)

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(service.refund_payment(CLIENT, "job-rail-p3", "pay-rail-p3", "buyer_requested"))

        assert exc_info.value.status_code == 403
        mock_client.post.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_p4_already_refunded_rail_reconcile_passes(self, mock_client_cls, payment_session):
        """Control: the B-residue reconcile pass for already-refunded rows
        stays open — it moves no money, it only syncs the row against
        chain truth."""
        _plant(payment_session, "job-rail-p4", "pay-rail-p4", payload=_rail_payload(), payment_status="refunded")
        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "refunded", "refund_tx_hash": "0xonchain"}
        mock_client.get_json.return_value = [
            {
                "tx_hash": "0xonchain",
                "status": "confirmed",
                "block_height": 12345,
                "payload": {"job_id": "job-rail-p4", "action": "escrow_refund"},
            }
        ]
        mock_client.post.return_value = {}
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment(CLIENT, "job-rail-p4", "pay-rail-p4", "reconcile"))
        assert result is True
        mock_client.post.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_p5_operator_admin_refund_untouched(self, mock_client_cls, payment_session):
        """Control: the operator admin path is unchanged — an operator can
        still refund a rail deliberately."""
        _plant(payment_session, "job-rail-p5", "pay-rail-p5", payload=_rail_payload())
        _locked_chain_mock(mock_client_cls)

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment(CLIENT, "job-rail-p5", "pay-rail-p5", "operator", is_admin=True))
        assert result is True
