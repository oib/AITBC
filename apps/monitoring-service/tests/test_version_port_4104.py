"""#4104: the app version must match pyproject.toml and the ``__main__``
default port must match the unit's ``--port``.

The app reported ``1.0.0`` against ``0.1.0`` in pyproject, and
``python -m monitoring_service.main`` served on 8107 — the agent
coordinator's port — while the unit and SERVICE_PORTS.md use 8002.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import monitoring_service.main as mon  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

APP_DIR = Path(__file__).resolve().parents[1]
UNIT = APP_DIR / "aitbc-monitoring.service"
PYPROJECT = APP_DIR / "pyproject.toml"

client = TestClient(mon.app)


def test_app_version_matches_pyproject():
    declared = tomllib.loads(PYPROJECT.read_text())["tool"]["poetry"]["version"]
    assert mon.APP_VERSION == declared
    assert client.get("/").json()["version"] == declared
    assert mon.app.version == declared


def test_main_port_matches_unit_execstart():
    unit_port = re.search(r"--port\s+(\d+)", UNIT.read_text()).group(1)
    assert str(mon.DEFAULT_PORT) == unit_port
    assert mon.DEFAULT_PORT == 8002
