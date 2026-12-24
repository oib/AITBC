"""#5166 pins — the rental sweeper must never settle an escrow the job
never proved to be its own.

Pre-fix the rental sweeper settled under ``resolve_escrow_key(job)`` —
a key straight out of the caller-written ``payload.escrow_job_id`` —
with no ownership proof at all: anyone with the ordinary user key and
two wallets could point a market job's alias at somebody else's escrow,
register a rental token signed by their own provider wallet, and the
sweeper refunded the foreign escrow at expiry (or released it, with a
self-signed delivery attestation). Post-fix an alias-resolved settle key
needs the job sweeper's own three proofs — buyer match, exclusive claim,
a signed ESCROW_LOCK naming this market job — and an unproven rental is
left alone and retried, never settled on doubt.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import delete

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import IpfsRentalToken, MarketJob, MarketJobPayment
from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper
from market_service.storage import get_session_context

BUYER = "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76"
PROVIDER = "0x241D3e44d42b6d4c270d0231780913f14386d90C"
VICTIM_BUYER = "0x1111111111111111111111111111111111111111"
VICTIM_PROVIDER = "0x2222222222222222222222222222222222222222"


class KeyedFakeRPC:
    """Mirror of the 5078 harness fake: escrow rows exist under keys, lock
    tx payloads are served per hash, and a settle against a key with no
    row fails the way the real node answers."""

    def __init__(self) -> None:
        self.escrow_rows: dict[str, dict] = {}
        self.tx_payloads: dict[str, dict] = {}
        self.released: list[str] = []
        self.refunded: list[str] = []
        self.fail_verify = False

    async def release_escrow(self, job_id: str, body: dict | None = None) -> dict[str, Any] | None:
        if job_id not in self.escrow_rows:
            return {"success": False, "message": "escrow not found"}
        self.released.append(job_id)
        return {"success": True, "tx_hash": f"0xrelease_{job_id}"}

    async def refund_escrow(self, job_id: str, body: dict | None = None) -> dict[str, Any] | None:
        if job_id not in self.escrow_rows:
            return {"success": False, "message": "escrow not found"}
        self.refunded.append(job_id)
        return {"success": True, "refund_tx_hash": f"0xrefund_{job_id}"}

    async def verify_escrow(self, job_id: str) -> dict[str, Any] | None:
        if self.fail_verify:
            raise ConnectionError("node unreachable")
        return self.escrow_rows.get(job_id)

    async def find_escrow_lock(self, job_id: str):
        return "0xlock_" + job_id if job_id in self.escrow_rows else None

    async def find_pending_escrow_locks(self, job_id: str, buyer: str, *, limit: int = 500, chain_id=None):
        return []

    async def get_transaction(self, tx_hash: str, chain_id: int | None = None):
        return {
            "status": "confirmed",
            "block_height": 12345,
            "payload": dict(self.tx_payloads.get(tx_hash) or {}),
        }


@pytest.fixture(autouse=True)
async def _clean_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.execute(delete(IpfsRentalToken))
        await session.commit()
    yield


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as session:
        yield session


@asynccontextmanager
async def _session_factory() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as session:
        yield session


def _sweeper(rpc: KeyedFakeRPC) -> IpfsRentalSweeper:
    return IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
    )


async def _plant(
    session: AsyncSession,
    *,
    job_id: str,
    alias: str | None = None,
    buyer: str = BUYER,
    provider: str = PROVIDER,
    provider_confirmed: bool = False,
    created_at: datetime | None = None,
    with_token: bool = True,
) -> IpfsRentalToken | None:
    """The production attack/legit shape: escrow_contract_id unset, the
    rental keyed by the market job id, the job optionally claiming an
    alias escrow in payload — exactly what a job creator can write."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = {"cid": "QmTest"}
    if provider_confirmed:
        payload["provider_confirmed"] = True
    if alias:
        payload["escrow_job_id"] = alias
    session.add(
        MarketJob(
            id=job_id,
            state="RUNNING",
            payload=payload,
            buyer_address=buyer.lower(),
            provider_address=provider.lower(),
            created_at=(created_at or now).replace(tzinfo=None),
        )
    )
    if not with_token:
        await session.commit()
        return None
    token = IpfsRentalToken(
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
    session.add(token)
    await session.commit()
    return token


def _foreign_escrow(rpc: KeyedFakeRPC, key: str, *, lock_names: str | None = None, buyer: str = VICTIM_BUYER) -> None:
    """The victim's escrow on chain: locked under `key`, buyer/provider
    the victim's wallets, and a lock tx that names whatever the victim's
    lock really named (never the attacker's market job)."""
    rpc.escrow_rows[key] = {
        "job_id": key,
        "state": "locked",
        "amount": "1.0",
        "buyer": buyer,
        "provider": VICTIM_PROVIDER,
        "lock_tx_hash": "0xvictimlock_" + key,
    }
    payload: dict[str, Any] = {}
    if lock_names is not None:
        payload["market_job_id"] = lock_names
    rpc.tx_payloads["0xvictimlock_" + key] = payload


async def _token_state(job_id: str) -> IpfsRentalToken:
    async with get_session_context() as s:
        token = await s.get(IpfsRentalToken, "ak_" + job_id)
        assert token is not None
        await s.refresh(token)
        return token


@pytest.mark.asyncio
async def test_p1_foreign_alias_stranger_wallets_never_refunded(session: AsyncSession) -> None:
    """P1 — the auditor's row 1: two stranger wallets, the alias points at
    the victim's escrow, and the lock never names the attacker's job.
    Every leg fails. The escrow must be left alone."""
    alias = "victim_escrow_p1"
    await _plant(session, job_id="atkjob_p1", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias)

    await _sweeper(rpc).sweep_once()

    assert rpc.refunded == [], f"foreign escrow refunded: {rpc.refunded}"
    assert rpc.released == [], f"foreign escrow released: {rpc.released}"
    token = await _token_state("atkjob_p1")
    assert token.tx_hash is None
    assert token.status == "expired", "the rental still expires — only the settle is refused"


@pytest.mark.asyncio
async def test_p2_foreign_alias_matching_buyer_never_refunded(session: AsyncSession) -> None:
    """P2 — the auditor's row 2: the attacker IS the escrow's buyer (their
    own escrow, provider already paid in work) — buyer match passes, the
    claim passes, but the lock was written before the job existed and
    never names it. The binding leg alone must refuse."""
    alias = "own_escrow_p2"
    await _plant(session, job_id="atkjob_p2", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias, buyer=BUYER)  # the attacker's own escrow — no binding

    await _sweeper(rpc).sweep_once()

    assert rpc.refunded == [], f"unproven escrow refunded on buyer match alone: {rpc.refunded}"
    token = await _token_state("atkjob_p2")
    assert token.tx_hash is None


@pytest.mark.asyncio
async def test_p3_foreign_alias_with_delivery_attestation_never_released(session: AsyncSession) -> None:
    """P3 — the release direction: the attacker's own provider wallet signs
    the delivery attestation (trivially true in the attack shape), so the
    rental reads as delivered. The proof must gate releases too."""
    alias = "victim_escrow_p3"
    await _plant(session, job_id="atkjob_p3", alias=alias, provider_confirmed=True)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias)

    await _sweeper(rpc).sweep_once()

    assert rpc.released == [], f"foreign escrow released to the attacker's provider: {rpc.released}"
    assert rpc.refunded == []
    token = await _token_state("atkjob_p3")
    assert token.tx_hash is None


@pytest.mark.asyncio
async def test_p4_competing_claim_loses_even_with_binding(session: AsyncSession) -> None:
    """P4 — the claim leg in isolation: two market jobs claim the same
    alias. The token binds the LATER job — buyer matches, the lock even
    names it — but the earlier job holds the exclusive claim, so the
    settle is refused. When the earlier claimant leaves the active states
    the claim heals and the settle proceeds: proof failure is a retry,
    not a write-off."""
    alias = "contested_escrow_p4"
    now = datetime.now(UTC)
    await _plant(session, job_id="early_claimant_p4", alias=alias, created_at=now - timedelta(hours=3), with_token=False)
    await _plant(session, job_id="late_claimant_p4", alias=alias, created_at=now - timedelta(hours=1))
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias, lock_names="late_claimant_p4", buyer=BUYER)

    await _sweeper(rpc).sweep_once()

    assert rpc.released == [] and rpc.refunded == [], (
        f"the later claimant settled despite losing the exclusive claim: {rpc.released + rpc.refunded}"
    )

    # the earlier claimant terminates — the claim leg heals
    job = await session.get(MarketJob, "early_claimant_p4")
    job.state = "EXPIRED"
    await session.commit()

    await _sweeper(rpc).sweep_once()
    assert rpc.refunded == [alias], "a healed claim must settle — proof failure is a retry, not a terminal refusal"


@pytest.mark.asyncio
async def test_p9_buyer_mismatch_alone_blocks(session: AsyncSession) -> None:
    """P9 — the buyer leg in isolation: the lock DOES name the attacker's
    job and the claim is exclusive, but the escrow's buyer is somebody
    else (a lock arranged outside the job's payment terms). Buyer match
    alone must refuse the settle."""
    alias = "offterms_escrow_p9"
    await _plant(session, job_id="atkjob_p9", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias, lock_names="atkjob_p9")  # binding complete — buyer is the victim's

    await _sweeper(rpc).sweep_once()

    assert rpc.refunded == [] and rpc.released == [], (
        f"buyer-mismatched escrow settled on binding alone: {rpc.released + rpc.refunded}"
    )


@pytest.mark.asyncio
async def test_p5_proof_complete_alias_refund_flows(session: AsyncSession) -> None:
    """P5 — positive control, refund direction: a legitimate alias rental
    (buyer matches, exclusive claim, the lock names the job) is refunded
    when undelivered — the gate must not strand the honest #5078 path."""
    alias = "coordjob_legit_p5"
    await _plant(session, job_id="mktjob_p5", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias, lock_names="mktjob_p5", buyer=BUYER)

    await _sweeper(rpc).sweep_once()

    assert rpc.refunded == [alias], f"the honest alias rental was stranded: refunded={rpc.refunded}"
    token = await _token_state("mktjob_p5")
    assert token.status == "refunded"


@pytest.mark.asyncio
async def test_p6_unproven_rental_retried_never_terminal(session: AsyncSession) -> None:
    """P6 — left alone means RETRIED, not written off: repeated passes
    never settle, never flip terminal, never drop the row."""
    alias = "victim_escrow_p6"
    await _plant(session, job_id="atkjob_p6", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias)

    sweeper = _sweeper(rpc)
    for _ in range(3):
        await sweeper.sweep_once()

    assert rpc.refunded == [] and rpc.released == []
    token = await _token_state("atkjob_p6")
    assert token.status == "expired", f"unproven rows must not go terminal — got {token.status}"
    assert token.tx_hash is None


@pytest.mark.asyncio
async def test_p7_unreadable_escrow_defers_then_heals(session: AsyncSession) -> None:
    """P7 — a failed escrow read is undecidable, not unproven-forever:
    nothing settles while the read fails; when the node answers again
    and the proof completes the honest rental settles."""
    alias = "coordjob_legit_p7"
    await _plant(session, job_id="mktjob_p7", alias=alias)
    rpc = KeyedFakeRPC()
    _foreign_escrow(rpc, alias, lock_names="mktjob_p7", buyer=BUYER)
    rpc.fail_verify = True

    sweeper = _sweeper(rpc)
    await sweeper.sweep_once()
    assert rpc.refunded == [], "settled on an unreadable escrow row"
    token = await _token_state("mktjob_p7")
    assert token.tx_hash is None

    rpc.fail_verify = False
    await sweeper.sweep_once()
    assert rpc.refunded == [alias], "the healed proof did not settle the honest rental"


@pytest.mark.asyncio
async def test_p8_direct_key_rental_never_proof_gated(session: AsyncSession) -> None:
    """P8 — control: a non-alias rental (escrow keyed by the job id
    itself) is outside the alias-proof scope — the direct-key half of
    the class is #5165's row, and this rail's behavior there is
    unchanged by the #5166 gate."""
    await _plant(session, job_id="mktjob_p8")
    rpc = KeyedFakeRPC()
    # composed with #5165: the direct-key escrow must be a LEGITIMATE one —
    # the direct-key gate refuses rows without ownership proof, so the
    # fixture carries the production shape (lock_tx_hash + the signed
    # ESCROW_LOCK naming this market job). The pin's assertion is
    # unchanged: the ALIAS gate never fires on the direct-key path.
    rpc.escrow_rows["mktjob_p8"] = {
        "job_id": "mktjob_p8",
        "state": "locked",
        "amount": "1.0",
        "buyer": BUYER,
        "provider": PROVIDER,
        "lock_tx_hash": "0xlocktx_p8",
    }
    rpc.tx_payloads["0xlocktx_p8"] = {"market_job_id": "mktjob_p8"}

    await _sweeper(rpc).sweep_once()

    assert rpc.refunded == ["mktjob_p8"], "the direct-key path must be untouched by the alias gate"
