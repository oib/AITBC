"""MEM-LATENT-BOUNDS-1 (#3860): analytics alert list was windowed to 24h
but never count-capped, ``monitor --interval`` had no validation, and
realtime renders rescanned the full alert list once per chain."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import Mock

from aitbc_cli.core.analytics import ChainAlert, ChainAnalytics, ChainMetrics, MultiChainConfig


def _analytics(tmp_path, monkeypatch) -> ChainAnalytics:
    monkeypatch.setenv("AITBC_ANALYTICS_HISTORY", str(tmp_path / "analytics_metrics.json"))
    return ChainAnalytics(Mock(spec=MultiChainConfig))


def _alerting_metrics() -> ChainMetrics:
    return ChainMetrics(
        chain_id="c1",
        node_id="n1",
        timestamp=datetime.now(),
        block_height=1,
        tps=0.5,  # below tps_low threshold -> warning each check
        avg_block_time=None,
        gas_price=None,
        memory_usage_mb=None,
        disk_usage_mb=None,
        active_nodes=0,  # below node_count_low -> critical each check
        client_count=None,
        miner_count=None,
        agent_count=None,
        network_in_mb=None,
        network_out_mb=None,
    )


class TestAlertBounds:
    def test_alerts_count_is_capped(self, tmp_path, monkeypatch) -> None:
        analytics = _analytics(tmp_path, monkeypatch)
        analytics._max_alerts = 5
        metrics = _alerting_metrics()
        for _ in range(20):
            asyncio.run(analytics._check_alerts(metrics))
        # Two alerts per check (tps_low + node_count_low); the list must
        # stay at the cap and keep the NEWEST entries.
        assert len(analytics.alerts) == 5
        stamps = [a.timestamp for a in analytics.alerts]
        assert stamps == sorted(stamps)

    def test_alerts_window_prune_still_applies(self, tmp_path, monkeypatch) -> None:
        analytics = _analytics(tmp_path, monkeypatch)
        old = ChainAlert(
            chain_id="c1",
            alert_type="tps_low",
            severity="warning",
            message="old",
            timestamp=datetime(2000, 1, 1),
            threshold=1.0,
            current_value=0.5,
        )
        analytics.alerts.append(old)
        asyncio.run(analytics._check_alerts(_alerting_metrics()))
        assert old not in analytics.alerts
        assert len(analytics.alerts) == 2  # this check's two alerts only

    def test_chain_alert_counts(self, tmp_path, monkeypatch) -> None:
        analytics = _analytics(tmp_path, monkeypatch)
        for cid, n in (("a", 2), ("b", 1)):
            for _ in range(n):
                analytics.alerts.append(
                    ChainAlert(
                        chain_id=cid,
                        alert_type="tps_low",
                        severity="warning",
                        message="m",
                        timestamp=datetime.now(),
                        threshold=1.0,
                        current_value=0.5,
                    )
                )
        assert analytics.chain_alert_counts() == {"a": 2, "b": 1}


class TestMonitorIntervalValidation:
    def test_interval_zero_rejected(self, runner) -> None:
        from aitbc_cli.commands.analytics import monitor

        result = runner.invoke(monitor, ["--realtime", "--interval", "0"])
        assert result.exit_code != 0

    def test_interval_negative_rejected(self, runner) -> None:
        from aitbc_cli.commands.analytics import monitor

        result = runner.invoke(monitor, ["--realtime", "--interval=-3"])
        assert result.exit_code != 0

    def test_interval_is_int_typed(self) -> None:
        """--interval must parse as int — a bare string used to reach
        time.sleep() and crash."""
        from aitbc_cli.commands.analytics import monitor

        param = next(p for p in monitor.params if p.name == "interval")
        assert param.type.name == "integer"
