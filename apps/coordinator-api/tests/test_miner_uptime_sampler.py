"""Tests for the miner uptime sampler (#3135 REP-UPTIME-1)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from coordinator_api.contexts.infrastructure.domain.miner import Miner
from coordinator_api.contexts.infrastructure.domain.miner_uptime_sample import MinerUptimeSample
from coordinator_api.contexts.infrastructure.services.jobs import _MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS
from coordinator_api.contexts.infrastructure.services.miner_uptime_sampler import (
    MinerUptimeSampler,
    sampler_enabled,
)


@pytest.fixture
def sampler_session(db_engine) -> Generator[Session]:
    with Session(db_engine) as session:
        yield session


def _miner(
    session: Session,
    miner_id: str,
    *,
    status: str = "ONLINE",
    heartbeat_age_seconds: int = 0,
) -> Miner:
    """Create and persist a miner fixture."""
    miner = Miner(
        id=miner_id,
        status=status,
        last_heartbeat=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=heartbeat_age_seconds),
    )
    session.add(miner)
    session.commit()
    return miner


def _samples(session: Session, miner_id: str | None = None) -> list[MinerUptimeSample]:
    stmt = select(MinerUptimeSample)
    if miner_id is not None:
        stmt = stmt.where(MinerUptimeSample.miner_id == miner_id)
    return list(session.scalars(stmt).all())


@pytest.mark.unit
class TestMinerUptimeSampler:
    """MinerUptimeSampler records one availability sample per miner per bucket."""

    def test_run_once_writes_online_and_offline_samples(self, sampler_session):
        """Every miner gets one sample stamped with the online-bar verdict."""
        _miner(sampler_session, "fresh-miner", heartbeat_age_seconds=10)
        # ONLINE status but a heartbeat older than the dispatch cutoff -> offline.
        _miner(sampler_session, "stale-heartbeat-miner", heartbeat_age_seconds=_MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS + 60)
        # Fresh heartbeat but self-reported OFFLINE -> offline.
        _miner(sampler_session, "offline-miner", status="OFFLINE", heartbeat_age_seconds=10)

        sampler = MinerUptimeSampler(interval_seconds=60, session_factory=lambda: sampler_session)
        counts = sampler.run_once()

        assert counts["miners"] == 3
        assert counts["online"] == 1
        assert counts["offline"] == 2
        assert counts["written"] == 3
        assert counts["failed"] == 0

        by_miner = {s.miner_id: s for s in _samples(sampler_session)}
        assert set(by_miner) == {"fresh-miner", "stale-heartbeat-miner", "offline-miner"}
        assert by_miner["fresh-miner"].online is True
        assert by_miner["stale-heartbeat-miner"].online is False
        assert by_miner["offline-miner"].online is False

        # Bucket-aligned: with a 60 s interval sampled_at sits on a minute
        # boundary no older than one interval plus test slack.
        now = datetime.now(UTC).replace(tzinfo=None)
        for sample in by_miner.values():
            assert sample.sampled_at.second == 0
            assert sample.sampled_at.microsecond == 0
            age = (now - sample.sampled_at).total_seconds()
            assert 0 <= age < 130

    def test_run_once_is_bucket_idempotent(self, sampler_session):
        """A re-run inside the same bucket updates the row, never double-counts."""
        miner = _miner(sampler_session, "flaky-miner", heartbeat_age_seconds=10)

        # A day-sized bucket keeps both runs inside the same sampled_at slot.
        sampler = MinerUptimeSampler(interval_seconds=86400, session_factory=lambda: sampler_session)
        first = sampler.run_once()
        assert first["written"] == 1

        # Miner goes offline; the same bucket must reflect the new verdict.
        miner.status = "OFFLINE"
        sampler_session.add(miner)
        sampler_session.commit()

        second = sampler.run_once()
        assert second["written"] == 1
        assert second["online"] == 0
        assert second["offline"] == 1

        samples = _samples(sampler_session, "flaky-miner")
        assert len(samples) == 1
        assert samples[0].online is False

    def test_run_once_prunes_samples_past_retention(self, sampler_session):
        """Samples older than COORDINATOR_UPTIME_SAMPLE_RETENTION_DAYS are deleted."""
        _miner(sampler_session, "retention-miner", heartbeat_age_seconds=10)
        now = datetime.now(UTC).replace(tzinfo=None)
        sampler_session.add(
            MinerUptimeSample(
                miner_id="retention-miner",
                sampled_at=now - timedelta(days=40),
                online=True,
            )
        )
        sampler_session.commit()

        sampler = MinerUptimeSampler(
            interval_seconds=60,
            retention_days=30,
            session_factory=lambda: sampler_session,
        )
        counts = sampler.run_once()

        assert counts["pruned"] == 1
        remaining = _samples(sampler_session)
        assert len(remaining) == 1
        assert remaining[0].sampled_at > now - timedelta(days=30)

    def test_run_once_keeps_samples_inside_retention(self, sampler_session):
        """Samples younger than the retention window survive the prune."""
        _miner(sampler_session, "kept-miner", heartbeat_age_seconds=10)
        now = datetime.now(UTC).replace(tzinfo=None)
        sampler_session.add(
            MinerUptimeSample(
                miner_id="kept-miner",
                sampled_at=now - timedelta(days=10),
                online=False,
            )
        )
        sampler_session.commit()

        sampler = MinerUptimeSampler(
            interval_seconds=60,
            retention_days=30,
            session_factory=lambda: sampler_session,
        )
        counts = sampler.run_once()

        assert counts["pruned"] == 0
        assert len(_samples(sampler_session)) == 2

    def test_run_once_retention_zero_keeps_everything(self, sampler_session):
        """retention_days=0 disables pruning — an old sample must survive."""
        _miner(sampler_session, "forever-miner", heartbeat_age_seconds=10)
        now = datetime.now(UTC).replace(tzinfo=None)
        sampler_session.add(
            MinerUptimeSample(
                miner_id="forever-miner",
                sampled_at=now - timedelta(days=365),
                online=True,
            )
        )
        sampler_session.commit()

        sampler = MinerUptimeSampler(
            interval_seconds=60,
            retention_days=0,
            session_factory=lambda: sampler_session,
        )
        counts = sampler.run_once()

        assert counts["pruned"] == 0
        assert len(_samples(sampler_session)) == 2

    def test_sampler_reads_env_vars(self, sampler_session, monkeypatch):
        """Interval and retention come from COORDINATOR_UPTIME_SAMPLE_* env vars."""
        monkeypatch.setenv("COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS", "120")
        monkeypatch.setenv("COORDINATOR_UPTIME_SAMPLE_RETENTION_DAYS", "7")

        sampler = MinerUptimeSampler(session_factory=lambda: sampler_session)
        assert sampler.interval_seconds == 120
        assert sampler.retention_days == 7

    def test_sampler_env_fallback_on_garbage(self, sampler_session, monkeypatch):
        """Non-integer env values fall back to the defaults with a warning."""
        monkeypatch.setenv("COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS", "not-a-number")
        monkeypatch.setenv("COORDINATOR_UPTIME_SAMPLE_RETENTION_DAYS", "")

        sampler = MinerUptimeSampler(session_factory=lambda: sampler_session)
        assert sampler.interval_seconds == 60
        assert sampler.retention_days == 30

    def test_sampler_enabled_by_default(self, monkeypatch):
        """sampler_enabled() returns True when the env var is unset."""
        monkeypatch.delenv("COORDINATOR_UPTIME_SAMPLER_ENABLED", raising=False)
        assert sampler_enabled() is True

    def test_sampler_can_be_disabled(self, monkeypatch):
        """sampler_enabled() returns False when explicitly turned off."""
        monkeypatch.setenv("COORDINATOR_UPTIME_SAMPLER_ENABLED", "false")
        assert sampler_enabled() is False
