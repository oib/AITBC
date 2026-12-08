"""#3969 pins — the sweeper adopts terminal chain verdicts it never drove.

Live case 2026-12-03: `agent-task hire` alias jobs (`ataskmkt_*` market rows
bound to `atask_*` coordinator escrows via payload["escrow_job_id"]) sat
QUEUED with payment_status=escrowed while the coordinator sweep refunded
the chain escrow out from under them — the buyer was repaid on-chain and
the market mirror still claims escrowed forever, because QUEUED/RUNNING
jobs enter neither the release nor the refund pass. The sweeper now scans
exactly those rows and adopts a terminal chain verdict into the payment
mirror. QUEUED/RUNNING lifecycle state is untouched and nothing re-settles.
COMPLETED rows are scanned too (#4478): their normal release pass can be
gated behind a far-future expiry, so a proven terminal chain verdict adopts
the terminal settlement lifecycle state immediately instead of leaving the
mirror escrowed until the grace period ends.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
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
    """#3977: the suite shares one throwaway database, so a sweep here also
    scans residue rows from sibling files (test_market_job_sweeper leaves
    escrowed payments on terminal jobs, which the refund pass settles —
    polluting ``rpc.refunded == []``). These pins assert on the whole
    sweep, so each one starts from empty job tables."""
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
        sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context())
        yield service, sweeper, rpc


def _alias_key() -> str:
    return "atask_test_" + uuid4().hex[:16]


async def _make_alias_job(service, *, expires_in_seconds: int | None = None) -> tuple[str, str]:
    """A QUEUED agent-task alias job with an escrowed payment — the phantom shape.

    Unique alias key per job: the suite shares one database, and rows keyed
    identically would adopt in each other's sweeps.
    """
    alias = _alias_key()
    data = {
        "service_type": "whisper",
        "buyer_address": "0x" + "11" * 20,
        "provider_address": "0x" + "22" * 20,
        "payload": {"escrow_job_id": alias},
        "payment": {"amount": "0.02"},
    }
    if expires_in_seconds is not None:
        data["expires_at"] = (datetime.now(UTC) + timedelta(seconds=expires_in_seconds)).isoformat()
    created = await service.create_market_job(data)
    await _apply_lifecycle(created["job_id"], state="QUEUED", escrow_contract_id="")
    return created["job_id"], alias


async def _readback(job_id: str):
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        session.expunge_all()
    return job, payment


@pytest.mark.asyncio
async def test_refunded_chain_verdict_is_adopted_without_resettling(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.escrow_rows[alias] = {
        "job_id": alias,
        "state": "refunded",
        "refunded_amount": "0.02",
        "refund_tx_hash": "0xrefundchain",
        "buyer": "0x" + "11" * 20,
        "provider": "0x" + "22" * 20,
    }

    counts = await sw.sweep_once()

    assert counts["verdicts_adopted"] == 1
    # pure mirroring — never a second settlement attempt against the chain
    assert rpc.refunded == []
    assert rpc.released == []
    job, payment = await _readback(job_id)
    assert payment.status == "refunded"
    assert payment.refund_transaction_hash == "0xrefundchain"
    assert payment.meta_data["verdict_adopted_from_chain"] == "refunded"
    assert payment.meta_data["verdict_adoption_escrow_key"] == alias
    assert job.payment_status == "refunded"
    # lifecycle untouched — expiry owns the QUEUED job
    assert job.state == "QUEUED"


@pytest.mark.asyncio
async def test_released_chain_verdict_is_adopted(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.escrow_rows[alias] = {
        "job_id": alias,
        "state": "released",
        "released_amount": "0.02",
        "release_tx_hash": "0xreleasechain",
    }

    counts = await sw.sweep_once()

    assert counts["verdicts_adopted"] == 1
    job, payment = await _readback(job_id)
    assert payment.status == "released"
    assert payment.transaction_hash == "0xreleasechain"
    assert job.payment_status == "released"
    assert job.state == "QUEUED"


@pytest.mark.asyncio
async def test_locked_escrow_is_left_alone(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.escrow_rows[alias] = {
        "job_id": alias,
        "state": "locked",
        "amount": "0.02",
        "buyer": "0x" + "11" * 20,
        "provider": "0x" + "22" * 20,
    }

    counts = await sw.sweep_once()

    assert counts["verdicts_adopted"] == 0
    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    assert job.payment_status == "escrowed"


@pytest.mark.asyncio
async def test_absent_escrow_never_rewrites_the_mirror(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    # no chain row at all — absence is ambiguous and must fail closed
    counts = await sw.sweep_once()
    assert counts["verdicts_adopted"] == 0
    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_rpc_failure_never_rewrites_the_mirror(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)

    async def boom(key):
        raise ConnectionError("rpc down")

    rpc.verify_escrow = boom
    counts = await sw.sweep_once()
    assert counts["verdicts_adopted"] == 0
    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_completed_released_chain_verdict_adopts_before_release_grace(sweeper) -> None:
    """#4478 live shape: a COMPLETED metered job whose expiry/grace is still
    in the future is outside the release scan, but a manual chain release has
    already moved the money. The sweeper must adopt that terminal verdict now —
    payment mirror, amount, hash, and terminal lifecycle state — without
    firing a second release."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service, expires_in_seconds=7200)
    await _apply_lifecycle(job_id, state="COMPLETED", escrow_contract_id="")
    rpc.escrow_rows[alias] = {
        "job_id": alias,
        "state": "released",
        "released_amount": "0.001944",
        "release_tx_hash": "0xmanualrelease",
    }
    rpc.txs["0xmanualrelease"] = {"status": "confirmed", "block_height": 12345}

    counts = await sw.sweep_once()

    assert counts["verdicts_adopted"] == 1
    assert counts["released"] == 0
    assert rpc.released == []
    assert rpc.refunded == []
    job, payment = await _readback(job_id)
    assert payment.status == "released"
    assert payment.transaction_hash == "0xmanualrelease"
    assert payment.released_amount == Decimal("0.001944")
    assert payment.meta_data["verdict_adopted_from_chain"] == "released"
    assert payment.meta_data["verdict_adoption_escrow_key"] == alias
    assert job.payment_status == "released"
    assert job.state == "RELEASED"
    assert job.tx_hash == "0xmanualrelease"


@pytest.mark.asyncio
async def test_completed_terminal_verdict_requires_sealed_hash(sweeper) -> None:
    """A terminal-looking escrow row without a landed settlement hash is not
    proof that money moved; the mirror stays unchanged rather than adopting a
    dead-hash verdict."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service, expires_in_seconds=7200)
    await _apply_lifecycle(job_id, state="COMPLETED", escrow_contract_id="")
    rpc.escrow_rows[alias] = {"job_id": alias, "state": "refunded", "refunded_amount": "0.02"}

    counts = await sw.sweep_once()

    assert counts["verdicts_adopted"] == 0
    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    assert job.payment_status == "escrowed"
    assert job.state == "COMPLETED"
