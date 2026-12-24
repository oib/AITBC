"""#5176 pins — a dispute ruling for the provider must have effect even when
the job expires or the buyer cancels around it.

Pre-fix the ruling answered 200 and meant nothing outside COMPLETED jobs:
expiry/cancel flipped the payment to refund_pending regardless of the open
dispute or the stored ruling, and the refund pass paid the buyer. Post-fix:

- the dispute freeze covers the lifecycle too — no expiry and no buyer
  cancel while a dispute is open (the auditor's direction 1)
- the ruling is stored and the sweeper follows it (direction 2): a
  provider ruling keeps the payment on the release rail through expiry
  and cancel, and the release pass settles ruled jobs even outside
  COMPLETED — the operator's adjudication is exactly the evidence the
  expiry-is-unfinished heuristic lacks
- a ruling that cannot be carried out is refused with an error, not 200
  (direction 3)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_market_job_sweeper import StubRPC

BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20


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


def _sweeper(rpc: StubRPC) -> MarketJobSweeper:
    return MarketJobSweeper(
        rpc_client=rpc,
        batch_size=50,
        refund_grace_seconds=0,
        min_age_seconds=0,
        session_factory=lambda: get_session_context(),
    )


async def _seed(
    tag: str,
    *,
    state: str = "RUNNING",
    payment_status: str = "escrowed",
    expired: bool = True,
    disputed: bool = False,
    provider_confirmed: bool = False,
) -> str:
    """Direct-row seed in the dispute harness's shape: an escrowed payment
    the passes can act on, expiry one hour in the past unless disabled."""
    job_id = f"job_5176_{tag}"
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session_context() as session:
        payment = MarketJobPayment(
            id=f"pay_{tag}",
            job_id=job_id,
            amount=Decimal("1.0"),
            status=payment_status,
            escrowed_at=now - timedelta(hours=2) if payment_status == "escrowed" else None,
        )
        payload: dict[str, Any] = {"cid": "QmTest"}
        if provider_confirmed:
            payload["provider_confirmed"] = True
        job = MarketJob(
            id=job_id,
            buyer_address=BUYER,
            provider_address=PROVIDER,
            service_type="ipfs",
            state=state,
            offer_id="offer_x",
            payload=payload,
            payment_id=payment.id,
            payment_status=payment_status,
            expires_at=(now - timedelta(hours=1)) if expired else (now + timedelta(hours=1)),
        )
        if disputed:
            job.disputed_at = now - timedelta(minutes=30)
            job.dispute_reason = "buyer claims non-delivery"
        # the audit scenario's jobs are hours old — backdate updated_at past
        # the sweeper's 60s min_age gate so the refund pass can act without
        # test-time waiting (the established harness's _age_job shape).
        job.updated_at = now - timedelta(hours=1)
        session.add(payment)
        session.add(job)
        await session.commit()
    return job_id


def _plant_chain(rpc: StubRPC, job_id: str) -> None:
    """The honest chain shape for every scenario: the escrow really is
    locked on chain — the dispute is about who it belongs to, not whether
    it exists."""
    rpc.escrow_rows[job_id] = {"state": "locked", "amount": "1.0", "buyer": BUYER, "provider": PROVIDER}


async def _age(job_id: str) -> None:
    """Backdate updated_at past the 60s min_age gate — production sweeps are
    minutes apart, so any row the refund pass settles has always aged; the
    in-test writes (resolve, expiry) bump it and the aging restores the
    honest cadence."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        job.updated_at = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None)
        session.add(job)
        await session.commit()


async def _fields(job_id: str) -> tuple[MarketJob, MarketJobPayment]:
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        return job, payment


async def _resolve(job_id: str, resolution: str) -> dict[str, Any]:
    async with get_session_context() as session:
        svc = MarketService(session)
        return await svc.resolve_market_job_dispute(job_id, resolution)


async def _open_dispute(job_id: str) -> None:
    async with get_session_context() as session:
        svc = MarketService(session)
        await svc.dispute_market_job(job_id, "buyer claims non-delivery")


# ---------- controls — the auditor's non-bold rows must not change ----------


@pytest.mark.asyncio
async def test_c1_completed_ruled_provider_pays_provider() -> None:
    """C1 — control: a completed job ruled for the provider pays the
    provider, exactly as before."""
    job_id = await _seed("c1", state="COMPLETED", disputed=True)
    await _resolve(job_id, "provider")
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
    assert rpc.released == [job_id], f"control broke: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_c2_completed_ruled_buyer_pays_buyer() -> None:
    """C2 — control: a completed job ruled for the buyer pays the buyer
    (#2852's adjudicated refund, unchanged)."""
    job_id = await _seed("c2", state="COMPLETED", disputed=True)
    await _resolve(job_id, "buyer")
    await _age(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
    assert rpc.refunded == [job_id], f"control broke: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.released == []


@pytest.mark.asyncio
async def test_c3_no_dispute_expiry_still_refunds_buyer() -> None:
    """C3 — control: an undisputed running job that expires still refunds
    the buyer — the freeze is dispute-scoped, not a general expiry change."""
    job_id = await _seed("c3", state="RUNNING", disputed=False)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.refunded == ["job_5176_c3"], f"control broke: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.released == []


# ---------- the auditor's three bold rows ----------


@pytest.mark.asyncio
async def test_p1_expiry_clock_stops_during_open_dispute_then_ruling_pays_provider() -> None:
    """P1 — bold row 1: pre-fix the job expired while the dispute was open,
    the payment flipped to refund_pending, and the buyer was paid whatever
    the ruling said. Post-fix the expiry pass leaves a disputed job alone;
    once ruled for the provider, expiry may proceed but the payment stays
    on the release rail, and the release pass pays the provider."""
    job_id = await _seed("p1", state="RUNNING", disputed=True)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    sweeper = _sweeper(rpc)

    # while the dispute is open the expiry clock is frozen too — several
    # passes, the job stays RUNNING and the payment stays escrowed
    for _ in range(2):
        await sweeper.sweep_once()
    job, payment = await _fields(job_id)
    assert job.state == "RUNNING", f"the job expired under an open dispute: {job.state}"
    assert payment.status == "escrowed"
    assert rpc.refunded == [] and rpc.released == []

    # ruled for the provider — the payment must reach the provider even
    # though the job then expires unfinished
    await _resolve(job_id, "provider")
    await _age(job_id)
    for _ in range(3):
        await sweeper.sweep_once()
        await _age(job_id)
    assert rpc.released == [job_id], f"the provider ruling had no effect: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_p2_ruled_first_expires_after_still_pays_provider() -> None:
    """P2 — bold row 2: ruled for the provider first, the job expires
    afterwards. Pre-fix the expiry flip rerouted the money to the buyer
    anyway. Post-fix the stored ruling binds: expiry does not flip the
    payment, and the extended release pass settles the ruled job."""
    job_id = await _seed("p2", state="RUNNING", disputed=True)
    await _resolve(job_id, "provider")
    job, _ = await _fields(job_id)
    receipt = job.receipt or {}
    assert receipt.get("_dispute_resolution") == "provider", "the provider ruling was never stored"

    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.released == [job_id], f"post-ruling expiry voided it: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []
    job, payment = await _fields(job_id)
    assert payment.status == "released"


@pytest.mark.asyncio
async def test_p3_buyer_cannot_cancel_during_open_dispute() -> None:
    """P3 — bold row 3: pre-fix the buyer cancelled mid-dispute and the
    payment flipped away before the ruling. Post-fix the cancel itself is
    refused while a dispute is open — the dispute must resolve first —
    and the provider ruling then pays the provider."""
    # the audit row is a live-running job; past-expiry seeds the same shape
    # the dispute realistically happens in (delivery overdue) and lets the
    # post-ruling expiry+release chain complete in sweep time
    job_id = await _seed("p3", state="RUNNING", disputed=True)
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(ValueError, match="dispute"):
            await svc.cancel_market_job(job_id, "changed my mind")
    job, payment = await _fields(job_id)
    assert job.state == "RUNNING" and payment.status == "escrowed", "the refused cancel still moved something"

    await _resolve(job_id, "provider")
    await _age(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.released == [job_id], f"released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []


# ---------- the refusal contract and the reversal ----------


@pytest.mark.asyncio
async def test_p4_ruling_for_provider_on_refunded_payment_is_refused() -> None:
    """P4 — the auditor's direction 3: a ruling that cannot be carried out
    must not answer 200. Once the buyer already has the money, adjudicating
    for the provider is a lie — the service raises instead."""
    job_id = await _seed("p4", state="EXPIRED", payment_status="refunded", disputed=True)
    async with get_session_context() as session:
        payment = await session.get(MarketJobPayment, "pay_p4")
        payment.status = "refunded"
        await session.commit()
    with pytest.raises(ValueError, match="already refunded"):
        await _resolve(job_id, "provider")


@pytest.mark.asyncio
async def test_p5_ruling_for_buyer_on_released_payment_is_refused() -> None:
    """P5 — the symmetric lie: the provider already has the money, a buyer
    ruling cannot undo a sealed release."""
    job_id = await _seed("p5", state="COMPLETED", payment_status="released", disputed=True)
    async with get_session_context() as session:
        payment = await session.get(MarketJobPayment, "pay_p5")
        payment.status = "released"
        await session.commit()
    with pytest.raises(ValueError, match="already released"):
        await _resolve(job_id, "buyer")


@pytest.mark.asyncio
async def test_p6_dispute_on_expired_job_ruled_provider_reverses_and_pays() -> None:
    """P6 — the reversal: a dispute opened on an already-expired job (the
    payment is already refund_pending) can still be carried out — the
    refund has not executed. The ruling CASes the payment back onto the
    escrowed rail and the extended release pass pays the provider."""
    job_id = await _seed("p6", state="EXPIRED", payment_status="escrowed", disputed=False)
    # expiry already flipped the payment before the dispute — the exact
    # legacy/race shape the reversal exists for
    async with get_session_context() as session:
        payment = await session.get(MarketJobPayment, "pay_p6")
        payment.status = "refund_pending"
        job = await session.get(MarketJob, job_id)
        job.payment_status = "refund_pending"
        await session.commit()
    await _open_dispute(job_id)
    await _resolve(job_id, "provider")

    job, payment = await _fields(job_id)
    assert payment.status == "escrowed", f"the ruling did not reverse the flip: {payment.status}"
    await _age(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.released == [job_id], f"released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_p7_dispute_on_expired_job_ruled_buyer_still_refunds() -> None:
    """P7 — regression control: the #2852 buyer-adjudication on an expired
    job is untouched — refund_pending stays refund_pending and the refund
    pass pays the buyer."""
    job_id = await _seed("p7", state="EXPIRED", payment_status="escrowed", disputed=False)
    async with get_session_context() as session:
        payment = await session.get(MarketJobPayment, "pay_p7")
        payment.status = "refund_pending"
        job = await session.get(MarketJob, job_id)
        job.payment_status = "refund_pending"
        await session.commit()
    await _open_dispute(job_id)
    await _resolve(job_id, "buyer")
    await _age(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.refunded == [job_id], f"released={rpc.released} refunded={rpc.refunded}"
    assert rpc.released == []


@pytest.mark.asyncio
async def test_p8_undisputed_cancel_still_refunds_buyer() -> None:
    """P8 — control: without a dispute the buyer cancel still works exactly
    as before — the freeze is dispute-scoped, not a general cancel change."""
    job_id = await _seed("p8", state="RUNNING", disputed=False, expired=False)
    async with get_session_context() as session:
        svc = MarketService(session)
        await svc.cancel_market_job(job_id, "changed my mind")
    job, payment = await _fields(job_id)
    assert job.state == "CANCELED" and payment.status == "refund_pending"
    await _age(job_id)
    rpc = StubRPC()
    _plant_chain(rpc, job_id)
    for _ in range(3):
        await _sweeper(rpc).sweep_once()
        await _age(job_id)
    assert rpc.refunded == [job_id], f"released={rpc.released} refunded={rpc.refunded}"
    assert rpc.released == []


@pytest.mark.asyncio
async def test_p9_lazy_expire_also_frozen_during_dispute() -> None:
    """P9 — the access-token path's lazy expiry is the second expiry rail:
    it must freeze under an open dispute exactly like the sweeper pass,
    or a buyer checking their token mid-dispute flips the payment before
    the ruling."""
    job_id = await _seed("p9", state="RUNNING", disputed=True)
    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)
        await svc._lazy_expire_job(job)
        await session.commit()
    job, payment = await _fields(job_id)
    assert job.state == "RUNNING", f"the lazy expiry fired under an open dispute: {job.state}"
    assert payment.status == "escrowed"

    # and once the dispute clears, the same path expires normally — the
    # freeze is dispute-scoped, not an expiry removal
    await _resolve(job_id, "provider")
    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)
        await svc._lazy_expire_job(job)
        await session.commit()
    job, payment = await _fields(job_id)
    assert job.state == "EXPIRED", f"expiry did not resume after the dispute cleared: {job.state}"
    # the stored ruling binds here too: expired, but the payment stayed
    # on the release rail
    assert payment.status == "escrowed", f"the lazy expiry flipped a ruled payment: {payment.status}"
