"""#5150: an expired payment must not spin in the dead-end path forever.

Live incident (hub, since 22 Dec): payment on a terminal job errors
every 5 minutes — "deferred Ns past the bound; escrow row absent but
lock lookup failed (unknown, not absent) — still pending" — although
the row is already ``expired``. The mechanism: #5076's verdict scan
deliberately re-selects expired rows, but the pre-#5076 dead-end path
treats every scanned row as pending — re-stamps the deferral marker,
re-probes past the bound, and its terminal write is CAS-gated on
``pending`` so it can never complete for a row already expired. Eternal
spin, no resolution path.

Asks: (1) the dead-end must not treat expired rows as pending;
(2) bounded escalation for unknown lock lookups — the row surfaces for
operator resolution instead of spinning eternally; (3) a ledger-first
write-off command, never raw db edits.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_job_sweeper import (
    META_SETTLE_DEFERRAL_FIRST_AT,
    MarketJobSweeper,
)
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_market_job_sweeper import StubRPC
from .test_sweeper_verdict_adoption_3969 import _make_alias_job, _readback


@pytest.fixture(autouse=True)
async def _clean_job_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()
    yield


@pytest.fixture
async def sweeper():
    async with get_session_context() as session:
        service = MarketService(session)
        rpc = StubRPC()
        sw = MarketJobSweeper(
            rpc_client=rpc,
            session_factory=lambda: get_session_context(),
            settle_max_seconds=3600,
        )
        yield service, sw, rpc


async def _shape_row(job_id: str, *, state: str, payment_status: str, deferral_age_seconds: float | None) -> None:
    """Force the job/payment into the exact shape the pin needs."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        job.state = state
        payment.status = payment_status
        if payment_status == "pending":
            payment.escrowed_at = None
        meta = dict(payment.meta_data or {})
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        if deferral_age_seconds is not None:
            meta[META_SETTLE_DEFERRAL_FIRST_AT] = (datetime.now(UTC) - timedelta(seconds=deferral_age_seconds)).isoformat()
        payment.meta_data = meta
        await session.commit()


@pytest.mark.asyncio
async def test_expired_row_does_not_enter_the_dead_end(sweeper, caplog) -> None:
    """ATTACK (the live incident): an expired row on a terminal job with
    no escrow. The dead-end must not touch it — no meta rewrite, no
    error loop; the scan probes for verdicts only."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    # No deferral marker on the row: the dead-end's FIRST engagement with
    # an expired row is already the bug — it stamps the marker (the
    # re-write the #5076 pin's surviving intent forbids) and the next
    # bound-crossing starts the error loop the CAS can never end.
    await _shape_row(job_id, state="EXPIRED", payment_status="expired", deferral_age_seconds=None)
    with caplog.at_level(logging.ERROR):
        await sw.sweep_once()
    job, payment = await _readback(job_id)
    assert payment.status == "expired"
    assert META_SETTLE_DEFERRAL_FIRST_AT not in (payment.meta_data or {}), (
        "the dead-end stamped an expired row — the first step of the eternal-spin mechanism"
    )
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, f"expired row still errors in the sweep: {[r.getMessage()[:120] for r in errors]}"


@pytest.mark.asyncio
async def test_unknown_lookup_past_escalation_bound_surfaces_once_and_goes_quiet(sweeper, caplog) -> None:
    """ATTACK (ask 2): a genuinely pending row whose lock lookups keep
    failing unknown must escalate — surfaced for operator resolution —
    not probe-and-error every sweep forever. Past the escalation bound:
    stamped once, one loud log, then quiet."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    # deferral far past the escalation bound (settle 3600, escalation a multiple of it)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    with caplog.at_level(logging.WARNING):
        await sw.sweep_once()
    _, payment = await _readback(job_id)
    meta = payment.meta_data or {}
    assert meta.get("operator_resolution_needed"), "the row was not surfaced for operator resolution — it just keeps spinning"
    first_logs = len([r for r in caplog.records if r.levelno >= logging.WARNING])
    assert first_logs >= 1, "the escalation must be loud exactly once"
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await sw.sweep_once()
    second_logs = len([r for r in caplog.records if r.levelno >= logging.WARNING])
    assert second_logs == 0, f"escalated row keeps logging every sweep: {second_logs} warnings"


@pytest.mark.asyncio
async def test_pending_row_within_investigation_window_still_proves(sweeper) -> None:
    """CONTROL: the phantom-proof machinery between the settle bound and
    the escalation bound is unchanged — a proven phantom expires the
    payment, exactly as #4558 established."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "expired", f"proven phantom no longer expires: {payment.status}"
    assert not (payment.meta_data or {}).get("operator_resolution_needed")


@pytest.mark.asyncio
async def test_write_off_records_evidence_then_flips(sweeper) -> None:
    """ATTACK (ask 3): the operator resolution is a ledger-first command
    — the write-off decision (operator, reason, time) is recorded in the
    payment meta BEFORE the status flips, never a raw db edit."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)
    result = await service.write_off_pending_payment(
        payment.id,
        reason="chain probe inconclusive for 48h; no funds ever moved",
        operator="op-test",
    )
    assert result, "the write-off command refused a pending row"
    _, payment = await _readback(job_id)
    assert payment.status == "expired", f"write-off did not terminalize: {payment.status}"
    record = (payment.meta_data or {}).get("write_off")
    assert isinstance(record, dict), f"no ledger record in the meta: {payment.meta_data}"
    assert record.get("reason") == "chain probe inconclusive for 48h; no funds ever moved"
    assert record.get("operator") == "op-test"
    assert record.get("written_off_at")


@pytest.mark.asyncio
async def test_write_off_requires_a_reason(sweeper) -> None:
    """CONTROL: a write-off without a reason is refused — the ledger
    entry is the point."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await _shape_row(job_id, state="EXPIRED", payment_status="pending", deferral_age_seconds=86400 * 2)
    _, payment = await _readback(job_id)
    with pytest.raises((ValueError, TypeError)):
        await service.write_off_pending_payment(payment.id, reason="", operator="op-test")
    _, payment = await _readback(job_id)
    assert payment.status == "pending", "a refused write-off must not move the row"


@pytest.mark.asyncio
async def test_write_off_refuses_an_escrowed_row(sweeper) -> None:
    """CONTROL: an escrowed payment is real locked money — never
    write-off-able; the command exists for rows whose lock never
    provably existed."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    # _make_alias_job leaves the payment escrowed — exactly the control shape.
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    with pytest.raises((ValueError, TypeError)):
        await service.write_off_pending_payment(payment.id, reason="r", operator="op-test")
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"
