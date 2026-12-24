"""#5183: a dispute or ruling accepted while the opposite payment is in flight.

The audit (tested on node2): a release sent when the review time ended did not
stop the buyer's rejection being accepted; a ruling replaced its opposite while
the first ruling's transaction was still waiting; and no sweeper copied the
chain's final escrow state onto a ``disputed`` payment — so the record
contradicted the chain forever and the operator had to counter-rule by hand.

Three fixes, pinned independently:

1. ``dispute_payment`` refuses once the review time has ended or a release is
   in flight — the rejection right expires with the window.
2. ``resolve_dispute`` refuses to REPLACE a ruling while that ruling's
   settlement is in flight or the chain has already settled either way.
   Re-issuing the same ruling stays allowed, and replacing a ruling whose
   drive definitively failed stays allowed — the operator's correction path.
3. The settlement reconciler copies chain truth for ``disputed`` rows (and
   extends the #5163 settlement_failed scan to sealed refunds): exactly one
   sealed ESCROW_RELEASE means the provider was paid, whatever the record or
   the stored ruling says; exactly one sealed ESCROW_REFUND means the buyer
   was. Ambiguity is never guessed, unreachability never stamped.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.payments.services.settlement_reconciler import SettlementReconciler

from test_stuck_escrow_sweeper import _make_job_and_payment

# ---------------------------------------------------------------------------
# Section A — the reconciler copies chain truth
# ---------------------------------------------------------------------------


def _payment(job_id="job-1", status="disputed", meta=None):
    return SimpleNamespace(
        id="pay-1",
        job_id=job_id,
        status=status,
        transaction_hash=None,
        refund_transaction_hash=None,
        meta_data=meta or {},
        released_at=None,
        refunded_at=None,
        updated_at=None,
    )


def _audit_factory(payments):
    @contextmanager
    def _factory():
        session = MagicMock()
        session.execute.return_value.scalars.return_value.all.return_value = payments
        yield session

    return _factory


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _TypeRoutingClient:
    """Routes /rpc/transactions GETs by the transaction_type param."""

    def __init__(self, by_type, unreachable=False):
        self.by_type = by_type
        self.unreachable = unreachable

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        if self.unreachable:
            import httpx

            raise httpx.ConnectError("down")
        if "/rpc/transactions" in url and params:
            rows = self.by_type.get(params.get("transaction_type"), [])
            return _FakeResp(200, rows)
        return _FakeResp(404)


def _patch_client(client):
    settings = SimpleNamespace(blockchain_rpc_url="http://rpc.test")
    return (
        patch("coordinator_api.contexts.payments.services.payments.settings", settings),
        patch("coordinator_api.contexts.payments.services.settlement_reconciler.httpx.AsyncClient", return_value=client),
    )


def _sealed(tx_hash, height=11, job_id="job-1"):
    return {"transaction_hash": tx_hash, "status": "confirmed", "block_height": height, "job_id": job_id}


@pytest.mark.asyncio
async def test_disputed_row_adopts_a_sealed_release_as_released():
    """Audit rows 2/3: the chain paid the provider; the record must mirror it."""
    payment = _payment()
    reconciler = SettlementReconciler(session_factory=_audit_factory([payment]))
    p1, p2 = _patch_client(_TypeRoutingClient({"ESCROW_RELEASE": [_sealed("0xrelease1")], "ESCROW_REFUND": []}))
    with p1, p2:
        counts = await reconciler._audit_disputed_settlements()

    assert counts["disp_adopted_released"] == 1
    assert payment.status == "released"
    assert payment.transaction_hash == "0xrelease1"


@pytest.mark.asyncio
async def test_disputed_row_adopts_a_sealed_refund_as_refunded():
    payment = _payment()
    reconciler = SettlementReconciler(session_factory=_audit_factory([payment]))
    p1, p2 = _patch_client(_TypeRoutingClient({"ESCROW_RELEASE": [], "ESCROW_REFUND": [_sealed("0xrefund1")]}))
    with p1, p2:
        counts = await reconciler._audit_disputed_settlements()

    assert counts["disp_adopted_refunded"] == 1
    assert payment.status == "refunded"
    assert payment.refund_transaction_hash == "0xrefund1"


@pytest.mark.asyncio
async def test_adoption_over_a_contradicted_refund_ruling_records_the_supersession():
    """The ruling the operator never meant to make: chain truth wins, and the
    unfulfillable ruling plus its slash obligation are voided with evidence —
    the provider was paid, so the fraud slash must never fire."""
    meta = {
        "operator_ruling": {"outcome": "refund", "reason": "r", "ruled_at": "t", "ruled_by": "admin"},
        "slash_obligation": {"condition": "fraud", "reason": "r", "ruled_at": "t", "fulfilled_at": None},
    }
    payment = _payment(meta=meta)
    reconciler = SettlementReconciler(session_factory=_audit_factory([payment]))
    p1, p2 = _patch_client(_TypeRoutingClient({"ESCROW_RELEASE": [_sealed("0xrelease1")], "ESCROW_REFUND": []}))
    with p1, p2:
        counts = await reconciler._audit_disputed_settlements()

    assert counts["disp_adopted_released"] == 1
    assert payment.status == "released"
    superseded = payment.meta_data.get("ruling_superseded")
    assert superseded is not None and superseded.get("outcome") == "refund"
    obligation = payment.meta_data["slash_obligation"]
    assert obligation.get("voided_at") is not None
    assert obligation.get("fulfilled_at") is None


@pytest.mark.asyncio
async def test_settlement_failed_row_adopts_a_sealed_refund():
    """Audit row 4: chain refunded behind a settlement_failed row."""
    payment = _payment(status="settlement_failed")
    reconciler = SettlementReconciler(session_factory=_audit_factory([payment]))
    p1, p2 = _patch_client(_TypeRoutingClient({"ESCROW_RELEASE": [], "ESCROW_REFUND": [_sealed("0xrefund9")]}))
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert counts.get("sf_adopted_refunded") == 1
    assert payment.status == "refunded"
    assert payment.refund_transaction_hash == "0xrefund9"


@pytest.mark.asyncio
async def test_ambiguous_chain_state_is_never_guessed_and_unreachable_never_stamped():
    both = _payment(job_id="job-both")
    reconciler = SettlementReconciler(session_factory=_audit_factory([both]))
    p1, p2 = _patch_client(
        _TypeRoutingClient(
            {"ESCROW_RELEASE": [_sealed("0xr", job_id="job-both")], "ESCROW_REFUND": [_sealed("0xf", job_id="job-both")]}
        )
    )
    with p1, p2:
        counts = await reconciler._audit_disputed_settlements()
    assert counts["disp_ambiguous"] == 1
    assert both.status == "disputed"

    down = _payment(job_id="job-down")
    reconciler2 = SettlementReconciler(session_factory=_audit_factory([down]))
    p1, p2 = _patch_client(_TypeRoutingClient({}, unreachable=True))
    with p1, p2:
        counts2 = await reconciler2._audit_disputed_settlements()
    assert counts2["disp_unreachable"] == 1
    assert down.status == "disputed"
    assert "disputed_chain_audit_at" not in (down.meta_data or {})


# ---------------------------------------------------------------------------
# Section B — dispute_payment refuses after the window or during a release
# ---------------------------------------------------------------------------


@pytest.fixture
def sweep_session(db_engine):
    with Session(db_engine) as session:
        yield session


def _pending_payment(session, job_id, payment_id, meta):
    return _make_job_and_payment(
        session,
        job_id,
        payment_id,
        state="COMPLETED",
        payment_status="pending_acceptance",
        meta_data=meta,
    )


def _windowed_meta(hours_left=1):
    opened = datetime.now(UTC) - timedelta(minutes=10)
    return {
        "acceptance_opened_at": opened.isoformat(),
        "acceptance_deadline": (opened + timedelta(hours=hours_left)).isoformat()
        if hours_left > 0
        else (opened - timedelta(hours=-hours_left)).isoformat(),
    }


def test_dispute_refused_once_the_review_time_has_ended(sweep_session):
    """Audit row 2: the rejection right expires with the window — after it the
    sweeper may release at any moment, so the dispute is inherently racy."""
    from coordinator_api.contexts.payments.services.payments import PaymentService

    meta = _windowed_meta(hours_left=-1)
    _pending_payment(sweep_session, "job-dg-1", "pay-dg-1", meta)

    service = PaymentService(sweep_session)
    refused = service.dispute_payment("client-1", "job-dg-1", "pay-dg-1", "result was wrong")

    assert refused is False
    assert sweep_session.get(JobPayment, "pay-dg-1").status == "pending_acceptance"


def test_dispute_refused_while_a_release_is_in_flight(sweep_session):
    """The buyer accepted (release admitted-but-unsealed) and then disputes —
    the money is already on its way to the provider."""
    from coordinator_api.contexts.payments.services.payments import PaymentService

    meta = _windowed_meta(hours_left=1)
    meta["release_inflight_first_at"] = datetime.now(UTC).isoformat()
    _pending_payment(sweep_session, "job-dg-2", "pay-dg-2", meta)

    service = PaymentService(sweep_session)
    refused = service.dispute_payment("client-1", "job-dg-2", "pay-dg-2", "changed my mind")

    assert refused is False
    assert sweep_session.get(JobPayment, "pay-dg-2").status == "pending_acceptance"


def test_dispute_still_accepted_inside_the_window_with_nothing_in_flight(sweep_session):
    """Control: the ordinary rejection inside the window is unchanged."""
    from coordinator_api.contexts.payments.services.payments import PaymentService

    meta = _windowed_meta(hours_left=1)
    _pending_payment(sweep_session, "job-dg-3", "pay-dg-3", meta)

    service = PaymentService(sweep_session)
    accepted = service.dispute_payment("client-1", "job-dg-3", "pay-dg-3", "result was wrong")

    assert accepted is True
    assert sweep_session.get(JobPayment, "pay-dg-3").status == "disputed"


# ---------------------------------------------------------------------------
# Section C — resolve_dispute refuses to replace an in-flight ruling
# ---------------------------------------------------------------------------


def test_verdict_refuses_replacement_while_the_existing_rulings_settlement_is_in_flight():
    from coordinator_api.contexts.infrastructure.routers.admin import ruling_replacement_verdict

    fresh = datetime.now(UTC).isoformat()
    meta = {"operator_ruling": {"outcome": "refund"}, "refund_inflight_first_at": fresh}
    verdict = ruling_replacement_verdict(meta, requested="release", sealed_releases=set(), sealed_refunds=set())
    assert verdict is not None and "in flight" in verdict


def test_verdict_refuses_replacement_when_release_inflight_evidence_is_fresh():
    from coordinator_api.contexts.infrastructure.routers.admin import ruling_replacement_verdict

    fresh = datetime.now(UTC).isoformat()
    meta = {"operator_ruling": {"outcome": "release"}, "release_inflight_first_at": fresh}
    verdict = ruling_replacement_verdict(meta, requested="refund", sealed_releases=set(), sealed_refunds=set())
    assert verdict is not None and "in flight" in verdict


def test_verdict_refuses_any_ruling_once_the_chain_has_settled():
    """Chain-final is chain-final: the reconciler adopts it, no ruling helps."""
    from coordinator_api.contexts.infrastructure.routers.admin import ruling_replacement_verdict

    meta = {"operator_ruling": {"outcome": "refund"}}
    verdict = ruling_replacement_verdict(meta, requested="release", sealed_releases={"0xr"}, sealed_refunds=set())
    assert verdict is not None and "chain" in verdict.lower()
    # even with no stored ruling at all, a sealed chain state ends the dispute
    verdict2 = ruling_replacement_verdict({}, requested="release", sealed_releases={"0xr"}, sealed_refunds=set())
    assert verdict2 is not None


def test_verdict_allows_correction_once_the_inflight_evidence_is_stale():
    """The operator's correction path survives: evidence older than the
    mempool-TTL bound means the first transaction almost certainly dropped."""
    from coordinator_api.contexts.infrastructure.routers.admin import ruling_replacement_verdict

    stale = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    meta = {"operator_ruling": {"outcome": "refund"}, "refund_inflight_first_at": stale}
    verdict = ruling_replacement_verdict(meta, requested="release", sealed_releases=set(), sealed_refunds=set())
    assert verdict is None


def test_verdict_allows_reissue_and_first_rulings():
    from coordinator_api.contexts.infrastructure.routers.admin import ruling_replacement_verdict

    # same-outcome re-issue is the documented retry path
    meta = {"operator_ruling": {"outcome": "refund"}}
    assert ruling_replacement_verdict(meta, requested="refund", sealed_releases=set(), sealed_refunds=set()) is None
    # no existing ruling, clean chain — the ordinary first ruling
    assert ruling_replacement_verdict({}, requested="release", sealed_releases=set(), sealed_refunds=set()) is None


def test_refund_inflight_leg_stamps_the_inflight_evidence_marker(db_engine):
    """The resolve-dispute gate can only refuse what the record knows: a refund
    admitted-but-unsealed must leave its evidence on the row, or a replacement
    ruling would race it blind."""
    from unittest.mock import AsyncMock, patch as _patch

    with Session(db_engine) as session:
        _make_job_and_payment(session, "job-rs-1", "pay-rs-1", state="COMPLETED", payment_status="disputed", meta_data={})
        session.commit()

        with _patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient") as mock_client_cls:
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

            from coordinator_api.contexts.payments.services.payments import PaymentService

            result = asyncio.run(
                PaymentService(session).refund_payment("client-1", "job-rs-1", "pay-rs-1", "ruling", is_admin=True)
            )

        assert not result  # the falsy RefundInflight sentinel
        payment = session.get(JobPayment, "pay-rs-1")
        assert (payment.meta_data or {}).get("refund_inflight_first_at") is not None


def test_inflight_refund_answer_blocks_the_withdraw_route_end_to_end(client, db_engine):
    """The auditor's whole-path pin: the refund leg itself answers 'in flight'
    — nothing hand-seeded — and the withdraw-refund-decision route must then
    answer 409. The stamp is the only thing connecting the two halves, so a
    regression in either direction breaks this test: lose the stamp and the
    withdrawal goes through mid-flight (the double payment); lose the guard
    and the same."""
    from unittest.mock import AsyncMock, patch as _patch

    from aitbc.auth import create_access_token

    decision = {
        "decided_at": datetime.now(UTC).isoformat(),
        "decided_by": "operator-1",
        "reason": "provider never delivered",
        "refund_amount": "5",
    }
    with Session(db_engine) as session:
        _make_job_and_payment(
            session,
            "job-e2e-5183",
            "pay-e2e-5183",
            state="COMPLETED",
            payment_status="escrowed",
            meta_data={"refund_decision": dict(decision)},
        )
        session.commit()

        with _patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient") as mock_client_cls:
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

            from coordinator_api.contexts.payments.services.payments import PaymentService

            result = asyncio.run(
                PaymentService(session).refund_payment("client-1", "job-e2e-5183", "pay-e2e-5183", "ruling", is_admin=True)
            )
        assert not result, "the inflight sentinel is falsy — the refund did not complete"
        payment = session.get(JobPayment, "pay-e2e-5183")
        assert (payment.meta_data or {}).get("refund_inflight_first_at"), "the leg must stamp its evidence"
        assert not payment.refund_transaction_hash, "inflight returns before the hash write — else the wrong guard fires"

    resp = client.post(
        "/v1/admin/payments/pay-e2e-5183/withdraw-refund-decision",
        json={"reason": "operator impatient"},
        headers={"Authorization": f"Bearer {create_access_token('admin-1', 'admin')}"},
    )
    assert resp.status_code == 409, resp.text
    assert "in flight" in resp.json()["detail"], resp.json()
