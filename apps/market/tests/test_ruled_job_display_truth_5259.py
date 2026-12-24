"""#5259 AUDIT-MKT-RULING-JOB-ROW-STAYS-ESCROWED-1 — after a ruling for the
provider an expired or cancelled job keeps showing the money as held.

The #5176 machinery moves the money correctly for ruled-expired jobs (its
pins prove the payment row reaches released) — but the release terminal
write CASes the job row on state == COMPLETED alone, so for EXPIRED ruled
jobs the job-row write silently never lands: job.payment_status stays
"escrowed" forever, the exact "keeps showing the money as held" the audit
reads on the job detail surface. The #5176 pins never assert the job row —
that blindness is why the hole survived. The refund path's terminal CAS
admits its full SELECTable state set (#2852); the release side never
received the same treatment when #5176 widened its admission.

For ruled-cancelled jobs it is worse: the cancel path honours the ruling at
flip-time but then writes receipt={"reason": ...} — a wholesale replacement
erasing _dispute_resolution. The sweeper's ruled clause reads NULL ever
after and the refund pass eventually pays the BUYER — the inversion the
ruling exists to prevent.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_dispute_ruling_effect_5176 import (
    _age,
    _fields,
    _plant_chain,
    _resolve,
    _seed,
    _sweeper,
)
from .test_market_job_sweeper import StubRPC


@pytest.fixture(autouse=True)
async def _clean_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()
    yield
    # #5259: clean up after too — the pre-fix release terminal write never
    # completed for ruled rows, so leaking them was invisible; post-fix they
    # settle for real and the next file's sweep counts them (the
    # expired-refund invariant's released == 0 read exactly that).
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()


async def _cancel(job_id: str) -> Any:
    async with get_session_context() as session:
        svc = MarketService(session)
        return await svc.cancel_market_job(job_id, reason="buyer_requested")


async def test_p1_ruled_expired_job_row_stops_showing_the_money_as_held():
    """The audit's exact words: after the release settles, the job row must
    not keep showing the money as held. Pre-fix the payment row reaches
    released (the 5176 pins prove it) while job.payment_status stays
    escrowed forever — the terminal CAS requires COMPLETED."""
    job_id = await _seed("p1", state="RUNNING", disputed=True)
    await _resolve(job_id, "provider")
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    job, payment = await _fields(job_id)
    assert payment.status == "released", "control: the money itself must move (5176-verified)"
    assert job.payment_status == "released", (
        f"the job row keeps showing the money as held: state={job.state} payment_status={job.payment_status}"
    )
    assert job.state == "RELEASED"


async def test_p2_cancel_after_ruling_preserves_the_ruling_evidence():
    """The receipt write in the cancel path must not erase the stored
    ruling — the ruling is money-routing evidence, not decoration."""
    job_id = await _seed("p2", state="RUNNING", expired=False, disputed=True)
    await _resolve(job_id, "provider")
    await _cancel(job_id)
    job, _ = await _fields(job_id)
    assert job.state == "CANCELED"
    assert (job.receipt or {}).get("_dispute_resolution") == "provider", (
        f"the cancel write erased the ruling: receipt={job.receipt}"
    )


async def test_p3_ruled_then_cancelled_pays_the_provider_not_the_buyer():
    """End-to-end: dispute ruled for the provider, buyer cancels after —
    the money must reach the provider. Pre-fix the erased ruling drops the
    row off the release rail and the refund pass pays the buyer — the exact
    inversion the ruling exists to prevent."""
    job_id = await _seed("p3", state="RUNNING", expired=False, disputed=True)
    await _resolve(job_id, "provider")
    await _cancel(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.released == [job_id], f"released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []
    job, payment = await _fields(job_id)
    assert payment.status == "released"
    assert job.payment_status == "released"


async def test_p4_unruled_cancel_still_refunds_the_buyer():
    """Control: without any ruling the cancel path is unchanged — the money
    refunds the buyer and the job row says so."""
    job_id = await _seed("p4", state="RUNNING", expired=False)
    await _cancel(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.refunded == [job_id]
    assert rpc.released == []
    job, payment = await _fields(job_id)
    assert payment.status == "refunded"
    assert job.payment_status == "refunded"


async def test_p5_unruled_expired_display_stays_truthful():
    """Control: the ordinary expiry-refund path's display was already
    truthful (refund terminal CAS admits EXPIRED) and must stay so."""
    job_id = await _seed("p5", state="RUNNING")
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    job, payment = await _fields(job_id)
    assert payment.status == "refunded"
    assert job.payment_status == "refunded"
