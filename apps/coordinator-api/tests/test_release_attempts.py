"""
Regression tests for the bounded escrow-release retry (triage #5).

Before this, a held payment whose release kept failing -- wrong job state, an
unverifiable receipt, a chain RPC that refuses -- was retried by every sweeper
at every interval forever. `release_payment` now counts attempts in
`meta_data["release_attempts"]` and, past `COORDINATOR_RELEASE_MAX_ATTEMPTS`,
moves the payment to the terminal `settlement_failed` status, which is outside
every release sweeper's candidate set. The escrow stays refundable and an
operator can reset the counter through the admin retry-release route.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlmodel import Session, select

from aitbc_shared import JobPayment, PaymentEscrow

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.contexts.payments.services.settlement_reconciler import SettlementReconciler
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _make_job_and_payment(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    job_state: str = "RUNNING",
    payment_status: str = "escrowed",
    meta: dict | None = None,
) -> None:
    """Create a job, payment and escrow row in the test DB."""
    job = Job(
        id=job_id,
        client_id="client-1",
        state=job_state,
        payload={},
        payment_id=payment_id,
        payment_status=payment_status,
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-1",
        amount=5,
        currency="AITBC",
        status=payment_status,
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=datetime.now(UTC),
        meta_data=meta,
    )
    escrow = PaymentEscrow(
        payment_id=payment_id,
        amount=5,
        currency="AITBC",
        address="escrow_address_for_payment",
        is_active=True,
    )
    session.add(job)
    session.add(payment)
    session.add(escrow)
    session.commit()


@pytest.mark.unit
class TestReleaseAttemptBound:
    def test_each_blocked_attempt_is_counted(self, payment_session):
        """A release blocked before the chain call still counts as an attempt."""
        job_id, payment_id = "job-rb-1", "pay-rb-1"
        _make_job_and_payment(payment_session, job_id, payment_id)  # RUNNING job blocks release

        service = PaymentService(payment_session)
        result = asyncio.run(service.release_payment("client-1", job_id, payment_id, "test"))

        assert result is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert payment.meta_data["release_attempts"] == 1

    def test_terminal_status_at_the_bound(self, payment_session, monkeypatch):
        """Past the bound the payment goes settlement_failed and retries stop."""
        monkeypatch.setenv("COORDINATOR_RELEASE_MAX_ATTEMPTS", "2")
        job_id, payment_id = "job-rb-2", "pay-rb-2"
        _make_job_and_payment(payment_session, job_id, payment_id)

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id, "t")) is False
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id, "t")) is False
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id, "t")) is False

        payment = payment_session.get(JobPayment, payment_id)
        job = payment_session.get(Job, job_id)
        assert payment.status == "settlement_failed"
        assert job.payment_status == "settlement_failed"
        assert payment.meta_data["release_attempts"] == 2
        assert payment.meta_data["release_blocked_at"]

        # Terminal state is outside HELD_STATES: further calls return before any
        # attempt bookkeeping -- the counter does not grow past the bound.
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id, "t")) is False
        payment_session.refresh(payment)
        assert payment.meta_data["release_attempts"] == 2

    def test_reconciler_ignores_settlement_failed(self, payment_session):
        """A terminally blocked payment is not a reconciler candidate."""
        job_id, payment_id = "job-rb-3", "pay-rb-3"
        _make_job_and_payment(payment_session, job_id, payment_id, job_state="COMPLETED", payment_status="settlement_failed")
        job = payment_session.get(Job, job_id)
        job.completed_at = datetime.now(UTC) - timedelta(hours=1)
        payment_session.add(job)
        payment_session.commit()

        reconciler = SettlementReconciler()
        assert reconciler._find_unsettled(payment_session) == []

    def test_stuck_escrow_still_refunds_terminal_payment_on_dead_job(self, payment_session):
        """settlement_failed on a CANCELED job stays inside the refund safety net."""
        job_id, payment_id = "job-rb-4", "pay-rb-4"
        _make_job_and_payment(
            payment_session,
            job_id,
            payment_id,
            job_state="CANCELED",
            payment_status="settlement_failed",
        )
        payment = payment_session.get(JobPayment, payment_id)
        payment.updated_at = datetime.now(UTC) - timedelta(hours=1)
        payment_session.add(payment)
        payment_session.commit()

        sweeper = StuckEscrowSweeper(min_age_seconds=0)
        candidates = sweeper._find_candidates(payment_session)
        assert [p.id for _j, p, _r in candidates] == [payment_id]

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_settlement_failed_stays_refundable(self, mock_client_cls, payment_session):
        """The escrow is still funded, so refund_payment must accept the row."""
        job_id, payment_id = "job-rb-5", "pay-rb-5"
        _make_job_and_payment(payment_session, job_id, payment_id, payment_status="settlement_failed")

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "locked"}
        mock_client.post.return_value = {"success": True, "refund_tx_hash": "0xrealrefund"}
        mock_client_cls.return_value = mock_client

        service = PaymentService(payment_session)
        result = asyncio.run(service.refund_payment("client-1", job_id, payment_id, "operator refund", is_admin=True))

        assert result is True
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrealrefund"

    @patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
    def test_settlement_failed_client_refund_needs_an_operator(self, mock_client_cls, payment_session):
        """The same row is 403 for a client: refunds after a release attempt are an arbiter call."""
        from fastapi import HTTPException

        job_id, payment_id = "job-rb-5b", "pay-rb-5b"
        _make_job_and_payment(payment_session, job_id, payment_id, payment_status="settlement_failed")

        service = PaymentService(payment_session)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(service.refund_payment("client-1", job_id, payment_id, "client refund"))
        assert exc.value.status_code == 403
        mock_client_cls.assert_not_called()


@pytest.mark.unit
class TestAdminRetryRelease:
    def test_retry_resets_and_releases(self, payment_session):
        """The admin route clears the counter, re-arms escrow, and retries once."""
        from coordinator_api.contexts.infrastructure.routers.admin import retry_release

        job_id, payment_id = "job-rb-6", "pay-rb-6"
        _make_job_and_payment(
            payment_session,
            job_id,
            payment_id,
            payment_status="settlement_failed",
            meta={"release_attempts": 20, "release_blocked_at": "2026-09-05T00:00:00+00:00"},
        )

        with patch("coordinator_api.contexts.infrastructure.routers.admin.PaymentService") as svc:
            svc.return_value.release_payment = AsyncMock(return_value=True)
            result = asyncio.run(retry_release(MagicMock(), job_id, payment_session, {"sub": "admin1"}))

        assert result["job_id"] == job_id
        assert result["cleared_attempts"] == 20
        svc.return_value.release_payment.assert_awaited_once()
        job = payment_session.get(Job, job_id)
        payment = payment_session.get(JobPayment, payment_id)
        # The route re-arms the held state; the (real) release call owns the flip
        # to released. The mocked service returns True without writing rows.
        assert payment.status == "escrowed"
        assert job.payment_status == "escrowed"
        assert "release_attempts" not in payment.meta_data
        assert payment.meta_data.get("release_blocked_at") is None

    def test_retry_rejects_non_terminal_payment(self, payment_session):
        """The route only applies to settlement_failed payments."""
        from fastapi import HTTPException

        from coordinator_api.contexts.infrastructure.routers.admin import retry_release

        job_id, payment_id = "job-rb-7", "pay-rb-7"
        _make_job_and_payment(payment_session, job_id, payment_id)

        with pytest.raises(HTTPException) as exc:
            asyncio.run(retry_release(MagicMock(), job_id, payment_session, {"sub": "admin1"}))
        assert exc.value.status_code == 409


@pytest.mark.unit
class TestLockNotSealedRetry:
    """A node HTTP 425 ('escrow lock not sealed yet') is 'not yet', not a failure.

    The lock-seal gate answers 425 with Retry-After until the ESCROW_LOCK is in
    a sealed block. That answer must not consume a release attempt -- otherwise
    a long seal delay (chain stall, slow proposer) burns the bounded retry
    budget and lands the payment in terminal `settlement_failed` while the
    escrow is still safely funded.
    """

    def test_425_does_not_burn_attempt_and_next_call_settles(self, payment_session, monkeypatch):
        job_id, payment_id = "job-425-1", "pay-425-1"
        _make_job_and_payment(
            payment_session,
            job_id,
            payment_id,
            job_state="COMPLETED",
            payment_status="escrowed",
        )
        job = payment_session.get(Job, job_id)
        job.receipt = {"computation_correct": True, "zk_status": "not_required"}
        job.receipt_id = f"r-{job.id}"  # SEC-20: a receipt of record needs a receipt_id
        payment_session.add(job)
        payment_session.commit()

        # Route the real AsyncAITBCHTTPClient through an httpx.MockTransport:
        # the exercise covers raise_for_status + RetryPolicy + the NetworkError
        # wrapping, not a stubbed client. Node answers 425 once, then 200.
        state = {"calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state["calls"] += 1
            if state["calls"] == 1:
                return httpx.Response(
                    425,
                    json={"detail": "escrow lock is not sealed yet"},
                    headers={"Retry-After": "5"},
                    request=request,
                )
            return httpx.Response(200, json={"success": True, "tx_hash": "0xsealed"}, request=request)

        transport = httpx.MockTransport(handler)
        real_async_client = httpx.AsyncClient

        def client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client_factory)

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert (payment.meta_data or {}).get("release_attempts", 0) == 0
        # The first 425 stamps when the deferral streak began -- the clock the
        # time bound counts against.
        first_deferral = payment.meta_data["release_425_first_at"]
        assert datetime.fromisoformat(first_deferral) <= datetime.now(UTC)

        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is True
        payment_session.refresh(payment)
        assert payment.status == "released"
        assert payment.transaction_hash == "0xsealed"
        assert state["calls"] == 2
        # A non-425 outcome (here the settling 200) ends the streak.
        assert "release_425_first_at" not in payment.meta_data


def _held_completed_payment(payment_session, job_id, payment_id, meta=None):
    """Job COMPLETED + escrowed payment + a receipt that passes the ZK gate,
    so the release path reaches the chain call."""
    _make_job_and_payment(
        payment_session,
        job_id,
        payment_id,
        job_state="COMPLETED",
        payment_status="escrowed",
        meta=meta,
    )
    job = payment_session.get(Job, job_id)
    job.receipt = {"computation_correct": True, "zk_status": "not_required"}
    job.receipt_id = f"r-{job.id}"  # SEC-20: a receipt of record needs a receipt_id
    payment_session.add(job)
    payment_session.commit()


def _resp425(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        425,
        json={"detail": "escrow lock is not sealed yet"},
        headers={"Retry-After": "5"},
        request=request,
    )


def _scripted_transport(monkeypatch, script):
    """MockTransport serving scripted items in order: callables make a
    response from the request; Exception instances are raised to the
    client (a transport failure -- no answer received)."""
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        item = script[min(state["calls"], len(script) - 1)]
        state["calls"] += 1
        if isinstance(item, Exception):
            raise item
        return item(request)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return state


@pytest.mark.unit
class TestLockNotSealedDeferralBound:
    """A run of 425s must not suspend the release-attempt budget forever.

    Restoring the budget on every 425 (task 67) fixed the premature
    settlement_failed, but a lock that never seals -- e.g. the lock tx was
    dropped from the mempool -- would otherwise be re-asked every sweep with
    no state change and no alert. Past COORDINATOR_RELEASE_425_MAX_SECONDS the
    restoration stops and the normal attempt cap applies.
    """

    def _always_425(self, monkeypatch):
        _scripted_transport(monkeypatch, [_resp425])

    def test_425_past_the_bound_spends_the_attempt(self, payment_session, monkeypatch):
        """A deferral older than the bound no longer restores the budget."""
        job_id, payment_id = "job-425b-1", "pay-425b-1"
        first_at = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_425_first_at": first_at})
        self._always_425(monkeypatch)

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert payment.meta_data["release_attempts"] == 1
        # The marker keeps the original timestamp -- the streak continues.
        assert payment.meta_data["release_425_first_at"] == first_at

    def test_past_bound_deferral_reaches_settlement_failed(self, payment_session, monkeypatch):
        """Past the bound, persistent 425s burn the cap and go terminal."""
        monkeypatch.setenv("COORDINATOR_RELEASE_MAX_ATTEMPTS", "3")
        job_id, payment_id = "job-425b-2", "pay-425b-2"
        first_at = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_425_first_at": first_at})
        self._always_425(monkeypatch)

        service = PaymentService(payment_session)
        for _ in range(4):
            assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        job = payment_session.get(Job, job_id)
        assert payment.status == "settlement_failed"
        assert job.payment_status == "settlement_failed"
        assert payment.meta_data["release_attempts"] == 3

    def test_inbound_425s_defer_indefinitely_but_stay_counted(self, payment_session, monkeypatch):
        """Inside the bound the budget is restored on every pass -- the marker
        anchors the streak so the bound is still measured from the first 425."""
        monkeypatch.setenv("COORDINATOR_RELEASE_425_MAX_SECONDS", "3600")
        job_id, payment_id = "job-425b-3", "pay-425b-3"
        _held_completed_payment(payment_session, job_id, payment_id)
        self._always_425(monkeypatch)

        service = PaymentService(payment_session)
        for _ in range(3):
            assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        assert payment.status == "escrowed"
        assert (payment.meta_data or {}).get("release_attempts", 0) == 0
        assert payment.meta_data["release_425_first_at"]

    def test_a_non_425_outcome_clears_the_streak(self, payment_session, monkeypatch):
        """A 5xx between 425s ends the deferral: marker clears, attempt spent."""
        job_id, payment_id = "job-425b-4", "pay-425b-4"
        _held_completed_payment(payment_session, job_id, payment_id)
        state = {"calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state["calls"] += 1
            if state["calls"] == 1:
                return httpx.Response(
                    425,
                    json={"detail": "escrow lock is not sealed yet"},
                    headers={"Retry-After": "5"},
                    request=request,
                )
            return httpx.Response(500, json={"detail": "node exploded"}, request=request)

        transport = httpx.MockTransport(handler)
        real_async_client = httpx.AsyncClient

        def client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client_factory)

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.meta_data["release_425_first_at"]

        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment_session.refresh(payment)
        assert "release_425_first_at" not in payment.meta_data
        assert payment.meta_data["release_attempts"] == 1


@pytest.mark.unit
class TestDeferralMarkerLifecycle:
    """The marker may only end on a definitive answer, never on no-answer.

    A 425 streak interrupted by transport failures must keep one clock --
    otherwise intermittent timeouts restart the bound each time and a lock
    that never seals defers the release forever again (the hole Task 77's
    first cut left open). A definitive answer ends it: success, or any HTTP
    response that is not a 425.
    """

    def test_transport_error_keeps_marker_and_clock(self, payment_session, monkeypatch):
        """A connect failure between 425s spends an attempt but does not
        clear or re-stamp the marker."""
        job_id, payment_id = "job-425m-1", "pay-425m-1"
        first_at = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_425_first_at": first_at})
        _scripted_transport(
            monkeypatch,
            [httpx.ReadTimeout("node unreachable"), _resp425],
        )

        service = PaymentService(payment_session)
        # Transport failure: no answer, attempt spent, marker untouched.
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data["release_425_first_at"] == first_at

        # The following 425 still measures elapsed from the ORIGINAL first_at,
        # so 5h < 6h is inside the bound and the budget is restored.
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment_session.refresh(payment)
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data["release_425_first_at"] == first_at

    def test_intermittent_timeouts_do_not_extend_the_bound(self, payment_session, monkeypatch):
        """Past the bound, transport failures interleaved with 425s still
        let the attempt cap run to settlement_failed."""
        monkeypatch.setenv("COORDINATOR_RELEASE_MAX_ATTEMPTS", "3")
        job_id, payment_id = "job-425m-2", "pay-425m-2"
        first_at = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
        _held_completed_payment(payment_session, job_id, payment_id, meta={"release_425_first_at": first_at})
        _scripted_transport(
            monkeypatch,
            [_resp425, httpx.ReadTimeout("flap"), _resp425],
        )

        service = PaymentService(payment_session)
        for _ in range(4):
            assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        job = payment_session.get(Job, job_id)
        assert payment.status == "settlement_failed"
        assert job.payment_status == "settlement_failed"
        assert payment.meta_data["release_attempts"] == 3
        assert payment.meta_data["release_425_first_at"] == first_at

    def test_http_refusal_clears_the_marker(self, payment_session, monkeypatch):
        """A definitive non-425 answer (409) ends the streak."""
        job_id, payment_id = "job-425m-3", "pay-425m-3"
        _held_completed_payment(payment_session, job_id, payment_id)

        def resp409(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                409,
                json={"detail": "escrow lock for job_id is not locked (status=void)"},
                request=request,
            )

        _scripted_transport(monkeypatch, [_resp425, resp409])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.meta_data["release_425_first_at"]
        assert (payment.meta_data or {}).get("release_attempts", 0) == 0

        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment_session.refresh(payment)
        assert "release_425_first_at" not in payment.meta_data
        assert payment.meta_data["release_attempts"] == 1

    def test_transport_error_does_not_stamp_a_marker(self, payment_session, monkeypatch):
        """A payment that only ever saw transport failures has no deferral
        streak to measure -- the marker belongs to 425s only."""
        job_id, payment_id = "job-425m-4", "pay-425m-4"
        _held_completed_payment(payment_session, job_id, payment_id)
        _scripted_transport(monkeypatch, [httpx.ReadTimeout("node unreachable")])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        assert "release_425_first_at" not in (payment.meta_data or {})
        assert payment.meta_data["release_attempts"] == 1


@pytest.mark.unit
class TestDeferralMarkerGuardExits:
    """C14 probe, now a regression test: guard early-returns clear the marker.

    `release_payment` clears `release_425_first_at` on every definitive
    outcome, including the guards between the attempt increment and the
    submit block. While a guard blocks, a surviving marker would keep
    anchoring the streak, so the first 425 after the job recovers would
    count as instantly past-bound and spend an attempt a fresh streak
    restores.

    (The job-missing guard is unreachable by design: `_require_owned_job`
    raises 403 before it, so only the two reachable guards are exercised.)
    """

    @pytest.mark.parametrize(
        "job_state,receipt",
        [
            ("RUNNING", {"computation_correct": True, "zk_status": "not_required"}),
            ("COMPLETED", {"computation_correct": False, "zk_status": "verified"}),
        ],
        ids=["wrong-state", "unattested-receipt"],
    )
    def test_guard_return_clears_the_marker(self, payment_session, job_state, receipt):
        job_id, payment_id = "job-425g-1", "pay-425g-1"
        first_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        _make_job_and_payment(
            payment_session,
            job_id,
            payment_id,
            job_state=job_state,
            payment_status="escrowed",
            meta={"release_425_first_at": first_at},
        )
        job = payment_session.get(Job, job_id)
        job.receipt = receipt
        payment_session.add(job)
        payment_session.commit()

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        # The attempt stays counted -- that part is the guard contract. The
        # probe is that the streak is over: the marker is gone like after any
        # other non-425 outcome.
        assert payment.meta_data["release_attempts"] == 1
        assert "release_425_first_at" not in (payment.meta_data or {})


@pytest.mark.unit
class TestDeferralMarkerMalformed:
    """C14 probe, now a regression test: a corrupt marker fails closed.

    `_release_425_within_bound` parses the marker with `fromisoformat`. A
    parse failure used to fall into the "no streak yet" branch and restamp
    `now` -- fail-open, a corrupted marker buying a fresh bound. Now it
    fails closed: the attempt stays spent and the corrupt value is kept
    as evidence, never silently turned into a fresh timestamp.
    """

    @pytest.mark.parametrize("bad_marker", ["not-a-timestamp", ""], ids=["garbage", "empty-string"])
    def test_malformed_marker_does_not_restart_the_clock(self, payment_session, monkeypatch, bad_marker):
        job_id, payment_id = "job-425x-1", "pay-425x-1"
        _held_completed_payment(
            payment_session,
            job_id,
            payment_id,
            meta={"release_425_first_at": bad_marker},
        )
        _scripted_transport(monkeypatch, [_resp425])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False

        payment = payment_session.get(JobPayment, payment_id)
        # Desired: an untrustworthy marker must not buy a fresh bound -- the
        # attempt stays spent and the corrupt value is either kept as
        # evidence or dropped, never silently restamped.
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data.get("release_425_first_at") in (None, bad_marker)


@pytest.mark.unit
class TestDeferralMarkerOtherExits:
    """The two submit outcomes the marker lifecycle did not pin yet:

    a definitive ``{success:false}`` body on HTTP 200 (answer -> streak
    ends -> marker cleared) and an unexpected exception inside the submit
    guard (no answer -> marker kept, attempt counted).
    """

    def test_success_false_answer_clears_the_marker(self, payment_session, monkeypatch):
        job_id, payment_id = "job-425sf-1", "pay-425sf-1"
        _held_completed_payment(payment_session, job_id, payment_id)

        def resp_unsettled(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"success": False, "message": "release rejected by escrow state"},
                request=request,
            )

        _scripted_transport(monkeypatch, [_resp425, resp_unsettled])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        assert payment.meta_data["release_425_first_at"]
        assert payment.meta_data["release_attempts"] == 0

        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment_session.refresh(payment)
        assert "release_425_first_at" not in payment.meta_data
        assert payment.meta_data["release_attempts"] == 1

    def test_unexpected_error_in_submit_guard_keeps_the_marker(self, payment_session, monkeypatch):
        """A non-network exception inside the try is no answer either: the
        attempt is counted and the marker -- and its clock -- survive."""
        job_id, payment_id = "job-425e-1", "pay-425e-1"
        _held_completed_payment(payment_session, job_id, payment_id)
        _scripted_transport(monkeypatch, [_resp425, RuntimeError("unexpected failure in the submit path")])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment = payment_session.get(JobPayment, payment_id)
        first_at = payment.meta_data["release_425_first_at"]

        assert asyncio.run(service.release_payment("client-1", job_id, payment_id)) is False
        payment_session.refresh(payment)
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data["release_425_first_at"] == first_at


@pytest.mark.unit
class TestHashlessReleaseClaim:
    """S-10: a release answer with no settlement hash is a claim without
    proof. Stamping 'released' on it produced a false-paid row for a job the
    chain never settled. The outcome must be settlement_failed (terminal for
    the sweepers, still inside REFUNDABLE_STATES for the manual path).
    """

    def test_no_tx_hash_marks_settlement_failed(self, payment_session, monkeypatch):
        _held_completed_payment(payment_session, "job-nh-1", "pay-nh-1")
        _scripted_transport(
            monkeypatch,
            [lambda request: httpx.Response(200, json={"success": True}, request=request)],
        )

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", "job-nh-1", "pay-nh-1")) is False

        payment = payment_session.get(JobPayment, "pay-nh-1")
        assert payment.status == "settlement_failed"
        assert payment.transaction_hash is None
        assert payment.released_at is None
        # The hashless answer is a definitive attempt: counted, not deferred.
        assert payment.meta_data["release_attempts"] == 1
        assert payment.meta_data.get("release_blocked_at")
        job = payment_session.get(Job, "job-nh-1")
        assert job.payment_status == "settlement_failed"
        escrow = payment_session.exec(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-nh-1")).first()
        assert escrow is not None and not escrow.is_released

    def test_tx_hash_response_releases_as_before(self, payment_session, monkeypatch):
        _held_completed_payment(payment_session, "job-nh-2", "pay-nh-2")
        _scripted_transport(
            monkeypatch,
            [
                lambda request: httpx.Response(
                    200,
                    json={"success": True, "tx_hash": "0xsealedrelease"},
                    request=request,
                )
            ],
        )

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", "job-nh-2", "pay-nh-2")) is True

        payment = payment_session.get(JobPayment, "pay-nh-2")
        assert payment.status == "released"
        assert payment.transaction_hash == "0xsealedrelease"
        job = payment_session.get(Job, "job-nh-2")
        assert job.payment_status == "released"

    def test_no_hash_row_stays_admin_refundable(self, payment_session, monkeypatch):
        """The S-10 state must remain reachable by the manual refund runbook."""

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "POST" and path.endswith("/release"):
                return httpx.Response(200, json={"success": True}, request=request)
            if request.method == "POST" and path.endswith("/refund"):
                return httpx.Response(200, json={"success": True, "refund_tx_hash": "0xrealrefund"}, request=request)
            return httpx.Response(200, json={"state": "locked"}, request=request)

        _scripted_transport(monkeypatch, [handler])
        _held_completed_payment(payment_session, "job-nh-3", "pay-nh-3")

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", "job-nh-3", "pay-nh-3")) is False
        payment = payment_session.get(JobPayment, "pay-nh-3")
        assert payment.status == "settlement_failed"

        result = asyncio.run(service.refund_payment("client-1", "job-nh-3", "pay-nh-3", "operator refund", is_admin=True))
        assert result is True
        payment_session.refresh(payment)
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrealrefund"


@pytest.mark.unit
class TestInflightLegLogLevel:
    """#4920: an admitted-but-unsealed release leg (the chain's 202 inflight
    answer, #4491) is a normal pending-seal state — WARNING, never ERROR.
    ERROR here fired AITBCJournalErrors on every routine release."""

    @staticmethod
    def _inflight_release(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202,
            json={
                "success": False,
                "inflight": True,
                "contract_id": "ctr-inflight",
                "job_id": "job-if-1",
                "message": "escrow release leg submitted and admitted; settlement pending seal",
                "tx_hash": "0xinflightrelease",
                "settlement_status": "inflight",
                "released_at": None,
            },
            request=request,
        )

    def test_inflight_release_logs_warning_not_error(self, payment_session, monkeypatch, caplog):
        _held_completed_payment(payment_session, "job-if-1", "pay-if-1")
        _scripted_transport(monkeypatch, [self._inflight_release])

        service = PaymentService(payment_session)
        with caplog.at_level(logging.WARNING):
            result = asyncio.run(service.release_payment("client-1", "job-if-1", "pay-if-1"))

        assert result is False
        payment = payment_session.get(JobPayment, "pay-if-1")
        assert payment.status == "escrowed"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("not yet sealed" in r.getMessage() for r in caplog.records)

    def test_unsettled_release_still_logs_error(self, payment_session, monkeypatch, caplog):
        """The real failure shape (settlement_status=unsettled, no inflight
        marker) keeps ERROR — only the pending-seal answer was demoted."""
        _held_completed_payment(payment_session, "job-if-2", "pay-if-2")
        _scripted_transport(
            monkeypatch,
            [
                lambda request: httpx.Response(
                    200,
                    json={
                        "success": False,
                        "contract_id": "ctr-unsettled",
                        "job_id": "job-if-2",
                        "message": "Escrow release could not be settled on-chain; the provider was not paid",
                        "tx_hash": None,
                        "settlement_status": "unsettled",
                    },
                    request=request,
                )
            ],
        )

        service = PaymentService(payment_session)
        with caplog.at_level(logging.WARNING):
            result = asyncio.run(service.release_payment("client-1", "job-if-2", "pay-if-2"))

        assert result is False
        payment = payment_session.get(JobPayment, "pay-if-2")
        assert payment.status == "escrowed"
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("was not settled on-chain" in m for m in errors)


@pytest.mark.unit
class TestReleaseAttemptDurability:
    """#1824: attempt/425-meta writes must be committed on every exit.

    The CAS updates leave the bump pending in the transaction; guard-refusal,
    425-deferral and exception exits used to return without committing, so the
    write died with the session -- META_RELEASE_ATTEMPTS and
    release_425_first_at never persisted and the retry bound / 425 window
    were unreachable. These pins simulate session teardown (rollback +
    expire) after each exit and read the durable state back.
    """

    def test_guard_refusal_attempt_survives_rollback(self, payment_session):
        job_id, payment_id = "job-dur-1", "pay-dur-1"
        _make_job_and_payment(payment_session, job_id, payment_id)  # RUNNING blocks release

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", job_id, payment_id, "t")) is False

        payment_session.rollback()
        payment_session.expire_all()
        payment = payment_session.get(JobPayment, payment_id)
        assert (payment.meta_data or {}).get("release_attempts") == 1

    def test_425_marker_and_restore_survive_rollback(self, payment_session, monkeypatch):
        _held_completed_payment(payment_session, "job-dur-2", "pay-dur-2")
        _scripted_transport(monkeypatch, [_resp425])

        service = PaymentService(payment_session)
        assert asyncio.run(service.release_payment("client-1", "job-dur-2", "pay-dur-2")) is False

        payment_session.rollback()
        payment_session.expire_all()
        payment = payment_session.get(JobPayment, "pay-dur-2")
        assert payment.status == "escrowed"
        # The 425 restores the attempt budget, but the deferral marker is the
        # clock the bound counts against -- both must be durable.
        assert (payment.meta_data or {}).get("release_attempts", 0) == 0
        assert payment.meta_data["release_425_first_at"]

    def test_exception_attempt_survives_rollback(self, payment_session, monkeypatch):
        _held_completed_payment(payment_session, "job-dur-3", "pay-dur-3")
        service = PaymentService(payment_session)
        monkeypatch.setattr(service, "_submit_release", AsyncMock(side_effect=RuntimeError("boom")))

        assert asyncio.run(service.release_payment("client-1", "job-dur-3", "pay-dur-3")) is False

        payment_session.rollback()
        payment_session.expire_all()
        payment = payment_session.get(JobPayment, "pay-dur-3")
        assert (payment.meta_data or {}).get("release_attempts") == 1
