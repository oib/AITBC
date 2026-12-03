"""#3898 pins — pool-hub residual bundle.

* ``_verified_shares_by_epoch`` streams rows (``session.stream`` +
  ``yield_per``) and still aggregates epoch -> miner -> shares correctly.
* ``_purge_settled_reward_epochs`` deletes shares+payouts+evidence ONLY for
  epochs that are past the retention floor, fully covered by terminal
  payout rows, and free of live payouts — never for share-only epochs
  (payable-by-absence) or epochs inside the window.
* Miner deregister bulk-deletes cascade children instead of ORM-loading
  them (functional equivalence pinned; the memory win is structural).
* ``_purge_batch`` commits per batch, not once per sweep.
* ``/health`` caches ``miners_online`` briefly; failures are never cached.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app.routers import health as health_router
from poolhub.app.routers.miners import deregister_miner
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import (
    Base,
    Feedback,
    Miner,
    MinerStatus,
    RewardPayout,
    RewardShare,
    RewardShareEvidence,
    ServiceConfig,
    SLAMetric,
    SLAViolation,
)
from poolhub.services.reward_shares import VERIFIED_CHAIN_SOURCE
from poolhub.services.sla_collector import SLACollector
from poolhub.settings import settings

CHAIN = "ait-hub"


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _client(
    retention_epochs: int = 1000,
    evidence_retention_epochs: int = 10000,
) -> PoolHubBlockchainClient:
    return PoolHubBlockchainClient(
        retention_epochs=retention_epochs,
        evidence_retention_epochs=evidence_retention_epochs,
    )


def _share(miner_id: str, epoch: int, *, voided: bool = False, verified: bool = True) -> RewardShare:
    return RewardShare(
        miner_id=miner_id,
        chain_id=CHAIN,
        epoch_number=epoch,
        shares=100,
        jobs_completed=1,
        source=VERIFIED_CHAIN_SOURCE,
        evidence_tx_hash=f"0x{miner_id}-{epoch}",
        verified=verified,
        voided=voided,
    )


def _evidence(miner_id: str, epoch: int) -> RewardShareEvidence:
    return RewardShareEvidence(
        evidence_tx_hash=f"0x{miner_id}-{epoch}",
        miner_id=miner_id,
        chain_id=CHAIN,
        epoch_number=epoch,
        shares=100,
        jobs_completed=1,
        source=VERIFIED_CHAIN_SOURCE,
    )


def _payout(miner_id: str, epoch: int, status: str = "paid", **kw) -> RewardPayout:
    defaults = {
        "miner_id": miner_id,
        "chain_id": CHAIN,
        "epoch_number": epoch,
        "amount": 100,
        "status": status,
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


async def _counts(session, model, epoch: int | None = None) -> int:
    stmt = select(func.count()).select_from(model).where(model.chain_id == CHAIN)
    if epoch is not None:
        stmt = stmt.where(model.epoch_number == epoch)
    return (await session.execute(stmt)).scalar_one()


class TestVerifiedSharesStreaming:
    @pytest.mark.asyncio
    async def test_stream_aggregates_across_epochs(self, session_factory):
        async with session_factory() as s:
            s.add(_share("m1", 0))
            s.add(_share("m2", 0))
            s.add(_share("m1", 1))
            s.add(_share("m3", 2, verified=False))  # unverified: excluded
            s.add(_share("m1", 3, voided=True))  # voided: excluded
            await s.commit()

        async with session_factory() as s:
            by_epoch = await _client()._verified_shares_by_epoch(s)

        assert by_epoch == {0: {"m1": 100, "m2": 100}, 1: {"m1": 100}}


class TestSettledEpochPurge:
    @pytest.mark.asyncio
    async def test_settled_epoch_purges_shares_payouts_but_keeps_evidence(self, session_factory):
        """Epoch 5: two shareholders, both 'paid' — shares and payouts
        disappear, but evidence rows STAY: they are the #3216 replay
        guard, and deleting them would let a replayed evidence_tx_hash
        re-register shares and pay the epoch a second time."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_share("m2", 5))
            s.add(_evidence("m1", 5))
            s.add(_evidence("m2", 5))
            s.add(_payout("m1", 5, "paid"))
            s.add(_payout("m2", 5, "paid"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 1
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 0
            assert await _counts(s, RewardPayout, epoch=5) == 0
            assert (
                await s.execute(
                    select(func.count()).select_from(RewardShareEvidence).where(RewardShareEvidence.epoch_number == 5)
                )
            ).scalar_one() == 2

    @pytest.mark.asyncio
    async def test_coverage_is_set_difference_not_count(self, session_factory):
        """Validator counter-example: shares={m1}, payouts={m2(voided)}.
        The old count check saw 1 payout miner vs 1 share miner and
        purged — forgetting m1's owed reward. Set difference sees m1 has
        no payout row → epoch survives."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_payout("m2", 5, "paid", voided=True))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 1
            assert await _counts(s, RewardPayout, epoch=5) == 1

    @pytest.mark.asyncio
    async def test_payout_for_non_share_miner_does_not_cover(self, session_factory):
        """m2's terminal payout must not count toward m1's coverage —
        only a payout row for m1 itself settles m1's pair."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_share("m2", 5))
            s.add(_payout("m2", 5, "paid"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 2

    @pytest.mark.asyncio
    async def test_evidence_purges_only_past_deeper_floor(self, session_factory):
        """Evidence for a purged epoch survives the share floor but is
        dropped once it passes the deeper evidence floor — while evidence
        for an epoch whose shares survive is kept regardless of age."""
        async with session_factory() as s:
            # Epoch 5: settled + purged at floor 8 (latest_payable=10,
            # retention=2) — its evidence stays until evidence_floor.
            s.add(_share("m1", 5))
            s.add(_evidence("m1", 5))
            s.add(_payout("m1", 5, "paid"))
            # Epoch 6: shares but NO payouts — never purgeable; its
            # evidence must survive even past the evidence floor.
            s.add(_share("m2", 6))
            s.add(_evidence("m2", 6))
            await s.commit()

        async with session_factory() as s:
            # evidence_retention=4 → evidence_floor = 10-4 = 6: epoch 5's
            # evidence (shares gone) drops, epoch 6's stays (shares live).
            purged = await _client(retention_epochs=2, evidence_retention_epochs=4)._purge_settled_reward_epochs(
                s, latest_payable=10
            )

        assert purged == 1
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 0
            assert (
                await s.execute(
                    select(func.count()).select_from(RewardShareEvidence).where(RewardShareEvidence.epoch_number == 5)
                )
            ).scalar_one() == 0
            assert (
                await s.execute(
                    select(func.count()).select_from(RewardShareEvidence).where(RewardShareEvidence.epoch_number == 6)
                )
            ).scalar_one() == 1
            assert await _counts(s, RewardShare, epoch=6) == 1

    @pytest.mark.asyncio
    async def test_epoch_with_live_payout_is_kept(self, session_factory):
        """A non-voided 'pending' payout keeps the whole epoch — the
        reconcile sweep still owns it."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_payout("m1", 5, "pending"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 1
            assert await _counts(s, RewardPayout, epoch=5) == 1

    @pytest.mark.asyncio
    async def test_retry_eligible_payout_keeps_epoch(self, session_factory):
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_payout("m1", 5, "retry", reconcile_attempts=1))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 1

    @pytest.mark.asyncio
    async def test_shares_without_payouts_are_never_purged(self, session_factory):
        """An epoch skipped by the submission cap has shares but no payout
        rows — deleting it would silently erase owed rewards."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 1

    @pytest.mark.asyncio
    async def test_uncovered_shareholder_keeps_epoch(self, session_factory):
        """m2 has shares but no payout row — payable-by-absence must not be
        forgotten, so the whole epoch survives even though m1 is 'paid'."""
        async with session_factory() as s:
            s.add(_share("m1", 5))
            s.add(_share("m2", 5))
            s.add(_payout("m1", 5, "paid"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=5) == 2
            assert await _counts(s, RewardPayout, epoch=5) == 1

    @pytest.mark.asyncio
    async def test_epoch_inside_window_is_kept(self, session_factory):
        async with session_factory() as s:
            s.add(_share("m1", 9))
            s.add(_payout("m1", 9, "paid"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 0
        async with session_factory() as s:
            assert await _counts(s, RewardShare, epoch=9) == 1

    @pytest.mark.asyncio
    async def test_voided_payout_does_not_block_purge(self, session_factory):
        """Voided rows are terminal for every live path — an epoch whose
        payouts are all paid/voided still purges."""
        async with session_factory() as s:
            s.add(_share("m1", 5, voided=True))
            s.add(_share("m2", 5))
            s.add(_payout("m1", 5, "paid", voided=True))
            s.add(_payout("m2", 5, "exhausted"))
            await s.commit()

        async with session_factory() as s:
            purged = await _client(retention_epochs=2)._purge_settled_reward_epochs(s, latest_payable=10)

        assert purged == 1


def _miner(miner_id: str) -> Miner:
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
        wallet_address="0x" + "11" * 20,
    )


class TestDeregisterBulkDelete:
    @pytest.mark.asyncio
    async def test_children_deleted_with_miner(self, session_factory):
        """All five cascade child tables empty after deregister — same
        outcome as the ORM cascade, without loading the rows."""
        async with session_factory() as s:
            s.add(_miner("miner-1"))
            s.add(MinerStatus(miner_id="miner-1"))
            s.add(Feedback(miner_id="miner-1", job_id="j1", outcome="ok"))
            s.add(ServiceConfig(miner_id="miner-1", service_type="llm"))
            s.add(SLAMetric(miner_id="miner-1", metric_type="uptime", metric_value=99.0, threshold=95.0))
            s.add(
                SLAViolation(
                    miner_id="miner-1",
                    violation_type="uptime",
                    severity="low",
                    metric_value=90.0,
                    threshold=95.0,
                )
            )
            await s.commit()

        async with session_factory() as s:
            redis = MagicMock()
            redis.delete = AsyncMock()
            redis.zrem = AsyncMock()
            await deregister_miner("miner-1", s, redis, {"role": "operator"})  # type: ignore[arg-type]

        async with session_factory() as s:
            assert (await s.get(Miner, "miner-1")) is None
            for model in (MinerStatus, Feedback, ServiceConfig, SLAMetric, SLAViolation):
                remaining = (await s.execute(select(func.count()).select_from(model))).scalar_one()
                assert remaining == 0, model.__tablename__


class TestRetentionBatchCommits:
    @pytest.mark.asyncio
    async def test_commit_per_batch(self, session_factory, monkeypatch):
        monkeypatch.setattr(settings, "sla_retention_batch_size", 2)
        old = datetime.now(UTC) - timedelta(days=settings.sla_metrics_retention_days + 1)
        async with session_factory() as s:
            s.add(_miner("miner-1"))
            for i in range(5):
                s.add(
                    SLAMetric(
                        miner_id="miner-1",
                        metric_type=f"m{i}",
                        metric_value=1.0,
                        threshold=0.0,
                        timestamp=old,
                    )
                )
            await s.commit()

        commits = 0
        real_commit = None
        async with session_factory() as s:
            real_commit = s.commit

            async def counting_commit():
                nonlocal commits
                commits += 1
                await real_commit()

            s.commit = counting_commit  # type: ignore[method-assign]
            await SLACollector(s).purge_expired_sla_data()

        # 5 rows / batch 2 → 3 delete batches → ≥3 commits inside
        # _purge_batch alone (plus whatever the sweep commits around it).
        assert commits >= 3


class TestHealthMinersCache:
    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi.testclient import TestClient

        from poolhub.app import deps
        from poolhub.app.main import app

        health_router._miners_online_cache = None
        calls = {"n": 0}

        class _Repo:
            def __init__(self, session, redis):
                pass

            async def list_active_miners(self):
                calls["n"] += 1
                return [object(), object()]

        class _Session:
            async def execute(self, stmt):
                return MagicMock(scalar_one_or_none=MagicMock(return_value=1))

        class _Redis:
            async def ping(self):
                return True

        app.dependency_overrides[deps.db_session_dep] = lambda: _Session()
        app.dependency_overrides[deps.redis_dep] = lambda: _Redis()
        monkeypatch.setattr(health_router, "MinerRepository", _Repo)
        try:
            yield TestClient(app, raise_server_exceptions=False), calls
        finally:
            health_router._miners_online_cache = None
            app.dependency_overrides.clear()

    def test_second_call_within_ttl_skips_scan(self, client):
        c, calls = client
        first = c.get("/health")
        second = c.get("/health")
        assert first.status_code == 200 and second.status_code == 200
        assert second.json()["miners_online"] == 2
        assert calls["n"] == 1

    def test_failure_is_not_cached(self, client, monkeypatch):
        c, calls = client

        class _FailRepo:
            def __init__(self, session, redis):
                pass

            async def list_active_miners(self):
                calls["n"] += 1
                raise OSError("boom")

        monkeypatch.setattr(health_router, "MinerRepository", _FailRepo)
        health_router._miners_online_cache = None
        resp = c.get("/health")
        assert resp.status_code == 503
        assert resp.json()["miners_error"] == "miners_query_failed"
        # A subsequent call re-queries — the failure was not cached.
        resp2 = c.get("/health")
        assert resp2.status_code == 503
        assert calls["n"] == 2
