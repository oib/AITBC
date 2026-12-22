"""#4558 pins — the verdict-adoption scan escapes never-existent escrows.

Live case 2026-12-11: node2's marketplace DB carried a Dec-3 test batch —
escrowed payments backing escrows that never existed on chain. QUEUED/
RUNNING jobs enter neither settle pass, and the verdict-adoption scan
skipped absent escrows as ambiguous with no bound, so the rows scanned
(and 404-polled) forever. The scan now stamps the shared deferral marker
on the first absent answer; past ``settle_max_seconds`` one chain-level
lock lookup decides: a proven phantom (no sealed ESCROW_LOCK anywhere)
expires the payment — no funds ever moved, so expiry rewrites no money —
while a sealed lock or a failed lookup keeps it escrowed, resolving the
prune/never-existed ambiguity in favour of the funds.
"""

from __future__ import annotations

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
        sweeper = MarketJobSweeper(
            rpc_client=rpc,
            session_factory=lambda: get_session_context(),
            settle_max_seconds=3600,
        )
        yield service, sweeper, rpc


async def _backdate_deferral_stamp(job_id: str, *, seconds: float) -> None:
    """Age the deferral stamp directly — the elapsed clock is wall time."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        meta = dict(payment.meta_data or {})
        meta[META_SETTLE_DEFERRAL_FIRST_AT] = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
        payment.meta_data = meta
        await session.commit()


@pytest.mark.asyncio
async def test_first_absent_answer_stamps_deferral_and_keeps_escrowed(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    # No escrow row, no lock: the never-existent shape. First sweep only stamps.
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    assert META_SETTLE_DEFERRAL_FIRST_AT in (payment.meta_data or {})


@pytest.mark.asyncio
async def test_absent_within_bound_keeps_escrowed(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=60)  # within the 3600s bound
    await sw.sweep_once()
    job, payment = await _readback(job_id)
    assert payment.status == "escrowed"
    assert job.payment_status == "escrowed"


@pytest.mark.asyncio
async def test_proven_phantom_expires_past_the_bound(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)  # past the 3600s bound
    await sw.sweep_once()
    job, payment = await _readback(job_id)
    assert payment.status == "expired"
    assert job.payment_status == "expired"
    meta = payment.meta_data or {}
    assert meta["expired_never_existent_escrow"] == alias
    assert META_SETTLE_DEFERRAL_FIRST_AT not in meta


@pytest.mark.asyncio
async def test_sealed_lock_keeps_escrowed_past_the_bound(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.lock_txs[alias] = {"tx_type": "ESCROW_LOCK", "job_id": alias}
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    # Funds may genuinely be locked — the mirror never expires them away.
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_failed_lock_lookup_keeps_escrowed_past_the_bound(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)

    async def failing_lock_lookup(key: str):
        raise RuntimeError("rpc unreachable")

    rpc.find_escrow_lock = failing_lock_lookup
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_present_escrow_clears_the_absence_stamp(sweeper) -> None:
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert META_SETTLE_DEFERRAL_FIRST_AT in (payment.meta_data or {})
    # The escrow appears (transient absence resolved): the stamp clears so a
    # later absence window starts fresh instead of inheriting stale elapsed.
    rpc.escrow_rows[alias] = {"job_id": alias, "state": "locked", "buyer": "0x" + "11" * 20}
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert META_SETTLE_DEFERRAL_FIRST_AT not in (payment.meta_data or {})
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_expired_payment_probes_but_never_readopts(sweeper) -> None:
    """#5076 supersedes the #4558 'leaves the scan set' rule: an expired row
    IS probed once per rotation — the live reconciliation of 22 Dec found
    expired rows whose chain escrows had really released (the phantom proof
    behind the expiry had been taken under the pre-#2851 wrong key), so
    never probing again recreates exactly that stale mirror. What stays
    true from the original trap: an absent escrow adopts nothing and the
    row keeps its expired status — the probe is cheap rotation-amortized
    churn, never a rewrite."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "expired"

    probed: list[str] = []
    original_verify = rpc.verify_escrow

    async def counting_verify(key: str):
        probed.append(key)
        return await original_verify(key)

    rpc.verify_escrow = counting_verify
    await sw.sweep_once()
    assert alias in probed
    _, payment = await _readback(job_id)
    assert payment.status == "expired"


@pytest.mark.asyncio
async def test_live_mempool_lock_keeps_escrowed_past_the_bound(sweeper) -> None:
    """#4558 respin — the validator probe: no escrow row, no sealed lock,
    but a live matching ESCROW_LOCK still in the buyer-scoped mempool.
    Terminal expiry now would orphan the funds when the lock later seals:
    the row must stay escrowed. The original diff read the sealed table
    only and expired exactly this shape."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.pending_locks[alias] = [{"tx_type": "ESCROW_LOCK", "payload": {"job_id": alias}}]
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_inconclusive_mempool_probe_keeps_escrowed_past_the_bound(sweeper) -> None:
    """#4558 respin: a mempool probe that cannot prove its pre-eviction
    window complete (truncated, or a node predating the metadata) raises
    inside the fail-closed client — inconclusive is never absence."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)

    async def inconclusive_probe(key, buyer, **kw):
        raise RuntimeError("mempool sender window is truncated at 500 raw entries")

    rpc.find_pending_escrow_locks = inconclusive_probe
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_missing_buyer_address_keeps_escrowed_past_the_bound(sweeper) -> None:
    """#4558 respin: the mempool probe scopes to the buyer — a job without
    buyer_address cannot be probed, and an unprobeable row is never a
    proven phantom."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        job.buyer_address = None
        await session.commit()
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_sealed_lock_under_fallback_job_id_key_keeps_escrowed(sweeper) -> None:
    """#4558 r4 — validator reproduction 1: the alias key is completely
    empty (no escrow row, no sealed lock, no mempool lock), but a sealed
    ESCROW_LOCK exists under the market job id — the fallback key. These
    rows are exactly the legacy/test/inconsistent residue class being
    terminalized, so "the alias is the only possible key" is not an
    admissible invariant: a direct lock keyed by job.id is a real lock
    over real funds. Pre-fix the probe read only the resolved alias and
    expired the payment while locked funds existed."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.lock_txs[job_id] = {"tx_type": "ESCROW_LOCK", "job_id": job_id}
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_live_mempool_lock_under_fallback_job_id_key_keeps_escrowed(sweeper) -> None:
    """#4558 r4 — validator reproduction 2: same shape, but the
    fallback-key lock is live in the buyer-scoped mempool rather than
    sealed. Terminal expiry would orphan the funds when it later seals."""
    service, sw, rpc = sweeper
    job_id, alias = await _make_alias_job(service)
    rpc.pending_locks[job_id] = [{"tx_type": "ESCROW_LOCK", "payload": {"job_id": job_id}}]
    await sw.sweep_once()
    await _backdate_deferral_stamp(job_id, seconds=7200)
    await sw.sweep_once()
    _, payment = await _readback(job_id)
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_permanent_nonterminal_rows_never_starve_phantom_observation(sweeper) -> None:
    """#4558 r3 — validator reproduction 3: batch starvation. Eleven
    permanent non-terminal scan inhabitants (no escrow row but a sealed
    ESCROW_LOCK — correctly escrowed forever) refill every unordered
    head-limited batch, so the proven phantom behind them was never even
    probed at the r2 sha (3 sweeps, victim_probed=False). The rotating
    keyset scan must observe every row within ceil(N/batch) sweeps and
    terminalize the phantom once its deferral bound passes — while the
    correct inhabitants stay escrowed."""
    service, _, rpc = sweeper
    batch = 5
    sw = MarketJobSweeper(
        rpc_client=rpc,
        session_factory=lambda: get_session_context(),
        settle_max_seconds=3600,
        batch_size=batch,
    )

    permanent: list[tuple[str, str]] = []
    for _ in range(11):
        job_id, alias = await _make_alias_job(service)
        rpc.lock_txs[alias] = {"tx_type": "ESCROW_LOCK", "job_id": alias}
        permanent.append((job_id, alias))
    victim_job, victim_alias = await _make_alias_job(service)
    # #4588: payment ids are uuid4 hex, so a victim that happens to sort
    # inside the first batch makes even a non-rotating scan pass by luck
    # (2 of 4 runs). Pin the victim to the maximum possible id string —
    # it sorts strictly after every real uuid, so only genuine rotation
    # can ever reach it.
    async with get_session_context() as session:
        job = await session.get(MarketJob, victim_job)
        payment = await session.get(MarketJobPayment, job.payment_id)
        victim_pid = "f" * 32
        payment.id = victim_pid
        job.payment_id = victim_pid
        await session.commit()

    probed: list[str] = []
    original_verify = rpc.verify_escrow

    async def counting_verify(key: str):
        probed.append(key)
        return await original_verify(key)

    rpc.verify_escrow = counting_verify

    # Rotation proof: the victim is observed within ceil(12/5) = 3 sweeps.
    for _ in range(3):
        await sw.sweep_once()
    assert victim_alias in probed, f"victim never probed; probe order: {probed}"

    # Once probed and past the deferral bound, the phantom terminalizes even
    # though the permanent rows keep inhabiting the scan set.
    await _backdate_deferral_stamp(victim_job, seconds=7200)
    expired = False
    for _ in range(8):
        await sw.sweep_once()
        _, payment = await _readback(victim_job)
        if payment.status == "expired":
            expired = True
            break
    assert expired, "proven phantom behind permanent rows never terminalized"

    # The correct non-terminal rows are scan inhabitants, not victims: all
    # still escrowed, still probed in rotation.
    for job_id, alias in permanent:
        _, payment = await _readback(job_id)
        assert payment.status == "escrowed", alias
