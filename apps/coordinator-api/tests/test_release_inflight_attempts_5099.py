"""#5099: an inflight release must not burn the release-attempt budget.

A release whose envelope is admitted to the mempool answers HTTP 202
``inflight`` — the mutation is in flight exactly once and a retry dedups to
the same hash. That is a "not yet", precisely like the 425 lock-not-sealed
answer: nothing failed, nobody is at fault, and the only thing missing is a
block. Before this fix the inflight answer came back as a plain False — a
definitive failure — so every sweeper pass burned one release attempt.
Twenty attempts at the sweeper interval is the audit's "over 20 min waiting
for a block": chain congestion alone (proposer down, a busy mempool) exhausts
the cap, the payment goes terminal ``settlement_failed``, and when the stuck
envelope is then evicted unsealed the provider is never paid automatically.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.payments.services.payments import PaymentService

from test_release_attempts import _held_completed_payment, _scripted_transport


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _resp_inflight(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        202,
        json={"inflight": True, "settlement_status": "inflight", "message": "release admitted, awaiting seal"},
        request=request,
    )


def _resp_settled(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "tx_hash": "0xsealedrelease"}, request=request)


@pytest.mark.unit
class TestInflightDoesNotBurnAttempts:
    def test_repeated_inflight_leaves_the_attempt_budget_intact(self, payment_session, monkeypatch):
        """Chain congestion alone must never exhaust the release cap."""
        job_id, payment_id = "job-inf-1", "pay-inf-1"
        _held_completed_payment(payment_session, job_id, payment_id)
        _scripted_transport(monkeypatch, [_resp_inflight])

        service = PaymentService(payment_session)
        for _ in range(5):
            assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert (payment.meta_data or {}).get("release_attempts", 0) == 0
        # The first inflight answer stamps when the deferral streak began.
        first = payment.meta_data["release_inflight_first_at"]
        assert datetime.fromisoformat(first) <= datetime.now(UTC)

    def test_inflight_then_seal_settles_and_clears_the_streak(self, payment_session, monkeypatch):
        """The normal path: envelope seals on a later pass, payment releases."""
        job_id, payment_id = "job-inf-2", "pay-inf-2"
        _held_completed_payment(payment_session, job_id, payment_id)
        _scripted_transport(monkeypatch, [_resp_inflight, _resp_settled])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is True

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "released"
        assert payment.transaction_hash == "0xsealedrelease"
        assert "release_inflight_first_at" not in (payment.meta_data or {})

    def test_inflight_past_the_bound_spends_the_attempt(self, payment_session, monkeypatch):
        """A deferral older than the bound no longer restores the budget — an
        envelope that never seals cannot suspend the cap forever."""
        job_id, payment_id = "job-inf-3", "pay-inf-3"
        first_at = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_inflight_first_at": first_at})
        _scripted_transport(monkeypatch, [_resp_inflight])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data["release_inflight_first_at"] == first_at

    def test_inflight_clears_the_425_streak(self, payment_session, monkeypatch):
        """An inflight answer proves the lock sealed — the 425 deferral is over."""
        job_id, payment_id = "job-inf-4", "pay-inf-4"
        first_at = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_425_first_at": first_at})
        _scripted_transport(monkeypatch, [_resp_inflight])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert "release_425_first_at" not in (payment.meta_data or {})
