"""#3973 pins — terminal chain verdicts converge without a settle attempt.

Live case 2026-12-03 (mint8): `sw_job_20261203205247_*` sat CANCELED with
payment refund_pending while the escrow was chain-refunded hours earlier
by a manual operator refund on hub. The sweeper's refund pass admits the
row — but every refund_escrow attempt died on 403 settlement auth (the
market service carries no settlement key), got classed as a transient
'not yet', and deferred forever. The mirror never converged even though
the chain truth was one verify_escrow read away.

Both settle paths now read the chain first once a row carries a
settlement-deferral marker — the stuck class. An already-terminal
verdict (released/refunded, tx provably sealed) is adopted directly
and the settle call never fires again. Fresh rows are untouched: the
first settle attempt runs exactly as before, and the deterministic-
refusal machinery keeps owning first-attempt verdict adoption.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_market_job_sweeper import StubRPC, _apply_lifecycle


@pytest.fixture(autouse=True)
async def _clean_job_tables():
    """#3977: same isolation as the #3969 pins — the suite shares one
    throwaway database, so sibling-file residue rows enter these sweeps
    and pollute the ``rpc.refunded == []`` assertions."""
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
        sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context(), min_age_seconds=0)
        yield service, sweeper, rpc


def _key() -> str:
    return "swtest_" + uuid4().hex[:16]


async def _make_job(service, *, state: str, payment_status: str = "escrowed") -> tuple[str, str]:
    key = _key()
    created = await service.create_market_job(
        {
            "service_type": "whisper",
            "buyer_address": "0x" + "11" * 20,
            "provider_address": "0x" + "22" * 20,
            "payload": {"escrow_job_id": key},
            "payment": {"amount": "0.001"},
            # past expiry — the release scan only admits jobs whose
            # expires_at is empty or behind the release cutoff
            "expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        }
    )
    await _apply_lifecycle(
        created["job_id"],
        state=state,
        escrow_contract_id="",
        # backdated past the sweeper min_age gate — the constructor's
        # min_age_seconds=0 is falsy and falls through to the 60s default
        updated_at=(datetime.now(UTC) - timedelta(hours=2)).replace(tzinfo=None),
    )
    if payment_status != "escrowed":
        async with get_session_context() as session:
            job = await session.get(MarketJob, created["job_id"])
            job.payment_status = payment_status
            session.add(job)
            payment = await session.get(MarketJobPayment, job.payment_id)
            payment.status = payment_status
            session.add(payment)
            await session.commit()
    return created["job_id"], key


async def _readback(job_id: str):
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        session.expunge_all()
    return job, payment


def _sealed_tx(rpc, tx_hash: str) -> None:
    rpc.txs[tx_hash] = {"status": "confirmed", "block_height": 12345}


async def _stamp_deferral(job_id: str) -> None:
    """Mark the payment as already settlement-deferred — the stuck-row shape."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        meta = dict(payment.meta_data or {})
        meta["settle_deferral_first_at"] = "2026-12-03T19:58:18+00:00"
        payment.meta_data = meta
        session.add(payment)
        await session.commit()


@pytest.mark.asyncio
async def test_refund_pending_row_adopts_chain_refund_without_settling(sweeper) -> None:
    """The mint8 live shape: CANCELED + refund_pending, chain already refunded."""
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED", payment_status="refund_pending")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "refunded",
        "refunded_amount": "0.001",
        "refund_tx_hash": "0xmanualrefund",
    }
    _sealed_tx(rpc, "0xmanualrefund")

    await sw.sweep_once()

    # the settle attempt never fires — the read alone converged the mirror
    assert rpc.refunded == []
    job, payment = await _readback(job_id)
    assert payment.status == "refunded"
    assert payment.refund_transaction_hash == "0xmanualrefund"
    assert job.state == "REFUNDED"
    assert job.payment_status == "refunded"


@pytest.mark.asyncio
async def test_release_adopts_chain_release_without_settling(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="COMPLETED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "released",
        "released_amount": "0.001",
        "release_tx_hash": "0xmanualrelease",
    }
    _sealed_tx(rpc, "0xmanualrelease")

    await sw.sweep_once()

    assert rpc.released == []
    job, payment = await _readback(job_id)
    assert payment.status == "released"
    assert payment.transaction_hash == "0xmanualrelease"
    assert job.state == "RELEASED"


@pytest.mark.asyncio
async def test_locked_escrow_still_settles_normally(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {"job_id": key, "state": "locked", "amount": "0.001"}

    await sw.sweep_once()

    # the pre-read sees a live escrow and the settle attempt proceeds as before
    assert rpc.refunded == [key]
    job, payment = await _readback(job_id)
    assert payment.status == "refunded"


@pytest.mark.asyncio
async def test_unsealed_verdict_tx_is_not_adopted(sweeper) -> None:
    """A verdict row whose hash never sealed moved no value — settle proceeds."""
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "refunded",
        "refunded_amount": "0.001",
        "refund_tx_hash": "0xdeadhash",
    }
    # no entry in rpc.txs — the hash is not on the chain at all

    await sw.sweep_once()

    assert rpc.refunded == [key]


@pytest.mark.asyncio
async def test_failed_seal_tx_is_not_adopted(sweeper) -> None:
    """status=failed carries a height but moved no value (#3049) — not a verdict."""
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "refunded",
        "refunded_amount": "0.001",
        "refund_tx_hash": "0xfailedtx",
    }
    rpc.txs["0xfailedtx"] = {"status": "failed", "block_height": 12345}

    await sw.sweep_once()

    assert rpc.refunded == [key]


@pytest.mark.asyncio
async def test_missing_verdict_hash_is_not_adopted(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "refunded",
        "refunded_amount": "0.001",
        # no refund_tx_hash at all — the S-8 dead-hash shape
    }

    await sw.sweep_once()

    assert rpc.refunded == [key]


@pytest.mark.asyncio
async def test_opposite_verdict_still_adopts(sweeper) -> None:
    """Reality wins: refund intended but chain says released — adopt released."""
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "released",
        "released_amount": "0.001",
        "release_tx_hash": "0xreleasewon",
    }
    _sealed_tx(rpc, "0xreleasewon")

    await sw.sweep_once()

    assert rpc.refunded == []
    job, payment = await _readback(job_id)
    assert payment.status == "released"
    assert job.state == "RELEASED"


@pytest.mark.asyncio
async def test_absent_escrow_falls_through_to_settle(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    await _stamp_deferral(job_id)
    # no escrow row at all

    await sw.sweep_once()

    # the pre-read finds nothing; the settle path decides (and here succeeds)
    assert rpc.refunded == [key]


@pytest.mark.asyncio
async def test_fresh_row_without_deferral_marker_still_settles_first(sweeper) -> None:
    """The healthy fast path is untouched: no marker, no pre-read — the
    settle attempt fires even when the chain already shows a verdict, and
    the deterministic-refusal machinery owns first-attempt adoption."""
    service, sw, rpc = sweeper
    job_id, key = await _make_job(service, state="CANCELED")
    # deliberately no _stamp_deferral
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "refunded",
        "refunded_amount": "0.001",
        "refund_tx_hash": "0xmanualrefund",
    }
    _sealed_tx(rpc, "0xmanualrefund")

    await sw.sweep_once()

    # the pre-read did not run first — the attempt fired (stub answers success)
    assert rpc.refunded == [key]
