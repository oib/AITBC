"""
Regression tests for PaymentService refund idempotency.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlmodel import Session, select

from aitbc.exceptions import NetworkError
from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.schemas import JobCreate, JobPaymentCreate


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _make_job_and_payment(session: Session, job_id: str, payment_id: str) -> None:
    """Create a job, payment and escrow row in the test DB."""
    from aitbc_shared import JobPayment, PaymentEscrow

    client_id = "client-1"
    job = Job(
        id=job_id,
        client_id=client_id,
        state="QUEUED",
        payload={},
        payment_id=payment_id,
        payment_status="escrowed",
        error="TEE attestation required before escrow release",
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=client_id,
        amount=5,
        currency="AITBC",
        status="escrowed",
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


@pytest.mark.unit
class TestPaymentServiceRefund:
    """PaymentService.refund_payment idempotency and full-cycle behavior."""

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_records_already_refunded_escrow(self, mock_client_cls, payment_session):
        """If the blockchain escrow is already refunded, record the real on-chain hash."""
        job_id = "job-refund-1"
        payment_id = "pay-refund-1"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        # The node reports the escrow as refunded with a stale local hash, but the
        # on-chain transaction lookup returns the authoritative real hash.
        mock_client.get.return_value = {"state": "refunded", "refund_tx_hash": "0xstalelocal"}
        mock_client.get_json.return_value = [
            {
                "tx_hash": "0xrealrefundtx",
                "status": "confirmed",
                "block_height": 12345,
                "payload": {"job_id": job_id, "action": "escrow_refund"},
            }
        ]
        mock_client.post.return_value = {}  # Should not be called
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert result is True

        mock_client.get.assert_called_once_with("http://127.0.0.1:8202/rpc/escrow/job-refund-1")
        mock_client.get_json.assert_called_once_with(
            "http://127.0.0.1:8202/rpc/transactions?transaction_type=ESCROW_REFUND&job_id=job-refund-1&limit=10"
        )
        mock_client.post.assert_not_called()

        from aitbc_shared import JobPayment, PaymentEscrow

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrealrefundtx"

        escrow = payment_session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment_id)).one()
        assert escrow.is_refunded is True

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_calls_blockchain_and_records_tx_hash(self, mock_client_cls, payment_session):
        """If the escrow is still funded, call the blockchain refund endpoint and record the tx hash."""
        job_id = "job-refund-2"
        payment_id = "pay-refund-2"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.return_value = {
            "success": True,
            "refund_tx_hash": "0xnewrefundtx",
        }
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert result is True

        mock_client.get.assert_called_once_with("http://127.0.0.1:8202/rpc/escrow/job-refund-2")
        mock_client.post.assert_called_once_with(
            "http://127.0.0.1:8202/rpc/escrow/job-refund-2/refund",
            json={"reason": "test"},
            headers={},
        )

        from aitbc_shared import JobPayment

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xnewrefundtx"

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_forwards_settlement_key(self, mock_client_cls, payment_session, monkeypatch):
        """#1917: the direct refund submit must carry X-Settlement-Key when
        BLOCKCHAIN_RPC_SETTLEMENT_API_KEY is configured."""
        from coordinator_api.config import settings

        monkeypatch.setattr(settings, "blockchain_rpc_settlement_api_key", "settle-test-key")
        job_id = "job-refund-settle"
        payment_id = "pay-refund-settle"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.return_value = {"success": True, "refund_tx_hash": "0xrefsettle"}
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        assert asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test")) is True
        assert mock_client.post.call_args.kwargs["headers"] == {"X-Settlement-Key": "settle-test-key"}

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_inflight_leg_logs_warning_not_error(self, mock_client_cls, payment_session, caplog):
        """#4920: an admitted-but-unsealed refund leg (the chain's 202 inflight
        answer, #4861) is a normal pending-seal state — WARNING, never ERROR.
        ERROR here fired AITBCJournalErrors on routine refunds."""
        job_id = "job-refund-inflight"
        payment_id = "pay-refund-inflight"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.return_value = {
            "success": False,
            "inflight": True,
            "settlement_status": "inflight",
            "message": "escrow refund leg submitted and admitted; settlement pending seal",
            "refund_tx_hash": "0xinflightrefund",
        }
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with caplog.at_level(logging.WARNING):
            result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))

        # #5110: no longer plain False — the falsy RefundInflight sentinel, so
        # the route can tell the waiting leg apart from a definitive refusal
        # while every truthiness caller keeps reading 'not settled yet'.
        from coordinator_api.contexts.payments.services.payments_refund import RefundInflight

        assert isinstance(result, RefundInflight)
        assert not result
        assert result.payload["refund_tx_hash"] == "0xinflightrefund"
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("not yet sealed" in r.getMessage() for r in caplog.records)

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_unsettled_leg_still_logs_error(self, mock_client_cls, payment_session, caplog):
        """#4920: a genuinely unsettled refund (no inflight marker) keeps ERROR."""
        job_id = "job-refund-unsettled"
        payment_id = "pay-refund-unsettled"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.return_value = {
            "success": False,
            "settlement_status": "unsettled",
            "message": "Escrow refund could not be settled on-chain; the buyer was not refunded",
            "refund_tx_hash": None,
        }
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with caplog.at_level(logging.WARNING):
            result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))

        assert result is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("escrow refund failed" in m for m in errors)

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_fails_when_payment_not_escrowed(self, mock_client_cls, payment_session):
        """Refund returns False when the payment is not in an escrowed/pending state."""
        job_id = "job-refund-3"
        payment_id = "pay-refund-3"
        _make_job_and_payment(payment_session, job_id, payment_id)

        from aitbc_shared import JobPayment

        payment = payment_session.get(JobPayment, payment_id)
        payment.status = "released"
        payment_session.commit()

        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert result is False
        mock_client.get.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_reconciles_stale_local_hash(self, mock_client_cls, payment_session):
        """A stale local refund_tx_hash is ignored and a real on-chain tx is submitted."""
        job_id = "job-refund-stale"
        payment_id = "pay-refund-stale"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        # Escrow row says refunded with a stale local hash, but the chain has no
        # ESCROW_REFUND yet, so the node should resubmit and return the real hash.
        mock_client.get.return_value = {"state": "refunded", "refund_tx_hash": "0xstalelocalhash"}
        mock_client.get_json.return_value = []  # no on-chain ESCROW_REFUND yet
        mock_client.post.return_value = {
            "success": True,
            "refund_tx_hash": "0xrealonchainrefund",
        }
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert result is True

        from aitbc_shared import JobPayment

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrealonchainrefund"

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_unbacked_escrow_guard(self, mock_client_cls, payment_session):
        """A payment row with no on-chain lock tx is marked refunded on a 404 lookup."""
        job_id = "job-refund-unbacked"
        payment_id = "pay-refund-unbacked"
        _make_job_and_payment(payment_session, job_id, payment_id)

        from aitbc_shared import JobPayment

        payment = payment_session.get(JobPayment, payment_id)
        payment.transaction_hash = None
        payment_session.commit()

        request = httpx.Request("GET", f"http://127.0.0.1:8202/rpc/escrow/{job_id}")
        response = httpx.Response(404, request=request)
        cause = httpx.HTTPStatusError("Not found", request=request, response=response)
        exc = NetworkError("GET request failed")
        exc.__cause__ = cause

        mock_client = AsyncMock()
        # GET /rpc/escrow/{job_id} 404s; get_json for ESCROW_LOCK txs returns none.
        mock_client.get.side_effect = exc
        mock_client.get_json.return_value = []
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert result is True

        mock_client.get.assert_called_once_with(f"http://127.0.0.1:8202/rpc/escrow/{job_id}")
        mock_client.get_json.assert_called_once_with(
            f"http://127.0.0.1:8202/rpc/transactions?transaction_type=ESCROW_LOCK&job_id={job_id}&limit=10"
        )
        mock_client.post.assert_not_called()
        refreshed = payment_session.get(JobPayment, payment_id)
        assert refreshed.status == "refunded"
        assert refreshed.refund_transaction_hash is None


@pytest.mark.unit
class TestPaymentCreation:
    """PaymentService.create_payment should keep the job row in step with the payment."""

    @pytest.mark.asyncio
    async def test_create_payment_backfills_job_amount_and_token(self, payment_session):
        """A job created without payment_amount gets the actual payment amount/token."""
        job_service = JobService(payment_session)
        job = job_service.create_job(
            "client-1",
            JobCreate(payload={"type": "inference", "prompt": "test prompt"}, ttl_seconds=900),
        )
        assert job.payment_amount is None
        assert job.payment_token is None

        payment_data = JobPaymentCreate(
            job_id=job.id,
            amount=Decimal("1.5"),
            currency="AITBC",
            payment_method="aitbc_token",
        )
        service = PaymentService(payment_session)
        # Skip the on-chain ESCROW_LOCK; we only care about the job row update.
        service._create_token_escrow = AsyncMock(return_value=None)
        payment = await service.create_payment("client-1", job.id, payment_data)

        refreshed = payment_session.get(Job, job.id)
        assert refreshed is not None
        assert refreshed.payment_id == payment.id
        assert refreshed.payment_status == payment.status
        assert refreshed.payment_amount == Decimal("1.5")
        assert refreshed.payment_token == "AITBC"

    @pytest.mark.asyncio
    async def test_create_token_escrow_rejects_missing_buyer(self, db_session, monkeypatch):
        """A token escrow must have an explicit buyer; it must not fall back to GENESIS_ADDRESS."""
        monkeypatch.delenv("PAYMENT_BUYER_ADDRESS", raising=False)
        monkeypatch.delenv("GENESIS_ADDRESS", raising=False)

        job_id = "job-buyer-fallback"
        payment = JobPayment(
            id="pay-buyer-fallback",
            job_id=job_id,
            client_id="client-1",
            amount=Decimal("1.0"),
            currency="AITBC",
            status="pending",
            payment_method="aitbc_token",
        )
        db_session.add(payment)
        db_session.commit()

        payment_data = JobPaymentCreate(
            job_id=job_id,
            amount=Decimal("1.0"),
            currency="AITBC",
            payment_method="aitbc_token",
            provider_address="0x2222222222222222222222222222222222222222",
        )
        service = PaymentService(db_session)
        escrow = await service._create_token_escrow(payment, payment_data)
        assert escrow is None

    @pytest.mark.asyncio
    async def test_create_token_escrow_rejects_genesis_address_fallback(self, db_session, monkeypatch):
        """GENESIS_ADDRESS is the legacy proposer wallet and must not be used as a buyer fallback."""
        monkeypatch.delenv("PAYMENT_BUYER_ADDRESS", raising=False)
        monkeypatch.setenv("GENESIS_ADDRESS", "0x1111111111111111111111111111111111111111")

        job_id = "job-genesis-fallback"
        payment = JobPayment(
            id="pay-genesis-fallback",
            job_id=job_id,
            client_id="client-1",
            amount=Decimal("1.0"),
            currency="AITBC",
            status="pending",
            payment_method="aitbc_token",
        )
        db_session.add(payment)
        db_session.commit()

        payment_data = JobPaymentCreate(
            job_id=job_id,
            amount=Decimal("1.0"),
            currency="AITBC",
            payment_method="aitbc_token",
            provider_address="0x2222222222222222222222222222222222222222",
        )
        service = PaymentService(db_session)
        escrow = await service._create_token_escrow(payment, payment_data)
        assert escrow is None

    @pytest.mark.asyncio
    async def test_create_token_escrow_rejects_buyer_equal_node_wallet(self, db_session, monkeypatch):
        """A buyer that is the node wallet would create a self-send escrow lock."""
        monkeypatch.setenv("NODE_WALLET_ADDRESS", "0x1111111111111111111111111111111111111111")

        job_id = "job-buyer-node-wallet"
        payment = JobPayment(
            id="pay-buyer-node-wallet",
            job_id=job_id,
            client_id="client-1",
            amount=Decimal("1.0"),
            currency="AITBC",
            status="pending",
            payment_method="aitbc_token",
        )
        db_session.add(payment)
        db_session.commit()

        payment_data = JobPaymentCreate(
            job_id=job_id,
            amount=Decimal("1.0"),
            currency="AITBC",
            payment_method="aitbc_token",
            buyer_address="0x1111111111111111111111111111111111111111",
            provider_address="0x2222222222222222222222222222222222222222",
        )
        service = PaymentService(db_session)
        escrow = await service._create_token_escrow(payment, payment_data)
        assert escrow is None


@pytest.mark.unit
class TestPaymentServiceRefundPropagation:
    """Refund errors must propagate so callers do not treat an RPC outage as a normal no-op."""

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_re_raises_network_error(self, mock_client_cls, payment_session):
        """A NetworkError during refund submission must propagate, not be logged and dropped."""
        job_id = "job-refund-network"
        payment_id = "pay-refund-network"
        _make_job_and_payment(payment_session, job_id, payment_id)

        exc = NetworkError("POST request failed")
        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.side_effect = exc
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with pytest.raises(NetworkError, match="POST request failed"):
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))


@pytest.mark.unit
class TestRefundUpstreamRefusalMapping:
    """#2198: an upstream escrow refusal must surface as an HTTP refusal,
    not an unhandled 500 — 425 (lock not yet sealed) stays retryable."""

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_425_maps_to_http_425(self, mock_client_cls, payment_session):
        import httpx
        from fastapi import HTTPException

        job_id = "job-refund-425"
        payment_id = "pay-refund-425"
        _make_job_and_payment(payment_session, job_id, payment_id)

        response = httpx.Response(
            425,
            json={"detail": "escrow lock not yet sealed; retry after the ESCROW_LOCK lands"},
            request=httpx.Request("POST", "http://node/rpc/escrow/x/refund"),
        )
        status_exc = httpx.HTTPStatusError("425 Too Early", request=response.request, response=response)
        exc = NetworkError("POST request failed: 425 Too Early")
        exc.__cause__ = status_exc

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.side_effect = exc
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as ei:
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert ei.value.status_code == 425
        assert "not yet sealed" in ei.value.detail

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_upstream_5xx_maps_to_502(self, mock_client_cls, payment_session):
        import httpx
        from fastapi import HTTPException

        job_id = "job-refund-5xx"
        payment_id = "pay-refund-5xx"
        _make_job_and_payment(payment_session, job_id, payment_id)

        response = httpx.Response(
            503,
            json={"detail": "upstream boom"},
            request=httpx.Request("POST", "http://node/rpc/escrow/x/refund"),
        )
        status_exc = httpx.HTTPStatusError("503", request=response.request, response=response)
        exc = NetworkError("POST request failed: 503")
        exc.__cause__ = status_exc

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.side_effect = exc
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as ei:
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert ei.value.status_code == 502

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_upstream_5xx_surfaces_node_detail(self, mock_client_cls, payment_session):
        """#2270: the node's refusal reason (e.g. settlement-authority float
        short) must reach the client, not just 'the refund can be retried'."""
        import httpx
        from fastapi import HTTPException

        job_id = "job-refund-5xx-detail"
        payment_id = "pay-refund-5xx-detail"
        _make_job_and_payment(payment_session, job_id, payment_id)

        detail = (
            "ESCROW_REFUND transaction rejected by the chain for job_id=job-refund-5xx-detail: "
            "insufficient balance for sender '0x1563…': has 6800000, needs 10100000"
        )
        response = httpx.Response(
            503,
            json={"detail": detail},
            request=httpx.Request("POST", "http://node/rpc/escrow/x/refund"),
        )
        status_exc = httpx.HTTPStatusError("503", request=response.request, response=response)
        exc = NetworkError("POST request failed: 503")
        exc.__cause__ = status_exc

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.side_effect = exc
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as ei:
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
        assert ei.value.status_code == 502
        assert "insufficient balance" in ei.value.detail
        assert "can be retried" in ei.value.detail

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_refund_transport_error_still_raises(self, mock_client_cls, payment_session):
        """No HTTP status in the chain (timeout/DNS) keeps propagating."""
        job_id = "job-refund-transport"
        payment_id = "pay-refund-transport"
        _make_job_and_payment(payment_session, job_id, payment_id)

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.side_effect = NetworkError("connect timeout")
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        with pytest.raises(NetworkError):
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "test"))
