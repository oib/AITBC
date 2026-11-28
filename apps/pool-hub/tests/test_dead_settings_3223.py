"""#3223: POOLHUB_SLA_THRESHOLDS reaches SLACollector; the dead Settings
fields (bind_host/bind_port, allowed_origins, prometheus_namespace,
agent_coordinator_url, reward_sync_interval_blocks,
capacity_forecast_hours, capacity_alert_threshold_pct) are gone."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.models import Base, Miner
from poolhub.services.sla_collector import SLACollector
from poolhub.settings import Settings, settings

DEAD_FIELDS = (
    "bind_host",
    "bind_port",
    "allowed_origins",
    "prometheus_namespace",
    "agent_coordinator_url",
    "reward_sync_interval_blocks",
    "capacity_forecast_hours",
    "capacity_alert_threshold_pct",
)

_SRC = Path(__file__).resolve().parents[1] / "src" / "poolhub"


class TestDeadSettingsRemoved:
    def test_fields_absent_from_settings(self):
        for name in DEAD_FIELDS:
            assert name not in Settings.model_fields, name

    def test_no_production_readers(self):
        offenders = []
        for path in _SRC.rglob("*.py"):
            if path.name == "settings.py":
                continue
            text = path.read_text()
            for name in DEAD_FIELDS:
                if re.search(rf"settings\.{name}\b", text):
                    offenders.append(f"{path.relative_to(_SRC)}:{name}")
        assert not offenders, offenders

    def test_live_knobs_still_present(self):
        for name in (
            "sla_thresholds",
            "sla_collection_interval_seconds",
            "reward_poll_interval_seconds",
            "coordinator_billing_url",
        ):
            assert name in Settings.model_fields, name


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _miner(miner_id: str) -> Miner:
    return Miner(
        miner_id=miner_id,
        api_key_hash=miner_id.ljust(64, "x")[:64],
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=24.0,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=4,
        base_price=Decimal("0.01"),
        wallet_address="0x" + "ab" * 20,
        last_seen_at=datetime.now(UTC),
    )


class TestSlaThresholdsWired:
    def test_collector_defaults_come_from_settings(self):
        collector = SLACollector(None)
        assert collector.sla_thresholds == settings.sla_thresholds
        assert collector.sla_thresholds["uptime_pct"] == 95.0

    def test_explicit_thresholds_override(self):
        collector = SLACollector(None, {"uptime_pct": 50.0})
        assert collector.sla_thresholds == {"uptime_pct": 50.0}

    @pytest.mark.asyncio
    async def test_configured_threshold_drives_violation(self, session_factory):
        async with session_factory() as session:
            session.add(_miner("miner-x"))
            session.add(_miner("miner-y"))
            session.add(_miner("miner-z"))
            await session.commit()

            relaxed = SLACollector(session, {"uptime_pct": 50.0})
            ok = await relaxed.record_sla_metric("miner-x", "uptime_pct", 60.0)
            assert ok.is_violation is False

            strict = SLACollector(session)  # settings default: 95.0
            bad = await strict.record_sla_metric("miner-y", "uptime_pct", 60.0)
            assert bad.is_violation is True
            assert bad.threshold == 95.0
