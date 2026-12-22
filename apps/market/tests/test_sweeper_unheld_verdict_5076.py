"""#5076 pins — terminal chain verdicts adopt for pending/expired payments.

Live reconciliation 22 Dec: 16 marketplace_job_payments rows read pending
(12) or expired (4) although the chain holds a confirmed ESCROW_RELEASE for
the job. `_adopt_locked_pending_payments` adopts a pending payment only
while its escrow reads LOCKED; `_adopt_chain_verdicts` scans only escrowed
payments. A pending payment whose escrow was settled by another rail
matches neither scan and stays pending forever — the mirror claims money
nowhere while the chain says the escrow released. The sweep now adopts the
proven terminal verdict for pending and expired payments too — without
arming the refund path #3968 guards against (token_only rows still never
adopt), and only behind the strict first-binding proof a never-escrowed
row needs: party+amount binding, the alias lock proof, and a settlement
tx sealed for money.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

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
async def _clean_job_tables():
    """Same shared-database hygiene as the #3969 pin suite — whole-sweep
    assertions start from empty job tables."""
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


async def _make_job(
    service,
    *,
    state: str,
    payment_status: str = "pending",
    payload_extra: dict | None = None,
) -> str:
    """A job whose payment stays unheld (pending by construction, or flipped
    expired the way the dead-end paths would have left it)."""
    payload = {"cid": "QmTest"}
    if payload_extra:
        payload.update(payload_extra)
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
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        job.state = state
        job.payment_status = payment_status
        session.add(job)
        payment = await session.get(MarketJobPayment, job.payment_id)
        payment.status = payment_status
        session.add(payment)
        await session.commit()
    return job_id


def _released_row(job_id: str, tx: str = "0xverdict_release") -> dict:
    return {
        "job_id": job_id,
        "state": "released",
        "amount": "1.0",
        "released_amount": "1.0",
        "release_tx_hash": tx,
        "buyer": BUYER,
        "provider": PROVIDER,
    }


def _refunded_row(job_id: str, tx: str = "0xverdict_refund") -> dict:
    return {
        "job_id": job_id,
        "state": "refunded",
        "amount": "1.0",
        "refunded_amount": "1.0",
        "refund_tx_hash": tx,
        "buyer": BUYER,
        "provider": PROVIDER,
    }


def _seal(rpc: StubRPC, tx: str) -> None:
    rpc.txs[tx] = {"status": "confirmed", "block_height": 12345}


async def _readback(job_id: str):
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        session.expunge_all()
    return job, payment


@pytest.mark.asyncio
async def test_p1_pending_payment_released_verdict_adopts(sweeper) -> None:
    """The auditor's core shape: a pending payment on an EXPIRED job whose
    escrow released on another rail. Pre-fix the mirror reads pending
    forever."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED")
    rpc.escrow_rows[job_id] = _released_row(job_id)
    _seal(rpc, "0xverdict_release")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "released", f"mirror still claims {payment.status} although the chain released"
    assert payment.transaction_hash == "0xverdict_release"
    assert payment.released_amount == Decimal("1.0")
    assert job.payment_status == "released"
    # pure mirroring — never a settlement attempt against the chain
    assert rpc.released == []
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_p2_pending_payment_refunded_verdict_adopts(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED")
    rpc.escrow_rows[job_id] = _refunded_row(job_id)
    _seal(rpc, "0xverdict_refund")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "refunded", f"mirror still claims {payment.status} although the chain refunded"
    assert payment.refund_transaction_hash == "0xverdict_refund"
    assert payment.refunded_amount == Decimal("1.0")
    assert job.payment_status == "refunded"


@pytest.mark.asyncio
async def test_p3_expired_payment_verdict_adopts(sweeper) -> None:
    """The auditor's expired shape: the dead-end wrote expired during an
    absence window, but the chain says the escrow released — expired rows
    scan too and leave their status only through a proven verdict."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED", payment_status="expired")
    rpc.escrow_rows[job_id] = _released_row(job_id)
    _seal(rpc, "0xverdict_release")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "released", f"expired mirror never corrected: {payment.status}"
    assert job.payment_status == "released"


@pytest.mark.asyncio
async def test_p4_completed_job_pending_payment_full_lifecycle(sweeper) -> None:
    """The auditor's COMPLETED shape (`ai_job_003c85ac…`): a COMPLETED job's
    pending payment adopts the full terminal lifecycle verdict — the same
    write the escrowed verdict path makes."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="COMPLETED")
    rpc.escrow_rows[job_id] = _released_row(job_id)
    _seal(rpc, "0xverdict_release")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "released"
    assert job.state == "RELEASED", f"lifecycle never settled: {job.state}"
    assert job.payment_status == "released"
    assert job.tx_hash == "0xverdict_release"


@pytest.mark.asyncio
async def test_p5_unsealed_verdict_never_adopts(sweeper) -> None:
    """The S-8 dead-hash guard: a terminal-looking row whose settlement tx
    is missing/failed is not proof money moved — the mirror stays put."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED")
    rpc.escrow_rows[job_id] = _released_row(job_id)
    rpc.txs["0xverdict_release"] = {"status": "failed", "block_height": 12345}

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "pending"
    assert job.payment_status == "pending"


@pytest.mark.asyncio
async def test_p6_foreign_verdict_never_adopts(sweeper) -> None:
    """A terminal escrow whose parties do not match is a foreign row
    squatting on the key — never this payment's verdict."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED")
    row = _released_row(job_id)
    row["buyer"] = "0x" + "99" * 20
    rpc.escrow_rows[job_id] = row
    _seal(rpc, "0xverdict_release")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "pending"


@pytest.mark.asyncio
async def test_p7_token_only_row_never_adopts(sweeper) -> None:
    """#3968 inheritance: a token_only row aliases a foreign escrow that
    settles on its own rail — its verdict is not this payment's money, and
    adopting must never arm anything for these rows."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="EXPIRED", payload_extra={"token_only": True})
    rpc.escrow_rows[job_id] = _released_row(job_id)
    _seal(rpc, "0xverdict_release")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "pending"


@pytest.mark.asyncio
async def test_p8_locked_escrow_still_adopts_escrowed(sweeper) -> None:
    """Regression control: the pre-existing locked-adoption is untouched."""
    service, sw, rpc = sweeper
    job_id = await _make_job(service, state="RUNNING")
    rpc.escrow_rows[job_id] = {
        "job_id": job_id,
        "state": "locked",
        "amount": "1.0",
        "buyer": BUYER,
        "provider": PROVIDER,
    }

    counts = await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    assert counts["adopted"] == 1


@pytest.mark.asyncio
async def test_p9_permanent_rows_never_starve_the_scan(sweeper) -> None:
    """Expired rows never leave the scan on their own (a genuinely absent
    escrow probes forever), so the scan must rotate: with batch_size=1 both
    a permanent row and a later verdict-carrying row are probed within two
    sweeps, and the verdict adopts."""
    service, _, rpc = sweeper
    sw = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context(), batch_size=1)
    permanent_id = await _make_job(service, state="EXPIRED", payment_status="expired")
    verdict_id = await _make_job(service, state="EXPIRED", payment_status="expired")
    # permanent row: escrow absent — never leaves the scan
    rpc.escrow_rows[verdict_id] = _released_row(verdict_id)
    _seal(rpc, "0xverdict_release")

    probed: set[str] = set()
    original_verify = rpc.verify_escrow

    async def counting_verify(key):
        probed.add(key)
        return await original_verify(key)

    rpc.verify_escrow = counting_verify
    adopted = False
    for _ in range(4):
        await sw.sweep_once()
        _, payment = await _readback(verdict_id)
        adopted = adopted or payment.status == "released"

    assert permanent_id in probed and verdict_id in probed, f"scan starved: probed {probed}"
    assert adopted, "the verdict row behind the permanent row never adopted"


@pytest.mark.asyncio
async def test_p10_alias_bound_verdict_adopts_with_lock_proof(sweeper) -> None:
    """The auditor's `ataskmkt_*` shape: an alias-bound escrow whose signed
    lock names this market job — the refunded verdict adopts."""
    service, sw, rpc = sweeper
    alias = "atask_pin_" + datetime.now(UTC).strftime("%H%M%S%f")
    job_id = await _make_job(service, state="EXPIRED", payload_extra={"escrow_job_id": alias})
    row = _refunded_row(alias)
    row["lock_tx_hash"] = "0xlock_" + alias
    rpc.escrow_rows[alias] = row
    rpc.txs["0xlock_" + alias] = {"payload": {"market_job_id": job_id}}
    _seal(rpc, "0xverdict_refund")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "refunded", f"alias verdict never adopted: {payment.status}"
    assert job.payment_status == "refunded"


@pytest.mark.asyncio
async def test_p11_alias_verdict_without_lock_proof_never_adopts(sweeper) -> None:
    """The binding is the pin-confirm proof: a lock naming another job makes
    the alias an unverified caller claim — no adoption."""
    service, sw, rpc = sweeper
    alias = "atask_pin_foreign_" + datetime.now(UTC).strftime("%H%M%S%f")
    job_id = await _make_job(service, state="EXPIRED", payload_extra={"escrow_job_id": alias})
    row = _refunded_row(alias)
    row["lock_tx_hash"] = "0xlock_" + alias
    rpc.escrow_rows[alias] = row
    rpc.txs["0xlock_" + alias] = {"payload": {"market_job_id": "some_other_job"}}
    _seal(rpc, "0xverdict_refund")

    await sw.sweep_once()

    job, payment = await _readback(job_id)
    assert payment.status == "pending"
