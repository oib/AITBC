"""Pins for #3221 (AUDIT-POOLHUB-DEREGISTERED-MINER-ID-REUSE-INHERITS-UNPAID-SHARES-AND-RETRY-PAYOUTS-1).

``DELETE /v1/miners/{id}`` removed the registration but left
``reward_shares`` and ``reward_payouts`` keyed by the bare ``miner_id``.
The payout path resolves the wallet from the id's CURRENT registration,
so whoever re-registered a deleted id collected its unpaid shares and
re-armed 'retry' payouts to their own wallet.

Fix: deregistration sets ``voided`` on both tables in the same
transaction; the share query, the reconcile sweep, the claim-resurrect
path and a pre-resubmit re-check all refuse voided rows; and
``record_verified_share`` writes born-voided rows when no registration
exists (late/replayed feed evidence must not mint payable shares for a
future re-registrant).

These run on real SQLite sessions — ``FakeSession`` cannot evaluate the
``voided`` filters.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app.routers.miners import deregister_miner
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import Base, Miner, RewardPayout, RewardShare
from poolhub.services.reward_shares import record_verified_share

CHAIN = "ait-hub"
EVIDENCE = "0x" + "ab" * 32


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _client() -> PoolHubBlockchainClient:
    return PoolHubBlockchainClient()


def _miner(miner_id: str, wallet: str = "0x" + "11" * 20) -> Miner:
    return Miner(
        miner_id=miner_id,
        api_key_hash="x" * 64,
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=24.0,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=4,
        base_price=Decimal("0.01"),
        region="eu-1",
        wallet_address=wallet,
    )


def _share(miner_id: str, epoch: int = 0, voided: bool = False) -> RewardShare:
    return RewardShare(
        miner_id=miner_id,
        chain_id=CHAIN,
        epoch_number=epoch,
        shares=100,
        jobs_completed=1,
        source="verified_chain",
        evidence_tx_hash=EVIDENCE,
        verified=True,
        voided=voided,
    )


@pytest.mark.asyncio
async def test_deregister_voids_shares_and_payouts_but_retains_rows(session_factory) -> None:
    """The delete keeps the audit rows but flags every share and payout
    row voided — unpaid value can never be collected by a re-registered id."""
    async with session_factory() as s:
        s.add(_miner("miner-1"))
        s.add(_share("miner-1"))
        s.add(RewardPayout(miner_id="miner-1", chain_id=CHAIN, epoch_number=0, amount=100, status="retry"))
        s.add(RewardPayout(miner_id="miner-1", chain_id=CHAIN, epoch_number=1, amount=50, status="paid"))
        await s.commit()

    async with session_factory() as s:
        redis = MagicMock()
        redis.delete = AsyncMock()
        redis.zrem = AsyncMock()
        await deregister_miner("miner-1", s, redis, {"role": "operator"})  # type: ignore[arg-type]

    async with session_factory() as s:
        shares = (await s.execute(select(RewardShare).where(RewardShare.miner_id == "miner-1"))).scalars().all()
        payouts = (await s.execute(select(RewardPayout).where(RewardPayout.miner_id == "miner-1"))).scalars().all()
        assert len(shares) == 1 and shares[0].voided is True
        assert len(payouts) == 2 and all(p.voided for p in payouts)
        # Statuses are untouched — 'paid' stays paid, 'retry' stays retry;
        # the voided flag is what makes them terminal.
        assert {p.status for p in payouts} == {"paid", "retry"}


@pytest.mark.asyncio
async def test_verified_shares_by_epoch_excludes_voided(session_factory) -> None:
    """After deregistration + re-registration the payout share query must
    not see the deleted registration's shares."""
    async with session_factory() as s:
        s.add(_miner("miner-1"))
        s.add(_share("miner-1", epoch=0))
        s.add(_share("miner-1", epoch=1, voided=True))
        s.add(_share("miner-2", epoch=0))
        await s.commit()

    async with session_factory() as s:
        grouped = await _client()._verified_shares_by_epoch(s)

    epoch0 = grouped.get(0, {})
    assert epoch0.get("miner-1") == 100
    assert epoch0.get("miner-2") == 100
    # The voided epoch-1 row contributes nothing.
    assert 1 not in grouped or "miner-1" not in grouped[1]


@pytest.mark.asyncio
async def test_reconcile_sweep_skips_voided_retry_rows(session_factory) -> None:
    """A 'retry' row voided at deregistration is invisible to the
    reconcile sweep — it can never be resubmitted to a new wallet."""
    async with session_factory() as s:
        old = datetime.now(UTC) - timedelta(hours=1)
        s.add(_miner("miner-1"))
        s.add(
            RewardPayout(
                miner_id="miner-1",
                chain_id=CHAIN,
                epoch_number=0,
                amount=100,
                status="retry",
                voided=True,
                created_at=old,
            )
        )
        s.add(
            RewardPayout(
                miner_id="miner-2",
                chain_id=CHAIN,
                epoch_number=0,
                amount=100,
                status="retry",
                created_at=old,
            )
        )
        await s.commit()

    client = _client()
    reconcile = AsyncMock(return_value=("paid", False))
    with patch.object(client, "_reconcile_row", reconcile):
        async with session_factory() as s:
            summary = await client.reconcile_payouts(s, min_age_seconds=0)

    assert summary["checked"] == 1, "only the unvoided retry row may be swept"
    assert reconcile.await_count == 1
    swept = reconcile.await_args.args[1]
    assert swept.miner_id == "miner-2"


@pytest.mark.asyncio
async def test_claim_payout_refuses_voided_retry_row(session_factory) -> None:
    """The claim-resurrect path must not re-arm a voided 'retry' row for a
    re-registered id."""
    async with session_factory() as s:
        s.add(
            RewardPayout(
                miner_id="miner-1",
                chain_id=CHAIN,
                epoch_number=7,
                amount=500,
                status="retry",
                voided=True,
            )
        )
        await s.commit()

    async with session_factory() as s:
        claim = await _client()._claim_payout(session=s, miner_id="miner-1", epoch_number=7, amount=500)
        assert claim is None


@pytest.mark.asyncio
async def test_record_verified_share_born_voided_without_registration(session_factory) -> None:
    """Feed evidence arriving while no registration exists must not mint
    payable shares for a future re-registrant."""
    async with session_factory() as s:
        row = await record_verified_share(
            s,
            miner_id="miner-ghost",
            chain_id=CHAIN,
            epoch_number=0,
            shares=100,
            evidence_tx_hash=EVIDENCE,
        )
        assert row.voided is True

    async with session_factory() as s:
        s.add(_miner("miner-live"))
        await s.commit()
    async with session_factory() as s:
        row = await record_verified_share(
            s,
            miner_id="miner-live",
            chain_id=CHAIN,
            epoch_number=0,
            shares=100,
            evidence_tx_hash="0x" + "cd" * 32,
        )
        assert row.voided is False


@pytest.mark.asyncio
async def test_deregister_then_reregister_collects_nothing(session_factory) -> None:
    """End-to-end: shares + a retry payout earned under registration A are
    invisible to registration B after the id is deleted and re-registered
    with a different wallet."""
    async with session_factory() as s:
        s.add(_miner("miner-1", wallet="0x" + "aa" * 20))
        s.add(_share("miner-1", epoch=0))
        s.add(
            RewardPayout(
                miner_id="miner-1",
                chain_id=CHAIN,
                epoch_number=0,
                amount=100,
                status="retry",
                recipient="0x" + "aa" * 20,
            )
        )
        await s.commit()

    async with session_factory() as s:
        redis = MagicMock()
        redis.delete = AsyncMock()
        redis.zrem = AsyncMock()
        await deregister_miner("miner-1", s, redis, {"role": "operator"})  # type: ignore[arg-type]

    # Legitimate operator re-registers the same id with their own wallet.
    async with session_factory() as s:
        s.add(_miner("miner-1", wallet="0x" + "bb" * 20))
        await s.commit()

    async with session_factory() as s:
        client = _client()
        grouped = await client._verified_shares_by_epoch(s)
        assert grouped.get(0, {}).get("miner-1") is None
        wallet = await client._miner_wallet_address(s, "miner-1")
        assert wallet == "0x" + "bb" * 20
        # The old retry row still occupies the (miner, chain, epoch) slot —
        # the new registration cannot claim epoch 0 at all.
        claim = await client._claim_payout(session=s, miner_id="miner-1", epoch_number=0, amount=999)
        assert claim is None
