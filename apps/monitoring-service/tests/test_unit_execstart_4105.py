"""#4105/#1482: the dashboard is unauthenticated — the shipped unit must
bind loopback. The old pin read the dead ``aitbc-monitoring-wrapper.py``;
the wrapper is deleted, so this reads the unit's own ``ExecStart``.
"""

from __future__ import annotations

from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "aitbc-monitoring.service"


def _exec_start() -> str:
    for line in UNIT.read_text().splitlines():
        if line.startswith("ExecStart="):
            return line
    raise AssertionError("no ExecStart in unit")


def test_execstart_binds_loopback():
    exec_start = _exec_start()
    assert "--host 127.0.0.1" in exec_start
    assert "0.0.0.0" not in exec_start


def test_execstart_serves_the_dashboard_port():
    assert "--port 8002" in _exec_start()
