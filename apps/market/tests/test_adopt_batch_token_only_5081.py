"""#5081 pins — token_only rows must be excluded from the adoption scan query.

`_adopt_locked_pending_payments` scans pending/expired payments in batches
of `batch_size`. token_only rows (agent-task shop tokens, #3968) can never
adopt, dead-end, or mirror a verdict — the in-loop early return keeps them
correct, but they NEVER leave the scan set: every batch they occupy slots
the keyset rotation must work around, and every sweep re-processes them.
The auditor showed the slots can be filled on purpose with nothing but a
user-tier market API key — enough token_only rows crowd genuine locked
adoptions out of every batch. Exclusion must happen in the query itself:
a python-side skip still consumes batch slots because the limit applies
before the loop, and an in-loop skip still pays the per-row processing cost
every sweep forever.
"""

from __future__ import annotations

import pytest

from sqlalchemy import delete, update

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_market_job_sweeper import StubRPC

BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20


@pytest.fixture(autouse=True)
async def _clean_job_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()
    yield


@pytest.fixture
async def svc():
    async with get_session_context() as session:
        yield MarketService(session)


def _sweeper(rpc: StubRPC, batch_size: int) -> MarketJobSweeper:
    return MarketJobSweeper(rpc_client=rpc, batch_size=batch_size, session_factory=lambda: get_session_context())


async def _make_job(service, *, token_only: bool | None = None, payment_status: str = "pending") -> str:
    payload: dict = {"cid": "QmTest"}
    if token_only is not None:
        payload["token_only"] = token_only
        if token_only:
            payload["escrow_job_id"] = "atask_foreign_x"
    created = await service.create_market_job(
        {
            "service_type": "ipfs",
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "payload": payload,
            "payment": {"amount": "1.0"},
        }
    )
    job_id = created["job_id"]
    if payment_status != "pending":
        async with get_session_context() as session:
            job = await session.get(MarketJob, job_id)
            payment = await session.get(MarketJobPayment, job.payment_id)
            payment.status = payment_status
            session.add(payment)
            await session.commit()
    return job_id


async def _rewrite_payment_id(job_id: str, new_id: str) -> None:
    """Deterministic scan ordering: payment ids are uuid4-hex, so the keyset
    batch order is random unless the pin controls it."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        old_id = job.payment_id
        await session.execute(update(MarketJobPayment).where(MarketJobPayment.id == old_id).values(id=new_id))
        await session.execute(update(MarketJob).where(MarketJob.id == job_id).values(payment_id=new_id))
        await session.commit()


def _locked_row() -> dict:
    return {"state": "locked", "amount": "1.0", "buyer": BUYER, "provider": PROVIDER}


async def test_p1_token_only_rows_never_consume_batch_slots(svc) -> None:
    """The defect shape: batch_size=2, three permanent token_only rows sorting
    first, then two genuine locked rows behind them. Post-fix a single sweep
    adopts both real rows; pre-fix the batch is all token_only rows and the
    first sweep adopts nothing — the throughput tax the auditor described."""
    rpc = StubRPC()
    sw = _sweeper(rpc, batch_size=2)
    for i in range(3):
        tj = await _make_job(svc, token_only=True)
        await _rewrite_payment_id(tj, f"0000000000000000000000000000000{i + 1}")
        rpc.escrow_rows["atask_foreign_x"] = _locked_row()  # foreign lock, exactly the #3968 shape
    locked_ids = []
    for i in range(2):
        lj = await _make_job(svc)
        await _rewrite_payment_id(lj, f"0000000000000000000000000000000{i + 4}")
        rpc.escrow_rows[lj] = _locked_row()
        locked_ids.append(lj)

    counts = await sw.sweep_once()

    assert counts["adopted"] == 2, (
        f"first sweep adopted {counts['adopted']} of 2 genuine locked rows — token_only rows consumed the batch slots"
    )


async def test_p2_normal_locked_row_still_adopts(svc) -> None:
    """Both-ways control: the exclusion must not touch ordinary rows — a
    pending payment backed by a locked escrow still flips to escrowed."""
    rpc = StubRPC()
    sw = _sweeper(rpc, batch_size=50)
    job_id = await _make_job(svc)
    rpc.escrow_rows[job_id] = _locked_row()

    counts = await sw.sweep_once()

    assert counts["adopted"] == 1
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "escrowed"
        assert job.payment_status == "escrowed"


async def test_p3_explicit_false_token_only_scans_normally(svc) -> None:
    """Both-ways control: the JSON clause must be value-sensitive, not
    key-sensitive — token_only=false means an ordinary row and must scan.
    Binds the classic JSON-null trap: a clause like IS FALSE would silently
    drop every row missing the key (P2 dies with it)."""
    rpc = StubRPC()
    sw = _sweeper(rpc, batch_size=50)
    job_id = await _make_job(svc, token_only=False)
    rpc.escrow_rows[job_id] = _locked_row()

    counts = await sw.sweep_once()

    assert counts["adopted"] == 1, "a token_only=false row is an ordinary row and must adopt"


async def test_p4_token_only_rows_never_processed_across_sweeps(svc, monkeypatch) -> None:
    """The permanent re-scan tax: pre-fix every sweep re-processes every
    token_only row (the in-loop early return fires inside the adoption
    attempt). Post-fix the query never selects them — zero processing even
    across repeated sweeps. Together with P1 this binds query-level
    exclusion: an after-limit python skip fails P1, an in-loop skip fails
    this pin."""
    rpc = StubRPC()
    sw = _sweeper(rpc, batch_size=50)
    token_ids = set()
    for _ in range(2):
        tj = await _make_job(svc, token_only=True)
        token_ids.add(tj)

    processed: list[str] = []
    original = MarketJobSweeper._adopt_one_pending_payment

    async def spy(self, session, job, payment, now_naive):
        processed.append(job.id)
        return await original(self, session, job, payment, now_naive)

    monkeypatch.setattr(MarketJobSweeper, "_adopt_one_pending_payment", spy)

    for _ in range(3):
        await sw.sweep_once()

    leaked = [j for j in processed if j in token_ids]
    assert not leaked, f"token_only rows processed {len(leaked)} times across 3 sweeps (pre-fix: every sweep)"


async def test_p5_expired_token_only_rows_excluded_too(svc) -> None:
    """The scan covers expired rows beside pending (#5076) — the exclusion
    must bind the whole scan, not just the pending branch. Same starvation
    shape as P1 with the permanent rows in expired state."""
    rpc = StubRPC()
    sw = _sweeper(rpc, batch_size=2)
    for i in range(3):
        tj = await _make_job(svc, token_only=True, payment_status="expired")
        await _rewrite_payment_id(tj, f"0000000000000000000000000000000{i + 1}")
    for i in range(2):
        lj = await _make_job(svc)
        await _rewrite_payment_id(lj, f"0000000000000000000000000000000{i + 4}")
        rpc.escrow_rows[lj] = _locked_row()

    counts = await sw.sweep_once()

    assert counts["adopted"] == 2, (
        f"first sweep adopted {counts['adopted']} of 2 genuine locked rows — expired token_only rows consumed the batch slots"
    )
