"""#5082 pins — a completed job whose acceptance window never opened must not
be released by the reconciler.

``deadline_passed`` treats a missing deadline as expired — a deliberate
legacy-row choice from when the window feature landed. But the sweeper is
the only consumer, and the result is that any payment in ``pending_acceptance``
whose window was never stamped (upgraded legacy rows, lost metadata) is
released to the provider on the very next sweep: the customer gets ZERO
acceptance window — exactly the review pause the whole mechanism exists for,
silently skipped for the rows that most look like they need it.

Desired behaviour (pinned here): when the sweeper meets a held payment with
no deadline, it *opens* the window now — stamps the deadline from this
moment with the job's own window length — and leaves the money locked. The
customer gets the same window every other customer gets; the provider is
paid one window later, never sooner than the honest path.
"""

from datetime import UTC, datetime, timedelta

import pytest
from coordinator_api.contexts.payments import acceptance
from coordinator_api.contexts.payments.acceptance import PENDING_ACCEPTANCE
from coordinator_api.contexts.payments.services.acceptance_sweeper import AcceptanceSweeper
from coordinator_api.contexts.payments.services.payments import PaymentService

# helpers mirrored from test_acceptance_window.py — test modules are not a
# package, so they cannot be imported across files


@pytest.fixture
def job_service(db_session):
    from coordinator_api.contexts.infrastructure.services.jobs import JobService

    return JobService(db_session)


class _KeepOpen:
    """Hand the sweeper the test session without letting it close it."""

    def __init__(self, session):
        self._session = session

    def __enter__(self):
        return self._session

    def __exit__(self, *exc_info):
        return False


def _completed_job(job_service, db_session, *, payment_status="escrowed", constraints=None):
    """A completed, paid-for job with a JobPayment behind it."""
    from decimal import Decimal

    from coordinator_api.models import JobPayment
    from coordinator_api.schemas import JobCreate

    req = JobCreate(
        payload={"type": "inference", "prompt": "test prompt"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = job_service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("5"),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data={"provider_address": "0x" + "a" * 40},
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.state = "COMPLETED"
    job.completed_at = datetime.now(UTC)
    job.payment_id = payment.id
    job.payment_status = payment_status
    if constraints is not None:
        job.constraints = constraints
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job, payment


@pytest.mark.asyncio
async def test_unopened_window_is_opened_not_released(db_session, job_service, monkeypatch):
    """Attack pin: pending_acceptance with no deadline in meta — the sweeper
    must stamp a fresh window and hold, not release."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "3600")
    job, payment = _completed_job(job_service, db_session, payment_status=PENDING_ACCEPTANCE)
    payment.status = PENDING_ACCEPTANCE
    payment.meta_data = {"provider_address": "0x" + "a" * 40}  # no deadline — never opened
    db_session.add(payment)
    db_session.commit()

    releases: list[str] = []

    async def record_release(self, client_id, job_id, payment_id, reason=None):
        # recording rather than raising: the sweeper deliberately treats
        # AssertionError as an ops failure and swallows it, so a tripwire
        # raise would be invisible here
        releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_release)
    before = datetime.now(UTC)
    counts = await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()

    assert releases == []
    assert counts["released"] == 0
    assert counts["expired"] == 0
    # the window is now open: a deadline stamped from this sweep, one window out
    db_session.expire_all()
    payment = db_session.get(type(payment), payment.id)
    deadline = acceptance.deadline_from(payment.meta_data)
    assert deadline is not None
    assert before + timedelta(seconds=3600) <= deadline <= datetime.now(UTC) + timedelta(seconds=3600)
    assert payment.status == PENDING_ACCEPTANCE


@pytest.mark.asyncio
async def test_opened_window_releases_after_it_expires(db_session, job_service, monkeypatch):
    """The recovery shape end to end: first sweep opens the missing window,
    and once that window genuinely expires a later sweep releases — the
    provider is paid exactly one window later, never sooner."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "60")
    job, payment = _completed_job(job_service, db_session, payment_status=PENDING_ACCEPTANCE)
    payment.status = PENDING_ACCEPTANCE
    payment.meta_data = {"provider_address": "0x" + "a" * 40}
    db_session.add(payment)
    db_session.commit()

    first_releases: list[str] = []

    async def record_first(self, client_id, job_id, payment_id, reason=None):
        first_releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_first)
    sweeper = AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session))
    await sweeper.run_once()
    assert first_releases == []  # the opening sweep must not release

    # now the stamped deadline genuinely passes...
    db_session.expire_all()
    payment = db_session.get(type(payment), payment.id)
    meta = dict(payment.meta_data)
    meta["acceptance_deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    payment.meta_data = meta
    db_session.add(payment)
    db_session.commit()

    released: list[str] = []

    async def fake_release(self, client_id, job_id, payment_id, reason=None):
        released.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", fake_release)
    counts = await sweeper.run_once()
    assert released == [job.id]
    assert counts["released"] == 1


@pytest.mark.asyncio
async def test_expired_window_still_releases_normally(db_session, job_service, monkeypatch):
    """Control: a properly opened-and-expired window is untouched by the fix."""
    job, payment = _completed_job(job_service, db_session, payment_status=PENDING_ACCEPTANCE)
    payment.status = PENDING_ACCEPTANCE
    payment.meta_data = acceptance.opened_window(payment.meta_data, 0, now=datetime.now(UTC) - timedelta(seconds=5))
    db_session.add(payment)
    db_session.commit()

    released: list[str] = []

    async def fake_release(self, client_id, job_id, payment_id, reason=None):
        released.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", fake_release)
    counts = await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()
    assert released == [job.id]
    assert counts["released"] == 1


@pytest.mark.asyncio
async def test_opened_window_uses_the_jobs_own_window_length(db_session, job_service, monkeypatch):
    """The reconciler-opened window honours the per-job window, not just the
    operator default."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_MAX_SECONDS", "7200")
    job, payment = _completed_job(
        job_service, db_session, payment_status=PENDING_ACCEPTANCE, constraints={"acceptance_window_seconds": 1200}
    )
    payment.status = PENDING_ACCEPTANCE
    payment.meta_data = {"provider_address": "0x" + "a" * 40}
    db_session.add(payment)
    db_session.commit()

    releases: list[str] = []

    async def record_release(self, client_id, job_id, payment_id, reason=None):
        releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_release)
    before = datetime.now(UTC)
    await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()
    assert releases == []

    db_session.expire_all()
    payment = db_session.get(type(payment), payment.id)
    deadline = acceptance.deadline_from(payment.meta_data)
    assert deadline is not None
    assert before + timedelta(seconds=1200) <= deadline <= datetime.now(UTC) + timedelta(seconds=1200)
