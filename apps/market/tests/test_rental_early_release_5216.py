"""#5216 AUDIT-MKT-RENTAL-EARLY-RELEASE-1: a provider may only release a rental at the end of the paid time.

The auditor's reproduction: a 30-day rental, the provider confirms, waits out
the 24h buyer-acceptance window of #1976 — 25 hours in — and signs the release
itself. The full price pays out and the buyer loses access for the remaining
29 paid days (#2322: a paid-out escrow no longer gives access), with no way
back because the escrow is already spent.

Operator decision (24 Dec 2026, verbatim "Record it"): a provider may only
release the payment for a rental ITSELF once the paid rental time is over —
the job's ``expires_at``, which ``market host`` sets to the booked days. The
24h acceptance window still governs every non-rental job; the buyer's own
release, the operator release and the sweeper's settlement are untouched.

Pins:

* P1  the auditor's reproduction — 30d rental, window passed, 29 paid days left: refused
* P2  after ``expires_at`` the provider's own release pays (once)
* P3  the buyer's own release stays immediate mid-rental (control)
* P4  the operator release stays immediate mid-rental (control)
* P5  a non-rental job keeps the 24h rule — release after the window passes (control)
* P6  a non-rental job inside the window is still held (control)
* P7  a rental whose paid-time end is unreadable fails closed even past the window
* P8  a non-rental job with a far-future expires_at still follows the 24h rule —
      the rental rule does not leak into other jobs (control)
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.storage import get_session_context

from .test_market_settle_party_sig import _settle_signature, stub_escrow_rpc  # noqa: F401
from .test_provider_release_window_1976 import _release, user_tier  # noqa: F401

pytestmark = pytest.mark.asyncio


def _uid() -> str:
    return uuid4().hex[:8]


async def _seed_job(
    *,
    service_type: str = "ipfs",
    confirmed_hours_ago: float = 25.0,
    expires_in_hours: float | None = 29 * 24.0,
) -> tuple[str, str, str]:
    """Return (job_id, buyer_key, provider_key) with an escrowed payment.

    ``confirmed_hours_ago`` writes the provider's attestation timestamp into
    the payload so the 24h acceptance window is already past at 25h — the
    auditor's exact reproduction shape. ``expires_in_hours=None`` models a
    rental row whose settlement clock is unreadable.
    """
    from aitbc.crypto.crypto import derive_ethereum_address

    buyer_key, provider_key = "0x" + "11" * 32, "0x" + "22" * 32
    now = datetime.now(UTC).replace(tzinfo=None)
    confirmed_at = now - timedelta(hours=confirmed_hours_ago)
    async with get_session_context() as session:
        job_id = f"job_5216_{_uid()}"
        payment = MarketJobPayment(
            job_id=job_id,
            amount=Decimal("5.0"),
            status="escrowed",
            escrowed_at=now,
        )
        session.add(payment)
        await session.flush()
        session.add(
            MarketJob(
                id=job_id,
                buyer_address=derive_ethereum_address(buyer_key),
                provider_address=derive_ethereum_address(provider_key),
                service_type=service_type,
                state="RUNNING",
                offer_id="offer_x",
                payload={
                    "provider_confirmed": True,
                    "provider_confirmed_at": confirmed_at.isoformat(),
                    "days": 30,
                },
                payment_id=payment.id,
                payment_status="escrowed",
                expires_at=(now + timedelta(hours=expires_in_hours)) if expires_in_hours is not None else None,
            )
        )
        await session.commit()
    return job_id, buyer_key, provider_key


async def _state(job_id: str) -> tuple[str | None, str | None]:
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id) if job and job.payment_id else None
        return (job.state if job else None, payment.status if payment else None)


@pytest.fixture
def inert_sweepers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the app's background sweepers from settling the fixture job.

    P2 seeds a job whose paid time is already over — exactly what the job
    sweeper expires on sight. The pin's subject is the release GATE (the
    auditor's "by its own release" half); the sweeper's own settlement at
    expiry is the other half the auditor names and is pinned in the
    #5166/#5168 sweeper suites.
    """
    from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper
    from market_service.services.market_job_sweeper import MarketJobSweeper

    async def _noop(self: object) -> None:
        return None

    monkeypatch.setattr(IpfsRentalSweeper, "start", _noop)
    monkeypatch.setattr(IpfsRentalSweeper, "stop", _noop)
    monkeypatch.setattr(MarketJobSweeper, "start", _noop)
    monkeypatch.setattr(MarketJobSweeper, "stop", _noop)


class TestRentalEarlyRelease:
    async def test_p1_provider_release_at_25h_of_30d_rental_is_refused(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        """The auditor's reproduction verbatim: window passed, 29 paid days left."""
        job_id, _, provider_key = await _seed_job()
        r = await _release(job_id, provider_key)
        assert r.status_code == 403
        body = r.json()
        assert "paid rental time" in body["error"]
        # the disclosed opening is the end of the paid time, not confirm+24h
        async with get_session_context() as session:
            job = await session.get(MarketJob, job_id)
            want = job.expires_at.replace(microsecond=0).isoformat()
        got = body["release_opens_at"].replace("+00:00", "").replace("Z", "")
        assert got[:16] == want[:16]
        # nothing moved — the buyer's access, keyed off the unpaid escrow, stands
        assert await _state(job_id) == ("RUNNING", "escrowed")

    async def test_p2_provider_release_after_paid_time_pays(self, stub_escrow_rpc, user_tier, inert_sweepers) -> None:  # noqa: F811
        job_id, _, provider_key = await _seed_job(expires_in_hours=-1.0)
        r = await _release(job_id, provider_key)
        assert r.status_code == 200
        assert r.json()["state"] == "RELEASED"

    async def test_p3_buyer_release_mid_rental_stays_immediate(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        job_id, buyer_key, _ = await _seed_job()
        r = await _release(job_id, buyer_key)
        assert r.status_code == 200

    async def test_p4_operator_release_mid_rental_stays_immediate(self, stub_escrow_rpc) -> None:  # noqa: F811
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id, _, _ = await _seed_job()
        with TestClient(app) as client:
            r = client.post(f"/v1/market/jobs/{job_id}/release", json={})
        assert r.status_code == 200

    async def test_p5_non_rental_release_after_window_still_allowed(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        job_id, _, provider_key = await _seed_job(service_type="compute", expires_in_hours=None)
        r = await _release(job_id, provider_key)
        assert r.status_code == 200

    async def test_p6_non_rental_release_inside_window_still_held(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        job_id, _, provider_key = await _seed_job(service_type="compute", confirmed_hours_ago=1.0, expires_in_hours=None)
        r = await _release(job_id, provider_key)
        assert r.status_code == 403
        assert "buyer-acceptance window" in r.json()["error"]

    async def test_p7_rental_with_unreadable_paid_time_end_fails_closed(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        job_id, _, provider_key = await _seed_job(expires_in_hours=None)
        r = await _release(job_id, provider_key)
        assert r.status_code == 403
        assert await _state(job_id) == ("RUNNING", "escrowed")

    async def test_p8_non_rental_with_far_future_expiry_keeps_24h_rule(self, stub_escrow_rpc, user_tier) -> None:  # noqa: F811
        job_id, _, provider_key = await _seed_job(service_type="compute", expires_in_hours=29 * 24.0)
        r = await _release(job_id, provider_key)
        assert r.status_code == 200
