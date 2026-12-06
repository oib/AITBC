"""#4344: ``SLAMonitor.violations`` must stay bounded.

Before the fix the per-SLA violation list was append-only: every violating
sample was kept for the process lifetime, so a long-lived coordinator
accumulated thousands of entries (the audit counted 5,760 for four days of
one violation a minute) and ``get_sla_compliance``'s ``recent_violations``
scan grew with it.

Pins:
- Entries older than the reporting horizon — the SLA window floored at
  the 24h ``recent_violations`` lookback — are evicted on record.
- Entries beyond ``max_sla_violations`` are evicted oldest-first.
- A window larger than 24h keeps violations inside that window.
- ``get_sla_compliance`` still reports live numbers after trimming.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_app.monitoring.alerting import SLAMonitor

_BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _monitor(window: timedelta = timedelta(hours=1)) -> SLAMonitor:
    mon = SLAMonitor()
    mon.add_sla_rule("sla-1", "test sla", target=1.0, window=window, metric="m")
    return mon


class TestViolationTimeHorizon:
    def test_violation_older_than_report_window_evicted(self):
        mon = _monitor(window=timedelta(hours=1))
        mon.record_metric("sla-1", 5.0, timestamp=_BASE)
        assert len(mon.violations["sla-1"]) == 1
        # 25h later the first entry is past the 24h reporting horizon.
        mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(hours=25))
        assert len(mon.violations["sla-1"]) == 1
        assert mon.violations["sla-1"][0]["timestamp"] == _BASE + timedelta(hours=25)

    def test_window_larger_than_24h_keeps_older_violations(self):
        mon = _monitor(window=timedelta(hours=48))
        mon.record_metric("sla-1", 5.0, timestamp=_BASE)
        # 30h old: inside the 48h window even though past the 24h floor.
        mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(hours=30))
        assert len(mon.violations["sla-1"]) == 2

    def test_entry_past_window_and_floor_both_evicted(self):
        mon = _monitor(window=timedelta(hours=1))
        mon.record_metric("sla-1", 5.0, timestamp=_BASE)
        mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(hours=25, minutes=1))
        mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(hours=26))
        # v0 aged out on the second record; v1 (+25h1m) is still inside the
        # 24h horizon relative to the third record (+26h) and survives.
        assert [v["timestamp"] for v in mon.violations["sla-1"]] == [
            _BASE + timedelta(hours=25, minutes=1),
            _BASE + timedelta(hours=26),
        ]


class TestViolationCountCap:
    def test_oldest_evicted_beyond_max(self):
        mon = _monitor()
        mon.max_sla_violations = 3
        for i in range(6):
            mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(minutes=i))
        kept = mon.violations["sla-1"]
        assert len(kept) == 3
        # Newest three survive, oldest three evicted.
        assert [v["timestamp"] for v in kept] == [_BASE + timedelta(minutes=i) for i in (3, 4, 5)]

    def test_non_violating_samples_do_not_trim(self):
        mon = _monitor()
        mon.max_sla_violations = 2
        mon.record_metric("sla-1", 5.0, timestamp=_BASE)
        mon.record_metric("sla-1", 0.5, timestamp=_BASE + timedelta(minutes=1))
        # A compliant sample must not evict retained violations.
        assert len(mon.violations["sla-1"]) == 1

    def test_compliance_still_reports_after_trim(self):
        mon = _monitor()
        mon.max_sla_violations = 2
        for i in range(5):
            mon.record_metric("sla-1", 5.0, timestamp=_BASE + timedelta(minutes=i))
        status = mon.get_sla_compliance("sla-1")
        assert status["violations_count"] == 5
        assert status["compliance_percentage"] == 0.0
