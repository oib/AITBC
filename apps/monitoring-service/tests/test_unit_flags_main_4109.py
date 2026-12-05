"""#4109: coverage for the surfaces the monitoring audit sweep found
untested — the shipped unit's flags and the ``__main__`` block.

Route/status/aggregation coverage landed with the sweep fixes
(test_dashboard_errors_4107, test_dashboard_status_4100,
test_metrics_psutil_4103, test_unit_env_files_4106); this file pins the
remaining gaps: the unit's restart/hardening flags and ExecStart flags,
the ``__main__`` loopback default, and a live ``/dashboard/summary``
route smoke.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import monitoring_service.main as mon  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

APP_DIR = Path(__file__).resolve().parents[1]
UNIT = APP_DIR / "aitbc-monitoring.service"
MAIN_PY = APP_DIR / "src" / "monitoring_service" / "main.py"

client = TestClient(mon.app)


def _unit_directives() -> dict[str, str]:
    directives = {}
    for line in UNIT.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "[")) and "=" in line:
            key, _, value = line.partition("=")
            directives[key] = value
    return directives


def test_unit_service_flags():
    d = _unit_directives()
    assert d["Type"] == "simple"
    assert d["User"] == "aitbc"
    assert d["Restart"] == "on-failure"
    assert d["RestartSec"] == "10"


def test_unit_execstart_flags_match_running_service():
    exec_start = _unit_directives()["ExecStart"]
    # The deleted wrapper diverged here (info + access-log); pin the
    # flags the live unit actually runs with.
    assert "--log-level critical" in exec_start
    assert "--no-access-log" in exec_start
    assert "--host 127.0.0.1" in exec_start


def test_unit_hardening_flags():
    d = _unit_directives()
    for flag in ("NoNewPrivileges", "ProtectSystem", "PrivateTmp", "ProtectHome", "LockPersonality"):
        assert flag in d, flag
    assert d["ProtectSystem"] == "strict"


def test_main_block_bind_host_defaults_loopback():
    source = MAIN_PY.read_text()
    assert 'os.getenv("BIND_HOST", "127.0.0.1")' in source
    assert "0.0.0.0" not in source.split('if __name__ == "__main__":')[1]


def test_dashboard_summary_route_shape():
    resp = client.get("/dashboard/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["services"]) == set(mon.SERVICES)
    for service_id, row in body["services"].items():
        assert row["name"]
        assert row["port"] == mon.SERVICES[service_id]["port"]
        assert row["status"] in {"healthy", "degraded", "unhealthy", "absent", "unknown"}
        assert row["last_check"]
