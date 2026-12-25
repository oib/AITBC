"""#5269: the write-off must not close a payment the sweep adopted mid-look.

Audit (AUDIT-MKT-WRITE-OFF-OVERWRITES-ADOPTION-1): ``write_off_pending_payment``
reads ``pending``, waits on the chain answer, then writes ``expired``
unconditionally. If the sweep finds the lock during that wait it CASes the
payment to ``escrowed`` — and the command overwrites it. The money is locked
on-chain, the payment says expired, the job says escrowed, and the sweep
only looks at pending payments, so nothing repairs the split. The helper
built for exactly this — ``_cas_payment_status`` — sits unused in the same
class.

Done when:
  - the write-off only succeeds if the payment is still pending at the
    moment it is saved, otherwise it refuses
  - a test lets the sweep take over the payment during the last look

Pins:
  p1  ATTACK — the sweep adopts the payment (pending -> escrowed) while the
      last look is in flight; the write-off must REFUSE and the row must
      stay escrowed, ledger record absent
  p2  CONTROL — no takeover: the unclear-answer write-off lands exactly as
      before (the command's core case is unchanged)
  p3  the refusal is honest about the winner: the error names the state the
      payment is actually in, not a generic failure
"""

from __future__ import annotations

import pytest
from sqlalchemy import update

from market_service.domain.market import MarketJobPayment
from market_service.storage import get_session_context

from .test_writeoff_last_look_5237 import harness, _clean_job_tables  # noqa: F401
from .test_expired_still_swept_5150 import _shape_row
from .test_sweeper_verdict_adoption_3969 import _make_alias_job, _readback


async def _sweep_adopts_during_probe(service, payment_id: str) -> None:
    """What the sweep does when it finds the lock mid-look: CAS the payment
    to escrowed in its own session — the honest concurrent-write shape."""
    async with get_session_context() as sweep_session:
        await sweep_session.execute(
            update(MarketJobPayment)
            .where(MarketJobPayment.id == payment_id, MarketJobPayment.status == "pending")
            .values(status="escrowed")
            .execution_options(synchronize_session=False)
        )
        await sweep_session.commit()


@pytest.mark.asyncio
async def test_p1_sweep_adoption_during_the_last_look_refuses_the_write_off(harness) -> None:  # noqa: F811
    """ATTACK — the audit's exact row: the look comes back unclear, but while
    it was in flight the sweep found the lock and adopted the payment. The
    write-off must lose the race and REFUSE — pre-fix it overwrites the
    adoption and the books split from the chain for good."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)
    payment_id = payment.id

    async def _probe_with_takeover(key):
        await _sweep_adopts_during_probe(service, payment_id)
        raise ConnectionError("node unreachable — the unclear answer the command exists for")

    rpc.verify_escrow = _probe_with_takeover

    with pytest.raises((ValueError, TypeError)):
        await service.write_off_pending_payment(payment.id, reason="chain probe inconclusive for 48h", operator="op-test")

    _, payment = await _readback(job_id)
    assert payment.status == "escrowed", (
        f"WRITE-OFF OVERWROTE THE SWEEP'S ADOPTION — the payment says {payment.status!r} "
        "while the money is locked on-chain, and nothing repairs it"
    )
    assert not (payment.meta_data or {}).get("write_off"), "a refused write-off must not stamp the ledger record"


@pytest.mark.asyncio
async def test_p2_no_takeover_writes_off_exactly_as_before(harness) -> None:  # noqa: F811
    """CONTROL: the unclear-answer path with no concurrent adoption — the
    command's core case must be byte-identical in outcome."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)

    async def _broken_verify(key):
        raise ConnectionError("node unreachable")

    rpc.verify_escrow = _broken_verify
    result = await service.write_off_pending_payment(
        payment.id, reason="probe inconclusive; no funds moved", operator="op-test"
    )
    assert result
    _, payment = await _readback(job_id)
    assert payment.status == "expired", f"the no-race path must be unchanged: {payment.status}"
    assert (payment.meta_data or {}).get("write_off", {}).get("operator") == "op-test"


@pytest.mark.asyncio
async def test_p3_the_refusal_names_the_winning_state(harness) -> None:  # noqa: F811
    """The operator reading the refusal must learn WHAT happened — the error
    names the state the payment is actually in now."""
    service, rpc = harness
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)
    payment_id = payment.id

    async def _probe_with_takeover(key):
        await _sweep_adopts_during_probe(service, payment_id)
        raise ConnectionError("node unreachable")

    rpc.verify_escrow = _probe_with_takeover

    with pytest.raises((ValueError, TypeError)) as excinfo:
        await service.write_off_pending_payment(payment.id, reason="probe inconclusive", operator="op-test")
    assert "escrowed" in str(excinfo.value), f"the refusal must name the winning state: {excinfo.value}"
