"""#5165 pins — a market job wearing a foreign escrow's key as its own id
must never settle, adopt, or authorize access to that escrow.

Pre-fix every ownership check compared caller-written job fields against
public chain fields — a self-consistent forgery, since amount/buyer/
provider are all visible on chain. Post-fix a direct-keyed escrow needs
real proof: the signed binding when the lock carries it, temporal
ordering (the job necessarily predates the lock in the honest flow) for
locks too old to carry it — anchored on the sealing block's consensus
time against the server-side job created_at.

Harness note: ``_plant_lock`` builds chain state the way the chain really
writes it — a lock tx sealed at a block height whose timestamp is
explicit, so pins control the relative timing exactly.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context


def _proof():
    """Lazy import: pre-fix the primitive does not exist — the pre-fix
    matrix must collect the file to show the surface pins failing."""
    from market_service.services.market_service.shared import direct_lock_ownership_proven

    return direct_lock_ownership_proven


BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
VICTIM_BUYER = "0x" + "33" * 20
VICTIM_PROVIDER = "0x" + "44" * 20


class ProofFakeRPC:
    """The fake node with coherent chain time: lock txs seal at explicit
    block times, and the proof's block reads answer honestly."""

    def __init__(self) -> None:
        self.escrow_rows: dict[str, dict] = {}
        self.txs: dict[str, dict] = {}
        self.block_times: dict[int, float] = {}
        self.released: list[str] = []
        self.refunded: list[str] = []

    async def verify_escrow(self, job_id: str):
        return self.escrow_rows.get(job_id)

    async def get_transaction(self, tx_hash: str, chain_id=None):
        return self.txs.get(tx_hash)

    async def get_block_timestamp(self, height: int, chain_id=None):
        return self.block_times.get(height)

    async def find_escrow_lock(self, job_id: str):
        return None

    async def find_pending_escrow_locks(self, job_id: str, buyer: str, *, limit: int = 500, chain_id=None):
        return []

    async def release_escrow(self, job_id: str, body: dict | None = None):
        if job_id not in self.escrow_rows:
            return {"success": False}
        self.released.append(job_id)
        return {"success": True, "tx_hash": f"0xrelease_{job_id}"}

    async def refund_escrow(self, job_id: str, body: dict | None = None):
        if job_id not in self.escrow_rows:
            return {"success": False}
        self.refunded.append(job_id)
        return {"success": True, "refund_tx_hash": f"0xrefund_{job_id}"}


def _plant_lock(
    rpc: ProofFakeRPC,
    key: str,
    *,
    buyer: str = VICTIM_BUYER,
    provider: str = VICTIM_PROVIDER,
    amount: str = "1.0",
    seal_time: float,
    binding: str | None = None,
) -> None:
    """Chain-coherent escrow: the lock tx carries the seal height, the
    block carries the consensus time, the payload optionally binds a
    market job. `seal_time` is the honest knob every temporal pin turns."""
    payload: dict[str, Any] = {}
    if binding is not None:
        payload["market_job_id"] = binding
    tx_hash = "0xlocktx_" + key
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "locked",
        "amount": amount,
        "buyer": buyer,
        "provider": provider,
        "lock_tx_hash": tx_hash,
    }
    rpc.txs[tx_hash] = {"tx_hash": tx_hash, "status": "confirmed", "block_height": 42, "payload": payload}
    rpc.block_times[42] = seal_time


@pytest.fixture(autouse=True)
async def _clean_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.commit()
    yield


@pytest.fixture
async def svc():
    async with get_session_context() as session:
        yield MarketService(session)


def _job_row(job_id: str, *, created_at: datetime, buyer: str = BUYER, provider: str = PROVIDER) -> MarketJob:
    return MarketJob(
        id=job_id,
        state="RUNNING",
        payload={"cid": "QmTest"},
        buyer_address=buyer,
        provider_address=provider,
        created_at=created_at.replace(tzinfo=None),
    )


# ---------- the primitive itself, unit level ----------


@pytest.mark.asyncio
async def test_u1_binding_naming_job_proves_regardless_of_timing() -> None:
    """U1 — a lock whose payload names THIS job is cryptographic proof;
    even a job created long after the lock (impossible honestly, irrelevant
    here) is owned — the binding outranks timing."""
    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k_u1", seal_time=time.time() - 86400, binding="job_u1")
    job = _job_row("job_u1", created_at=datetime.now(UTC))
    assert await _proof()(rpc, rpc.escrow_rows["k_u1"], job) is True


@pytest.mark.asyncio
async def test_u2_binding_naming_another_job_disproves_even_with_good_timing() -> None:
    """U2 — a lock bound to a DIFFERENT market job is proven foreign; the
    temporal shape cannot rescue it (the honest job long predates the lock)."""
    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k_u2", seal_time=time.time(), binding="some_other_job")
    job = _job_row("job_u2", created_at=datetime.now(UTC) - timedelta(days=3))
    assert await _proof()(rpc, rpc.escrow_rows["k_u2"], job) is False


@pytest.mark.asyncio
async def test_u3_bindingless_job_predating_lock_proves() -> None:
    """U3 — the honest legacy shape: no binding in the lock, but the job
    existed before the lock sealed — exactly what keying the lock by the
    job id means."""
    now = time.time()
    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k_u3", seal_time=now)  # no binding — the legacy shape
    job = _job_row("job_u3", created_at=datetime.now(UTC) - timedelta(minutes=5))
    assert await _proof()(rpc, rpc.escrow_rows["k_u3"], job) is True


@pytest.mark.asyncio
async def test_u4_bindingless_job_postdating_lock_disproves() -> None:
    """U4 — the copy-attack shape: the job appears after the lock exists."""
    now = time.time()
    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k_u4", seal_time=now - 3600)
    job = _job_row("job_u4", created_at=datetime.now(UTC))
    assert await _proof()(rpc, rpc.escrow_rows["k_u4"], job) is False


@pytest.mark.asyncio
async def test_u5_every_unreadable_step_fails_closed() -> None:
    """U5 — no lock hash, unreadable tx, missing seal height, missing block
    time: ownership is unproven, never granted on doubt."""
    now = time.time()
    job = _job_row("job_u5", created_at=datetime.now(UTC) - timedelta(days=1))

    rpc = ProofFakeRPC()
    rpc.escrow_rows["k"] = {"job_id": "k", "state": "locked"}  # no lock_tx_hash at all
    assert await _proof()(rpc, rpc.escrow_rows["k"], job) is False

    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k", seal_time=now)
    rpc.txs.clear()  # the lock tx is unreadable
    assert await _proof()(rpc, rpc.escrow_rows["k"], job) is False

    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k", seal_time=now)
    rpc.txs["0xlocktx_k"]["block_height"] = None  # mempool-pending — no seal yet
    assert await _proof()(rpc, rpc.escrow_rows["k"], job) is False

    rpc = ProofFakeRPC()
    _plant_lock(rpc, "k", seal_time=now)
    rpc.block_times.clear()  # the block read answers nothing
    assert await _proof()(rpc, rpc.escrow_rows["k"], job) is False


# ---------- surface: job sweeper adoption (auditor row 3) ----------


async def _pending_job(
    service: MarketService, job_id: str | None = None, *, buyer: str, provider: str, amount: str = "1.0"
) -> str:
    data: dict[str, Any] = {
        "service_type": "ipfs",
        "buyer_address": buyer,
        "provider_address": provider,
        "payload": {"cid": "QmTest"},
        "payment": {"amount": amount},
    }
    if job_id is not None:
        data["id"] = job_id
    created = await service.create_market_job(data)
    return created["job_id"]


@pytest.mark.asyncio
async def test_p1_stranger_job_never_adopts_foreign_escrow(svc: MarketService) -> None:
    """P1 — the auditor's row 3: a stranger copies the victim escrow's
    public terms into a job whose id is the victim's key. Pre-fix the
    sweeper adopted the lock and armed expiry->refund. Post-fix adoption
    never happens — the job long postdates the lock."""
    victim_key = "victim_coordjob_p1"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 3600)
    # the stranger copies every public term exactly
    job_id = await _pending_job(svc, victim_key, buyer=VICTIM_BUYER, provider=VICTIM_PROVIDER)

    sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context())
    await sweeper.sweep_once()

    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "pending", f"the foreign escrow was adopted: payment is {payment.status}"
    assert rpc.refunded == [] and rpc.released == []


@pytest.mark.asyncio
async def test_p2_honest_direct_lock_still_adopts(svc: MarketService) -> None:
    """P2 — positive control: the honest flow (job first, then the lock
    keyed by its id) adopts exactly as before the fix."""
    rpc = ProofFakeRPC()
    job_id = await _pending_job(svc, None, buyer=BUYER, provider=PROVIDER)
    # the buyer locks AFTER the job exists — the ordering the proof means
    _plant_lock(rpc, job_id, seal_time=time.time() + 1, buyer=BUYER, provider=PROVIDER)

    sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context())
    await sweeper.sweep_once()

    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "escrowed", f"the honest direct lock was stranded: {payment.status}"


@pytest.mark.asyncio
async def test_p3_foreign_escrow_never_refunded_after_expiry(svc: MarketService) -> None:
    """P3 — the money endgame of the auditor's row 3: even with the job
    expired (the refund-pass shape), the foreign escrow is never touched."""
    victim_key = "victim_coordjob_p3"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 86400)
    job_id = await _pending_job(svc, victim_key, buyer=VICTIM_BUYER, provider=VICTIM_PROVIDER)
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        job.state = "EXPIRED"
        job.expires_at = (datetime.now(UTC) - timedelta(hours=2)).replace(tzinfo=None)
        await session.commit()

    sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=lambda: get_session_context(), min_age_seconds=1)
    for _ in range(3):
        await sweeper.sweep_once()

    assert rpc.refunded == [], f"the victim's escrow was refunded through the copy job: {rpc.refunded}"
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status != "escrowed"


# ---------- surface: rental sweeper (auditor rows 1 and 4) ----------

from market_service.domain.market import IpfsRentalToken  # noqa: E402
from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper  # noqa: E402


async def _clean_rentals():
    async with get_session_context() as session:
        await session.execute(delete(IpfsRentalToken))
        await session.commit()


async def _attack_rental(
    svc: MarketService,
    victim_key: str,
    *,
    buyer: str,
    provider: str,
    provider_confirmed: bool = False,
) -> str:
    """The exact attack construction: a market job wearing the victim's
    escrow key, plus a rental token bound to it."""
    payload: dict[str, Any] = {"cid": "QmTest"}
    if provider_confirmed:
        payload["provider_confirmed"] = True
    created = await svc.create_market_job(
        {
            "id": victim_key,
            "service_type": "ipfs",
            "buyer_address": buyer,
            "provider_address": provider,
            "payload": payload,
            "payment": {"amount": "1.0"},
        }
    )
    job_id = created["job_id"]
    now = datetime.now(UTC)
    async with get_session_context() as session:
        session.add(
            IpfsRentalToken(
                access_key="ak_" + job_id,
                access_secret="secret",
                rental_id=job_id,
                offer_id="offer-1",
                cid="QmTest",
                buyer_address=buyer.lower(),
                provider_address=provider.lower(),
                escrow_contract_id="",
                pinned=True,
                status="active",
                created_at=now - timedelta(days=2),
                expires_at=now - timedelta(hours=1),
                updated_at=now - timedelta(days=2),
            )
        )
        await session.commit()
    return job_id


def _rental_sweeper(rpc: ProofFakeRPC) -> IpfsRentalSweeper:
    return IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=lambda: get_session_context(),
    )


@pytest.mark.asyncio
async def test_p4_provider_never_collects_foreign_escrow_through_rental(svc: MarketService) -> None:
    """P4 — the auditor's row 1: the escrow's real provider creates the
    job with the victim key, self-signs the delivery attestation, and
    registers a rental token. Pre-fix: paid after expiry without doing
    the escrowed job. Post-fix: never released."""
    victim_key = "victim_coordjob_p4"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 86400)
    job_id = await _attack_rental(svc, victim_key, buyer=VICTIM_BUYER, provider=VICTIM_PROVIDER, provider_confirmed=True)

    await _rental_sweeper(rpc).sweep_once()

    assert rpc.released == [], f"the provider collected the foreign escrow: {rpc.released}"
    assert rpc.refunded == []
    async with get_session_context() as session:
        token = await session.get(IpfsRentalToken, "ak_" + job_id)
        assert token.tx_hash is None


@pytest.mark.asyncio
async def test_p5_strangers_never_refund_foreign_escrow_through_rental(svc: MarketService) -> None:
    """P5 — the auditor's row 4: two stranger wallets plus a rental token.
    Pre-fix the rental sweeper refunded the foreign escrow."""
    victim_key = "victim_coordjob_p5"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 86400)
    await _attack_rental(svc, victim_key, buyer=BUYER, provider=PROVIDER)

    await _rental_sweeper(rpc).sweep_once()

    assert rpc.refunded == [], f"strangers refunded the foreign escrow: {rpc.refunded}"
    assert rpc.released == []


@pytest.mark.asyncio
async def test_p6_honest_rental_still_settles(svc: MarketService) -> None:
    """P6 — positive control: the honest direct rental (job first, lock
    after) settles exactly as before."""
    rpc = ProofFakeRPC()
    created = await svc.create_market_job(
        {
            "service_type": "ipfs",
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "payload": {"cid": "QmTest"},
            "payment": {"amount": "1.0"},
        }
    )
    job_id = created["job_id"]
    now = datetime.now(UTC)
    async with get_session_context() as session:
        session.add(
            IpfsRentalToken(
                access_key="ak_honest_p6",
                access_secret="secret",
                rental_id=job_id,
                offer_id="offer-1",
                cid="QmTest",
                buyer_address=BUYER.lower(),
                provider_address=PROVIDER.lower(),
                escrow_contract_id="",
                pinned=True,
                status="active",
                created_at=now - timedelta(days=2),
                expires_at=now - timedelta(hours=1),
                updated_at=now - timedelta(days=2),
            )
        )
        await session.commit()
    # the honest lock seals after the job exists
    _plant_lock(rpc, job_id, seal_time=time.time() + 1, buyer=BUYER, provider=PROVIDER)

    await _rental_sweeper(rpc).sweep_once()

    assert rpc.refunded == [job_id], f"the honest rental was stranded: refunded={rpc.refunded} released={rpc.released}"


# ---------- surface: pin-confirm (the release route's upstream proof) ----------


@pytest.mark.asyncio
async def test_p7_pin_confirm_never_flips_on_foreign_escrow(svc: MarketService) -> None:
    """P7 — the auditor's row 2 upstream: the signed release route trusts
    the escrowed payment status, which only pin-confirm/adoption write.
    With the copied-terms job, pin-confirm must refuse the flip — the
    25h release then has nothing to pay."""
    victim_key = "victim_coordjob_p7"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 86400)
    svc._rpc_client = rpc
    job_id = await _pending_job(svc, victim_key, buyer=VICTIM_BUYER, provider=VICTIM_PROVIDER)

    # the refusal contract is the same ValueError every other escrow-proof
    # refusal raises (#1564's mismatched/unlocked shapes) — 400-class upstream
    with pytest.raises(ValueError, match="not proven to belong"):
        await svc.confirm_market_job_pin(job_id, size=42)

    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "pending", "the foreign escrow armed the payment"


@pytest.mark.asyncio
async def test_p8_honest_pin_confirm_still_flips(svc: MarketService) -> None:
    """P8 — positive control: the honest pin-confirm flow flips as before."""
    rpc = ProofFakeRPC()
    svc._rpc_client = rpc
    job_id = await _pending_job(svc, None, buyer=BUYER, provider=PROVIDER)
    _plant_lock(rpc, job_id, seal_time=time.time() + 1, buyer=BUYER, provider=PROVIDER)

    result = await svc.confirm_market_job_pin(job_id, size=42)

    assert result.get("payment_status") == "escrowed", f"the honest pin-confirm was stranded: {result}"


# ---------- surface: shop access (auditor row 5) ----------


@pytest.mark.asyncio
async def test_p9_access_never_served_on_foreign_escrow(svc: MarketService) -> None:
    """P9 — the auditor's row 5: a stranger copies the public terms and
    reads shop access off the victim's payment. The access check must
    deny once ownership is unproven."""
    victim_key = "victim_coordjob_p9"
    rpc = ProofFakeRPC()
    _plant_lock(rpc, victim_key, seal_time=time.time() - 86400)
    svc._rpc_client = rpc
    job_id = await _pending_job(svc, victim_key, buyer=VICTIM_BUYER, provider=VICTIM_PROVIDER)

    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        verified = await svc._job_token_escrow_verified(job, payment)

    assert verified is False, "shop access served on the other buyer's payment"
