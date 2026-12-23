"""Pins for #5110 coordinator-api side: an inflight refund is a 202, not a 400.

Since #4861 the node answers 202 ``success: false, inflight: true`` until the
refund seals — with 60 s blocks the usual first answer to a normal refund.
The route must answer 202 with the hash, must NOT memoize a 400 rejection
into the idempotency ledger, and a keyed retry must re-execute so it returns
``refunded`` once the leg has sealed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.auth import require_admin_or_client
from aitbc.operations import OperationLedger
from coordinator_api.contexts.payments.routers.payments import router as payments_router
from coordinator_api.storage import get_session

PAYMENT_VIEW = {
    "job_id": "job1",
    "payment_id": "pay1",
    "amount": 100.0,
    "currency": "AITBC",
    "status": "escrowed",
    "payment_method": "aitbc_token",
    "escrow_address": None,
    "refund_address": None,
    "transaction_hash": None,
    "refund_transaction_hash": None,
    "created_at": "2024-01-01T00:00:00",
    "updated_at": "2024-01-01T00:00:00",
    "released_at": None,
    "refunded_at": None,
}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    ops = OperationLedger(str(tmp_path / "coordinator_operations.db"), service="coordinator-api")
    monkeypatch.setenv("COORDINATOR_OPERATIONS_DB", str(tmp_path / "coordinator_operations.db"))
    import coordinator_api.contexts.payments.operations as ops_mod

    monkeypatch.setattr(ops_mod, "_ledger", ops)
    yield ops


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(payments_router, prefix="/v1")
    app.dependency_overrides[require_admin_or_client] = lambda: {"sub": "client1", "role": "client"}
    app.dependency_overrides[get_session] = lambda: Mock()
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def _mock_service(refund_return=True):
    svc = Mock()
    svc.create_payment = AsyncMock(return_value=Mock())
    svc.to_view.return_value = dict(PAYMENT_VIEW)
    svc.get_payment.return_value = Mock()
    svc.release_payment = AsyncMock(return_value=True)
    svc.refund_payment = AsyncMock(return_value=refund_return)
    return svc


INFLIGHT_PAYLOAD = {
    "success": False,
    "inflight": True,
    "refund_tx_hash": "0xinflightrefund",
    "settlement_status": "inflight",
    "message": "escrow refund leg submitted and admitted; settlement pending seal",
}


@pytest.mark.unit
class TestRefundInflightAnswer5110:
    def test_inflight_refund_answers_202_not_400(self, client, ledger):
        """ATTACK: an admitted-but-unsealed refund must answer 202 with the hash, never a 400 'failed'."""
        from coordinator_api.contexts.payments.services.payments_refund import RefundInflight

        inflight = RefundInflight("job1", dict(INFLIGHT_PAYLOAD))
        with patch("coordinator_api.contexts.payments.routers.payments.PaymentService") as svc_cls:
            svc_cls.return_value = _mock_service(refund_return=inflight)
            r = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-inflight-1"},
            )
        assert r.status_code == 202, f"inflight answered {r.status_code}: {r.text}"
        body = r.json()
        assert body.get("inflight") is True
        assert body.get("refund_tx_hash") == "0xinflightrefund"

    def test_keyed_retry_reexecutes_and_returns_refunded_after_seal(self, client, ledger):
        """ATTACK: the inflight answer must not memoize — a keyed retry re-executes and, once the
        service reports the seal, answers 200 'refunded'."""
        from coordinator_api.contexts.payments.services.payments_refund import RefundInflight

        inflight = RefundInflight("job1", dict(INFLIGHT_PAYLOAD))
        svc = _mock_service()
        # First execution: the leg is in flight. The keyed retry re-executes
        # after the seal — the service then reports settled.
        svc.refund_payment = AsyncMock(side_effect=[inflight, True])
        with patch("coordinator_api.contexts.payments.routers.payments.PaymentService") as svc_cls:
            svc_cls.return_value = svc
            r1 = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-inflight-2"},
            )
            assert r1.status_code == 202
            r2 = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-inflight-2"},
            )
        assert r2.status_code == 200, f"keyed retry answered {r2.status_code}: {r2.text}"
        assert r2.json().get("status") == "refunded"
        assert svc.refund_payment.await_count == 2, "the retry must re-execute, not replay the inflight answer"

    def test_definitive_failure_still_400_and_memoized(self, client, ledger):
        """CONTROL: a plain False (definitive refusal) stays a 400 and IS memoized."""
        with patch("coordinator_api.contexts.payments.routers.payments.PaymentService") as svc_cls:
            svc = _mock_service(refund_return=False)
            svc_cls.return_value = svc
            r1 = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-fail-1"},
            )
            r2 = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-fail-1"},
            )
        assert r1.status_code == 400
        assert r2.status_code == 400
        assert svc.refund_payment.await_count == 1, "a memoized rejection replays without re-driving"

    def test_successful_refund_still_200(self, client, ledger):
        """CONTROL: a synchronous settle keeps answering 200 'refunded'."""
        with patch("coordinator_api.contexts.payments.routers.payments.PaymentService") as svc_cls:
            svc_cls.return_value = _mock_service(refund_return=True)
            r = client.post(
                "/v1/payments/pay1/refund",
                json={"job_id": "job1", "payment_id": "pay1", "reason": "buyer asked"},
                headers={"Idempotency-Key": "refund-ok-1"},
            )
        assert r.status_code == 200
        assert r.json().get("status") == "refunded"


@pytest.mark.unit
class TestRefundInflightSentinel:
    def test_inflight_sentinel_is_falsy_and_carries_payload(self):
        """CONTROL: the sentinel reads as 'not settled yet' for every legacy caller
        (sweepers, admin adjudication) while carrying the payload for the route."""
        from coordinator_api.contexts.payments.services.payments_refund import RefundInflight

        inflight = RefundInflight("job1", dict(INFLIGHT_PAYLOAD))
        assert not inflight, "inflight must be falsy: it is a 'not yet', and legacy callers treat it as unsettled"
        assert inflight is not False
        assert inflight.payload["refund_tx_hash"] == "0xinflightrefund"
        assert inflight.job_id == "job1"
