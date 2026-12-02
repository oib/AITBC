"""#3830: ``AlertManager.alerts`` must stay bounded.

Before the fix every alert ever triggered was kept for the process
lifetime: ``_trigger_alert`` inserted into ``self.alerts`` and nothing
ever removed entries — resolved alerts included. Flapping rules minted a
fresh dict entry each eval cycle, and ``_find_similar_active_alert``,
``get_alert_history`` and ``get_alert_stats`` all scanned the whole dict
on every pass, so every reader degraded to O(alerts-ever).

Pins:
- Terminal (resolved/suppressed) alerts are windowed to the most recent
  ``max_resolved_alerts``; the oldest-resolved are evicted first.
- ACTIVE alerts are never evicted by the bound.
- ``get_alert_history`` / ``get_alert_stats`` reflect the bounded store.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_app.monitoring.alerting import (
    Alert,
    AlertManager,
    AlertRule,
    AlertSeverity,
    AlertStatus,
)

_BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _alert(alert_id: str, status: AlertStatus, resolved_at: datetime | None = None) -> Alert:
    now = datetime.now(UTC)
    return Alert(
        alert_id=alert_id,
        name=f"alert-{alert_id}",
        description="d",
        severity=AlertSeverity.WARNING,
        status=status,
        created_at=now,
        updated_at=now,
        resolved_at=resolved_at,
    )


class TestResolvedAlertBound:
    def test_oldest_resolved_evicted_first(self):
        am = AlertManager()
        am.max_resolved_alerts = 3
        for i in range(6):
            am.alerts[f"a{i}"] = _alert(f"a{i}", AlertStatus.RESOLVED, resolved_at=_BASE + timedelta(minutes=i))
        am.alerts["live"] = _alert("live", AlertStatus.ACTIVE)

        # Any terminal transition runs the bound; resolving "live" is the
        # mutation that triggers eviction.
        result = am.resolve_alert("live")
        assert result["status"] == "success"

        assert len(am.alerts) == 3
        # "live" resolved_at=now() is newest; a0..a3 evicted, a4/a5 kept.
        assert set(am.alerts) == {"a4", "a5", "live"}

    def test_active_alerts_survive_eviction(self):
        am = AlertManager()
        am.max_resolved_alerts = 1
        for i in range(5):
            am.alerts[f"r{i}"] = _alert(f"r{i}", AlertStatus.RESOLVED, resolved_at=_BASE + timedelta(minutes=i))
        for i in range(3):
            am.alerts[f"act{i}"] = _alert(f"act{i}", AlertStatus.ACTIVE)

        am.alerts["trigger"] = _alert("trigger", AlertStatus.ACTIVE)
        am.resolve_alert("trigger")

        # max=1 keeps only the newest terminal alert ("trigger"); all
        # ACTIVE alerts survive.
        assert set(am.alerts) == {"act0", "act1", "act2", "trigger"}

    def test_history_and_stats_reflect_bounded_store(self):
        am = AlertManager()
        am.max_resolved_alerts = 2
        for i in range(4):
            am.alerts[f"h{i}"] = _alert(f"h{i}", AlertStatus.RESOLVED, resolved_at=_BASE + timedelta(minutes=i))
        am.alerts["pending"] = _alert("pending", AlertStatus.ACTIVE)
        am.resolve_alert("pending")

        history = am.get_alert_history()
        # "pending" resolved_at=now() is newer than every _BASE stamp, so
        # the two survivors are the newest resolved alert and "pending".
        assert {h["alert_id"] for h in history} == {"h3", "pending"}

        stats = am.get_alert_stats()
        assert stats["total_alerts"] == 2
        assert stats["active_alerts"] == 0

    def test_flapping_rule_does_not_grow_store(self):
        """Simulate resolve->retrigger cycles: store stays at the bound."""
        am = AlertManager()
        am.max_resolved_alerts = 5
        am.add_rule(
            AlertRule(
                rule_id="flap",
                name="Flap",
                description="d",
                severity=AlertSeverity.WARNING,
                condition="cpu_usage > threshold",
                threshold=1.0,
                duration=timedelta(0),
                notification_channels=[],
            )
        )
        for _ in range(50):
            am.evaluate_rules({"cpu_usage_percent": 99.0})
            active = am.get_active_alerts()
            for a in active:
                am.resolve_alert(a["alert_id"])
        assert len(am.alerts) <= am.max_resolved_alerts
