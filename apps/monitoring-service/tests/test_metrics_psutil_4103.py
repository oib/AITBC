"""#4103: /dashboard/metrics must degrade to the handler's error payload
when psutil is unavailable, and collect real metrics when it is.

``_collect_system_metrics`` imports psutil lazily; ``ImportError`` was not
in ``_OPS_ERRORS`` so a missing module escaped as a bare HTTP 500. The
app pyproject now declares psutil (matching the root pin) and ImportError
degrades like every other ops failure.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import monitoring_service.main as mon  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(mon.app)


def test_metrics_missing_psutil_returns_error_payload(monkeypatch):
    # sys.modules[name] = None makes ``import psutil`` raise ImportError.
    monkeypatch.setitem(sys.modules, "psutil", None)
    resp = client.get("/dashboard/metrics")
    assert "error" in resp.json()


def test_metrics_collects_with_psutil():
    resp = client.get("/dashboard/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert "cpu_percent" in body["system"]
    assert "memory_percent" in body["system"]
