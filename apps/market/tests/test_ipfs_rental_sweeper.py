"""Tests for the IPFS rental escrow lifecycle sweeper.

These tests cover:
- Expired active rentals are marked expired and the escrow is released to the provider.
- Rentals with ``status == "refund_pending"`` are refunded instead of released.
- Rentals that were never pinned are refunded.
- Addresses are canonicalized to 0x EIP-55 before on-chain calls.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import IpfsRentalToken, MarketJob
from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper
from market_service.storage import get_session_context


def _confirmed_job(job_id: str, **overrides) -> MarketJob:
    """A market job carrying the provider's signed delivery attestation —
    the evidence the rental sweeper requires before releasing escrow."""
    data: dict[str, Any] = {
        "id": job_id,
        "state": "RUNNING",
        "payload": {"provider_confirmed": True},
    }
    data.update(overrides)
    return MarketJob(**data)


class FakeBlockchainRPCClient:
    """In-memory RPC client that records release/refund calls."""

    def __init__(self) -> None:
        self.released: list[str] = []
        self.refunded: list[str] = []

    async def release_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.released.append(job_id)
        return {"success": True, "tx_hash": f"0xrelease_{job_id}"}

    async def refund_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.refunded.append(job_id)
        return {"success": True, "refund_tx_hash": f"0xrefund_{job_id}"}

    async def verify_escrow(self, job_id: str) -> dict[str, Any] | None:
        return {"job_id": job_id, "status": "locked"}


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """Provide a fresh async session for each test."""
    async with get_session_context() as session:
        yield session


@asynccontextmanager
async def _session_factory() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as session:
        yield session


@pytest.mark.asyncio
async def test_sweeper_releases_expired_pinned_rental(session: AsyncSession) -> None:
    """A pinned rental past its expiration has its escrow released to the provider."""
    now = datetime.now(UTC)
    buyer = "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76"
    provider = "0x241D3e44d42b6d4c270d0231780913f14386d90C"
    token = IpfsRentalToken(
        access_key="ak_release",
        access_secret="secret",
        rental_id="ipfs_rental_001",
        offer_id="offer-1",
        cid="QmTest",
        buyer_address=buyer.lower(),
        provider_address=provider.lower(),
        escrow_contract_id="ipfs_rental_001",
        pinned=True,
        status="active",
        created_at=now - timedelta(days=2),
        expires_at=now - timedelta(hours=1),
        updated_at=now - timedelta(days=2),
    )
    session.add(token)
    session.add(_confirmed_job("ipfs_rental_001"))
    await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
    )
    await sweeper.sweep_once()

    await session.refresh(token)
    assert token.status == "released"
    assert token.tx_hash == "0xrelease_ipfs_rental_001"
    assert token.buyer_address == buyer
    assert token.provider_address == provider
    assert rpc.released == ["ipfs_rental_001"]
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_sweeper_refunds_unpinned_rental(session: AsyncSession) -> None:
    """A rental that was never pinned is refunded to the buyer."""
    now = datetime.now(UTC)
    token = IpfsRentalToken(
        access_key="ak_refund",
        access_secret="secret",
        rental_id="ipfs_rental_002",
        offer_id="offer-2",
        cid="QmTest2",
        buyer_address="0xab0797ae8cff09b313c71cab2f894b342b6e1d76",
        provider_address="0x241d3e44d42b6d4c270d0231780913f14386d90c",
        escrow_contract_id="ipfs_rental_002",
        pinned=False,
        status="active",
        created_at=now - timedelta(days=2),
        expires_at=now - timedelta(hours=1),
        updated_at=now - timedelta(days=2),
    )
    session.add(token)
    await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
    )
    await sweeper.sweep_once()

    await session.refresh(token)
    assert token.status == "refunded"
    assert token.tx_hash == "0xrefund_ipfs_rental_002"
    assert rpc.refunded == ["ipfs_rental_002"]
    assert rpc.released == []


@pytest.mark.asyncio
async def test_sweeper_skips_active_not_yet_expired(session: AsyncSession) -> None:
    """A rental still in its term is left untouched."""
    now = datetime.now(UTC)
    token = IpfsRentalToken(
        access_key="ak_active",
        access_secret="secret",
        rental_id="ipfs_rental_003",
        offer_id="offer-3",
        cid="QmTest3",
        buyer_address="0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76",
        provider_address="0x241D3e44d42b6d4c270d0231780913f14386d90C",
        escrow_contract_id="ipfs_rental_003",
        pinned=True,
        status="active",
        created_at=now,
        expires_at=now + timedelta(days=1),
        updated_at=now,
    )
    session.add(token)
    await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
    )
    await sweeper.sweep_once()

    await session.refresh(token)
    assert token.status == "active"
    assert token.tx_hash is None
    assert rpc.released == []
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_425_lock_not_sealed_is_retried_by_next_sweep(monkeypatch) -> None:
    """Node answers 425 ('lock not sealed yet') once, then 200.

    The token must be marked expired immediately (access keys stop) but stay
    inside the sweep's retry set until the escrow actually settles -- an
    'expired' token with no tx_hash is an unsettled escrow, not a settled one.
    Uses the real BlockchainRPCClient over httpx.MockTransport so raise_for_status
    behaviour is exercised, not stubbed.
    """
    now = datetime.now(UTC)
    async with _session_factory() as session:
        token = IpfsRentalToken(
            access_key="ak_t67_425",
            access_secret="secret",
            rental_id="ipfs_rental_425",
            offer_id="offer-425",
            cid="QmTest425",
            buyer_address="0xab0797ae8cff09b313c71cab2f894b342b6e1d76",
            provider_address="0x241d3e44d42b6d4c270d0231780913f14386d90c",
            escrow_contract_id="ipfs_rental_425",
            pinned=True,
            status="active",
            created_at=now - timedelta(days=2),
            expires_at=now - timedelta(hours=1),
            updated_at=now - timedelta(days=2),
        )
        session.add(token)
        session.add(_confirmed_job("ipfs_rental_425"))
        await session.commit()

    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(
                425,
                json={"detail": "escrow lock is not sealed yet"},
                headers={"Retry-After": "5"},
                request=request,
            )
        return httpx.Response(200, json={"success": True, "tx_hash": "0xsealed"}, request=request)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    from aitbc.market import BlockchainRPCClient

    sweeper = IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=BlockchainRPCClient(rpc_url="http://node.invalid"),
        session_factory=_session_factory,
    )

    async def _token() -> IpfsRentalToken:
        async with _session_factory() as session:
            return await session.get(IpfsRentalToken, "ak_t67_425")

    await sweeper.sweep_once()
    token = await _token()
    assert token.status == "expired"  # access stops immediately — intended
    assert token.tx_hash is None

    await sweeper.sweep_once()
    token = await _token()
    assert token.status == "released"
    assert token.tx_hash == "0xsealed"
    assert state["calls"] == 2


class ScriptedRPC:
    """RPC client whose answers are scripted per job_id (falsy = 'not yet')."""

    def __init__(
        self,
        fail_release: set[str] | None = None,
        fail_refund: set[str] | None = None,
        missing: set[str] | None = None,
    ) -> None:
        self.released: list[str] = []
        self.refunded: list[str] = []
        self.fail_release = fail_release or set()
        self.fail_refund = fail_refund or set()
        self.missing = missing or set()
        self.sealed_locks: dict[str, dict] = {}
        self.pending_locks: dict[str, list] = {}

    async def release_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.released.append(job_id)
        if job_id in self.fail_release:
            return {"success": False, "message": "could not be settled on-chain"}
        return {"success": True, "tx_hash": f"0xrelease_{job_id}"}

    async def refund_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.refunded.append(job_id)
        if job_id in self.fail_refund:
            return {"success": False, "message": "could not be settled on-chain"}
        return {"success": True, "refund_tx_hash": f"0xrefund_{job_id}"}

    async def verify_escrow(self, job_id: str) -> dict[str, Any] | None:
        if job_id in self.missing:
            return None
        return {"job_id": job_id, "status": "locked"}

    async def find_escrow_lock(self, job_id: str) -> dict[str, Any] | None:
        return self.sealed_locks.get(job_id)

    async def find_pending_escrow_locks(self, job_id: str, buyer: str, **kw: Any) -> list:
        return list(self.pending_locks.get(job_id, []))


def _expired_token(access_key: str, rental_id: str, **overrides) -> IpfsRentalToken:
    now = datetime.now(UTC)
    data: dict[str, Any] = {
        "access_key": access_key,
        "access_secret": "secret",
        "rental_id": rental_id,
        "offer_id": f"offer-{access_key}",
        "cid": f"Qm{access_key}",
        "buyer_address": "0xab0797ae8cff09b313c71cab2f894b342b6e1d76",
        "provider_address": "0x241d3e44d42b6d4c270d0231780913f14386d90c",
        "escrow_contract_id": rental_id,
        "pinned": True,
        "status": "expired",
        "created_at": now - timedelta(days=2),
        "expires_at": now - timedelta(hours=1),
        "updated_at": now - timedelta(days=2),
    }
    data.update(overrides)
    return IpfsRentalToken(**data)


@pytest.mark.asyncio
async def test_failed_settle_stamps_the_deferral_marker() -> None:
    """A settle answer that is not success defers: the token stays 'expired'
    and stamps settle_deferral_first_at instead of looping unmarked."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_defer1", "r_defer1"))
        session.add(_confirmed_job("r_defer1"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_defer1"})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_defer1")
        assert token is not None
        assert token.status == "expired"
        assert token.tx_hash is None
        assert token.settle_deferral_first_at is not None


@pytest.mark.asyncio
async def test_deferral_past_bound_with_real_escrow_stays_non_terminal() -> None:
    """#4561 respin: the pre-respin premise — any deferral exceeding the
    bound goes terminal — was itself the fail-open shape. This token's
    escrow row EXISTS (and a real escrow implies a sealed lock): funds are
    tracked, a retry may still heal, and terminalizing would hide locked
    money from every future scan. Past the bound it stays non-terminal;
    only a proven phantom terminalizes."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=7)
    async with _session_factory() as session:
        session.add(_expired_token("ak_terminal", "r_terminal", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_terminal"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_terminal"})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_terminal")
        assert token is not None
        assert token.status == "expired"
        assert token.settle_deferral_first_at is not None


@pytest.mark.asyncio
async def test_phantom_escrow_goes_terminal_before_the_bound() -> None:
    """A job_id the chain has no escrow row for can never settle: after the
    first deferral a still-absent verify_escrow probe must mark
    settlement_failed immediately, not at the settle_max_seconds bound."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_phantom", "r_phantom", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_phantom"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_phantom"}, missing={"r_phantom"})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_phantom")
        assert token is not None
        assert token.status == "settlement_failed"
        assert token.settle_deferral_first_at is None


@pytest.mark.asyncio
async def test_present_escrow_still_defers_until_the_bound() -> None:
    """A settle failure whose escrow row exists stays in the retry set: the
    absent-row fast path must not kill rows the chain still knows about."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_present", "r_present", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_present"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_present"})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_present")
        assert token is not None
        assert token.status == "expired"
        assert token.settle_deferral_first_at is not None


@pytest.mark.asyncio
async def test_successful_settle_clears_the_deferral_marker() -> None:
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    async with _session_factory() as session:
        session.add(_expired_token("ak_clear", "r_clear", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_clear"))
        await session.commit()

    rpc = ScriptedRPC()
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_clear")
        assert token is not None
        assert token.status == "released"
        assert token.settle_deferral_first_at is None


@pytest.mark.asyncio
async def test_stuck_rows_cannot_starve_an_eligible_row() -> None:
    """More stuck rows than the batch limit must not starve an eligible one:
    least-recently-processed-first ordering plus the updated_at bump rotates
    stuck rows to the back of the queue."""
    now = datetime.now(UTC)
    first_at = now.replace(tzinfo=None) - timedelta(hours=1)
    stuck_ids = [f"r_stuck{i}" for i in range(50)]
    async with _session_factory() as session:
        for i, rid in enumerate(stuck_ids):
            session.add(
                _expired_token(
                    f"ak_stuck{i}",
                    rid,
                    settle_deferral_first_at=first_at,
                    updated_at=now - timedelta(hours=2),
                )
            )
            session.add(_confirmed_job(rid))
        # Newer updated_at than the stuck set: strictly behind them on the
        # first pass, strictly ahead once they rotate.
        session.add(_expired_token("ak_eligible", "r_eligible", updated_at=now - timedelta(hours=1)))
        session.add(_confirmed_job("r_eligible"))
        await session.commit()

    rpc = ScriptedRPC(fail_release=set(stuck_ids))
    sweeper = IpfsRentalSweeper(batch_size=50, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)

    await sweeper.sweep_once()
    assert "r_eligible" not in rpc.released

    await sweeper.sweep_once()
    assert "r_eligible" in rpc.released

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_eligible")
        assert token is not None
        assert token.status == "released"
        assert token.tx_hash == "0xrelease_r_eligible"


# --- #2850: delivery-evidence gate -----------------------------------------
#
# The refund branch used to be dead code: nothing could write
# status='refund_pending' (never selected) or pinned=False (stripped by
# _TOKEN_WRITABLE), so EVERY expired token released escrow to the provider —
# including rentals where the provider never attested delivery. The release
# now requires the same evidence the job sweeper's coverage rule demands:
# payload.provider_confirmed on the bound market job.


@pytest.mark.asyncio
async def test_undelivered_job_token_refunds_buyer() -> None:
    """A token whose job never got the provider's pin attestation refunds
    the buyer instead of paying the provider."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_undeliv", "r_undeliv"))
        session.add(_confirmed_job("r_undeliv", payload={}))
        await session.commit()

    rpc = ScriptedRPC()
    sweeper = IpfsRentalSweeper(batch_size=200, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_undeliv")
        assert token is not None
        assert token.status == "refunded"
        assert token.tx_hash == "0xrefund_r_undeliv"
    assert "r_undeliv" in rpc.refunded
    assert "r_undeliv" not in rpc.released


@pytest.mark.asyncio
async def test_unresolvable_job_token_refunds_buyer() -> None:
    """A token whose escrow key resolves to no market job has no delivery
    evidence at all — fail closed and refund."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_orphan", "r_orphan"))
        await session.commit()

    rpc = ScriptedRPC()
    sweeper = IpfsRentalSweeper(batch_size=200, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_orphan")
        assert token is not None
        assert token.status == "refunded"
    assert "r_orphan" in rpc.refunded
    assert "r_orphan" not in rpc.released


@pytest.mark.asyncio
async def test_open_dispute_freezes_settlement_until_cleared() -> None:
    """An open dispute freezes BOTH directions (mirror of #1835 F1): the
    token expires but neither release nor refund fires; clearing the
    dispute lets the next pass settle on the delivery evidence."""
    now = datetime.now(UTC).replace(tzinfo=None)
    async with _session_factory() as session:
        session.add(_expired_token("ak_disputed", "r_disputed"))
        session.add(
            _confirmed_job(
                "r_disputed",
                disputed_at=now - timedelta(hours=1),
                dispute_cleared_at=None,
            )
        )
        await session.commit()

    rpc = ScriptedRPC()
    sweeper = IpfsRentalSweeper(batch_size=200, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_disputed")
        assert token is not None
        assert token.status == "expired"  # access ended; settlement frozen
        assert token.tx_hash is None
        assert token.settle_deferral_first_at is None  # deliberate freeze, not a deferral
    assert "r_disputed" not in rpc.released and "r_disputed" not in rpc.refunded

    async with _session_factory() as session:
        job = await session.get(MarketJob, "r_disputed")
        job.dispute_cleared_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()

    await sweeper.sweep_once()
    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_disputed")
        assert token is not None
        assert token.status == "released"
    assert "r_disputed" in rpc.released


@pytest.mark.asyncio
async def test_refund_pending_status_is_now_swept() -> None:
    """status='refund_pending' joined the sweep set — a flagged token is
    actually refunded now instead of sitting forever."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_flagged", "r_flagged", status="refund_pending"))
        session.add(_confirmed_job("r_flagged"))
        await session.commit()

    rpc = ScriptedRPC()
    sweeper = IpfsRentalSweeper(batch_size=200, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_flagged")
        assert token is not None
        assert token.status == "refunded"
    assert "r_flagged" in rpc.refunded
    assert "r_flagged" not in rpc.released


class HashlessSettleRPC(ScriptedRPC):
    """Settle answers ``{success: true}`` with no ``tx_hash`` — the chain may
    still have settled and recorded the verdict on the escrow row (#2860)."""

    def __init__(
        self,
        escrow_rows: dict[str, dict[str, Any]] | None = None,
        txs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.escrow_rows = escrow_rows or {}
        self.txs = txs or {}
        self.get_tx_calls: list[str] = []

    async def release_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.released.append(job_id)
        return {"success": True}

    async def refund_escrow(self, job_id: str) -> dict[str, Any] | None:
        self.refunded.append(job_id)
        return {"success": True}

    async def verify_escrow(self, job_id: str) -> dict[str, Any] | None:
        row = self.escrow_rows.get(job_id)
        return dict(row) if row is not None else None

    async def get_transaction(self, tx_hash: str) -> dict[str, Any] | None:
        self.get_tx_calls.append(tx_hash)
        return self.txs.get(tx_hash)


@pytest.mark.asyncio
async def test_hashless_release_success_adopts_sealed_verdict() -> None:
    """#2860: {success:true} without tx_hash on a settled escrow must adopt the
    escrow row's sealed release hash — not defer to settlement_failed."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_hl_rel", "r_hl_rel"))
        session.add(_confirmed_job("r_hl_rel"))
        await session.commit()

    rpc = HashlessSettleRPC(
        escrow_rows={"r_hl_rel": {"state": "released", "release_tx_hash": "0xrel_sealed"}},
        txs={"0xrel_sealed": {"block_height": 42, "status": "confirmed"}},
    )
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_hl_rel")
        assert token is not None
        assert token.status == "released"
        assert token.tx_hash == "0xrel_sealed"
        assert token.settle_deferral_first_at is None
    assert rpc.get_tx_calls == ["0xrel_sealed"]


@pytest.mark.asyncio
async def test_hashless_refund_success_adopts_sealed_verdict() -> None:
    """#2860: same adoption on the refund leg."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_hl_ref", "r_hl_ref", status="refund_pending"))
        session.add(_confirmed_job("r_hl_ref"))
        await session.commit()

    rpc = HashlessSettleRPC(
        escrow_rows={"r_hl_ref": {"state": "refunded", "refund_tx_hash": "0xref_sealed"}},
        txs={"0xref_sealed": {"block_height": 43, "status": "confirmed"}},
    )
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_hl_ref")
        assert token is not None
        assert token.status == "refunded"
        assert token.tx_hash == "0xref_sealed"
        assert token.settle_deferral_first_at is None


@pytest.mark.asyncio
async def test_hashless_success_adopts_opposite_verdict() -> None:
    """#2860: the escrow row is authoritative — a release request that finds a
    sealed refunded verdict adopts 'refunded', not 'released'."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_hl_opp", "r_hl_opp"))
        session.add(_confirmed_job("r_hl_opp"))
        await session.commit()

    rpc = HashlessSettleRPC(
        escrow_rows={"r_hl_opp": {"state": "refunded", "refund_tx_hash": "0xref_opp"}},
        txs={"0xref_opp": {"block_height": 44, "status": "confirmed"}},
    )
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_hl_opp")
        assert token is not None
        assert token.status == "refunded"
        assert token.tx_hash == "0xref_opp"


@pytest.mark.asyncio
async def test_hashless_success_with_locked_escrow_still_defers() -> None:
    """Guard: hashless success + escrow still locked → ordinary deferral."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_hl_lock", "r_hl_lock"))
        session.add(_confirmed_job("r_hl_lock"))
        await session.commit()

    rpc = HashlessSettleRPC(escrow_rows={"r_hl_lock": {"state": "funded"}})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_hl_lock")
        assert token is not None
        assert token.status == "expired"
        assert token.tx_hash is None
        assert token.settle_deferral_first_at is not None
    assert rpc.get_tx_calls == []


@pytest.mark.asyncio
async def test_hashless_success_unsealed_hash_still_defers() -> None:
    """Guard: an adopted verdict needs a SEALED tx — an unsealed or unknown
    hash keeps deferring (S-8 dead-hash shape)."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_hl_unsealed", "r_hl_unsealed"))
        session.add(_confirmed_job("r_hl_unsealed"))
        await session.commit()

    rpc = HashlessSettleRPC(
        escrow_rows={"r_hl_unsealed": {"state": "released", "release_tx_hash": "0xnot_sealed"}},
        txs={"0xnot_sealed": {}},  # present but no block_height
    )
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_hl_unsealed")
        assert token is not None
        assert token.status == "expired"
        assert token.tx_hash is None
        assert token.settle_deferral_first_at is not None


@pytest.mark.asyncio
async def test_mismatched_escrow_ids_go_terminal_immediately() -> None:
    """#4561: a token whose rental_id disagrees with its escrow_contract_id
    is deterministic corruption (or a steering row) — no pass can ever
    settle it. The refusal must be terminal and loud, not a scan-set row
    warning every interval forever (and, pre-fix, pinned at the head of
    the least-recently-processed queue since the early return never even
    bumped updated_at)."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_mismatch", "r_rental_x", escrow_contract_id="escrow_FOREIGN"))
        await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_mismatch")
        assert token is not None
        assert token.status == "settlement_failed"
        assert token.tx_hash is None
    # Nothing was settled for the mismatched keys — the refusal stands, no
    # money moved either way. (The suite shares one throwaway database, so
    # residue rows from sibling tests may legitimately settle in the same
    # sweep — assert on this row's keys, not the global lists.)
    assert "r_rental_x" not in rpc.released
    assert "escrow_FOREIGN" not in rpc.released
    assert "r_rental_x" not in rpc.refunded
    assert "escrow_FOREIGN" not in rpc.refunded


@pytest.mark.asyncio
async def test_mismatched_token_leaves_the_scan_set() -> None:
    """#4561: once terminal, the steering row is never processed again —
    the second sweep finds no eligible rows at all."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_mismatch2", "r_rental_y", escrow_contract_id="escrow_FOREIGN2"))
        await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()
    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_mismatch2")
        assert token is not None
        assert token.status == "settlement_failed"
        processed_at = token.updated_at
    # A second sweep must not reprocess the terminal row — updated_at is
    # bumped on every processing pass, so an unchanged timestamp is proof
    # the scan no longer sees it. (Residue rows from sibling tests make the
    # global sweep counts meaningless in this shared-database suite.)
    await sweeper.sweep_once()
    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_mismatch2")
        assert token is not None
        assert token.updated_at == processed_at


@pytest.mark.asyncio
async def test_matching_ids_still_settle_normally() -> None:
    """#4561 guard against overreach: rental_id == escrow_contract_id is
    the normal shape and must keep settling."""
    async with _session_factory() as session:
        session.add(_expired_token("ak_match", "r_match"))
        session.add(_confirmed_job("r_match"))
        await session.commit()

    rpc = FakeBlockchainRPCClient()
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_match")
        assert token is not None
        assert token.status == "released"
    assert rpc.released == ["r_match"]


@pytest.mark.asyncio
async def test_sealed_lock_under_absent_row_stays_non_terminal() -> None:
    """#4561 respin — the validator probe: settle release fails, the local
    escrow row is absent, but a SEALED ESCROW_LOCK exists in chain history
    (raw submission, node DB rebuild). Funds ARE locked — terminalizing as
    settlement_failed hides them from every future scan. The token must
    stay expired/held for operator recovery, before AND past the bound."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_sealed", "r_sealed", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_sealed"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_sealed"}, missing={"r_sealed"})
    rpc.sealed_locks["r_sealed"] = {"tx_type": "ESCROW_LOCK", "job_id": "r_sealed"}
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_sealed")
        assert token is not None
        assert token.status == "expired"

    # and past the time bound the sealed lock still blocks terminalization
    bound_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=8)
    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_sealed")
        token.settle_deferral_first_at = bound_at
        await session.commit()
    sweeper2 = IpfsRentalSweeper(
        batch_size=10, refund_grace_seconds=0, settle_max_seconds=3600, rpc_client=rpc, session_factory=_session_factory
    )
    await sweeper2.sweep_once()
    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_sealed")
        assert token is not None
        assert token.status == "expired"


@pytest.mark.asyncio
async def test_live_mempool_lock_stays_non_terminal() -> None:
    """#4561 respin: no row, no sealed lock — but a live matching lock in
    the buyer-scoped mempool. It can still seal; terminalizing strands it."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_memp", "r_memp", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_memp"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_memp"}, missing={"r_memp"})
    rpc.pending_locks["r_memp"] = [{"tx_type": "ESCROW_LOCK", "payload": {"job_id": "r_memp"}}]
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_memp")
        assert token is not None
        assert token.status == "expired"


@pytest.mark.asyncio
async def test_inconclusive_mempool_probe_stays_non_terminal() -> None:
    """#4561 respin: truncated/missing pre-eviction mempool metadata is
    inconclusive, never absent — the fail-closed client raises and the
    token stays non-terminal."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_incon", "r_incon", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_incon"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_incon"}, missing={"r_incon"})

    async def inconclusive(job_id, buyer, **kw):
        raise RuntimeError("mempool response lacks pre-eviction completeness metadata")

    rpc.find_pending_escrow_locks = inconclusive
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_incon")
        assert token is not None
        assert token.status == "expired"


@pytest.mark.asyncio
async def test_proven_phantom_still_terminalizes() -> None:
    """#4561 respin: the genuine never-existent case — all three legs
    positively empty — must still escape the scan set terminally."""
    first_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)
    async with _session_factory() as session:
        session.add(_expired_token("ak_true", "r_true", settle_deferral_first_at=first_at))
        session.add(_confirmed_job("r_true"))
        await session.commit()

    rpc = ScriptedRPC(fail_release={"r_true"}, missing={"r_true"})
    sweeper = IpfsRentalSweeper(batch_size=10, refund_grace_seconds=0, rpc_client=rpc, session_factory=_session_factory)
    await sweeper.sweep_once()

    async with _session_factory() as session:
        token = await session.get(IpfsRentalToken, "ak_true")
        assert token is not None
        assert token.status == "settlement_failed"
