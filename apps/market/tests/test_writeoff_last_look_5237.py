"""#5237: write-off of a pending payment must take one last look at the chain.

The audit (read-only, not reproduced): ``write_off_pending_payment`` closes
a payment as ``expired`` without asking the chain again. It is meant for
payments whose lock could not be found — but if the lock turns up after the
last sweep, the buyer's money is locked while the payment is already closed
in the books, and the sweep does not repair that (it adopts locked escrows
only for payments still ``pending``).

Direction (the auditor's): look up the lock once more inside the command.
Refuse when it is funded. An unclear answer may still be written off —
that is what the command is for.

Done when: a test with a funded lock is refused, and one with an unclear
answer is still written off.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_market_job_sweeper import StubRPC
from .test_sweeper_verdict_adoption_3969 import _make_alias_job, _readback
from .test_expired_still_swept_5150 import _shape_row


@pytest.fixture(autouse=True)
async def _clean_job_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()
    yield


@pytest.fixture
async def harness():
    async with get_session_context() as session:
        service = MarketService(session)
        rpc = StubRPC()
        # the service constructor builds its own client from settings — the
        # pins need the stubbed chain, same wiring the sweeper tests use.
        service._rpc_client = rpc
        yield service, rpc


def _funded_lock(alias: str) -> dict:
    return {
        "job_id": alias,
        "state": "locked",
        "amount": "0.02",
        "buyer": "0x" + "11" * 20,
        "provider": "0x" + "22" * 20,
    }


@pytest.mark.asyncio
async def test_p1_funded_lock_refuses_the_write_off(harness) -> None:
    """ATTACK — the done-when verbatim: the lock turned up after the last
    sweep, funded and locked. The write-off must REFUSE — pre-fix it closes
    the payment as expired while the buyer's money sits locked on-chain,
    and nothing ever repairs the books."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    rpc.escrow_rows[alias] = _funded_lock(alias)
    _, payment = await _readback(job_id)

    with pytest.raises((ValueError, TypeError), match=""):
        await service.write_off_pending_payment(payment.id, reason="chain probe inconclusive for 48h", operator="op-test")

    _, payment = await _readback(job_id)
    assert payment.status == "pending", (
        f"WRITE-OFF CLOSED OVER A FUNDED LOCK — the buyer's money is locked while the books say "
        f"expired (status: {payment.status})"
    )
    assert not (payment.meta_data or {}).get("write_off"), "a refused write-off must not even stamp the ledger record"


@pytest.mark.asyncio
async def test_p2_unclear_answer_still_writes_off(harness) -> None:
    """The done-when's other half: the probe itself fails — an unclear
    answer. The command exists exactly for rows whose lock lookup never
    resolves, so the operator's write-off still lands."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)

    async def _broken_verify(key):
        raise ConnectionError("node unreachable")

    rpc.verify_escrow = _broken_verify
    _, payment = await _readback(job_id)
    result = await service.write_off_pending_payment(
        payment.id, reason="chain probe inconclusive for 48h; no funds ever moved", operator="op-test"
    )
    assert result, "an unclear last-look must not block the resolution the command exists for"
    _, payment = await _readback(job_id)
    assert payment.status == "expired", f"write-off did not terminalize on an unclear answer: {payment.status}"
    assert (payment.meta_data or {}).get("write_off", {}).get("operator") == "op-test"


@pytest.mark.asyncio
async def test_p3_absent_lock_still_writes_off(harness) -> None:
    """CONTROL: the command's core case — the lock provably never existed.
    A clean absent answer writes off exactly as before."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)
    result = await service.write_off_pending_payment(payment.id, reason="no funds ever moved", operator="op-test")
    assert result
    _, payment = await _readback(job_id)
    assert payment.status == "expired", f"the absent-lock path must be unchanged: {payment.status}"


@pytest.mark.asyncio
async def test_p4_terminal_verdict_does_not_refuse(harness) -> None:
    """CONTROL: a terminal chain verdict (released/refunded) is not funded
    money — the write-off is not the verdict-adoption path's business, and
    refusing here would dead-end the operator again."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    row = _funded_lock(alias)
    row["state"] = "released"
    row["release_tx_hash"] = "0xreleasedchain"
    rpc.escrow_rows[alias] = row
    _, payment = await _readback(job_id)
    result = await service.write_off_pending_payment(
        payment.id, reason="verdict already settled elsewhere", operator="op-test"
    )
    assert result, "a terminal verdict is not funded money — the write-off must proceed"
    _, payment = await _readback(job_id)
    assert payment.status == "expired"
