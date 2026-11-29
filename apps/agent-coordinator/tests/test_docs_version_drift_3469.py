"""#3469: agent-coordinator docs/version drift pins.

The June skeleton README, a hand-written prefix-less endpoint list on
``GET /``, a hard-coded ``"1.0.0"`` version against pyproject ``0.1.0``,
``black`` still targeting py39, and dead docstrings in ``monitoring.py``
(OpenAPI descriptions were empty because the strings sat *after* the auth
call). These pins die if any of that drifts back.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import APIRouter, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.main import app  # noqa: E402
from agent_app.routers import health as health_router  # noqa: E402
from agent_app.routers import monitoring as monitoring_router  # noqa: E402
from agent_app.version import service_version  # noqa: E402

APP_DIR = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    return str(tomllib.loads((APP_DIR / "pyproject.toml").read_text())["tool"]["poetry"]["version"])


def test_service_version_matches_pyproject() -> None:
    assert service_version() == _pyproject_version()


def test_app_and_settings_use_derived_version() -> None:
    from agent_app.config import settings

    assert app.version == service_version()
    assert settings.app_version == service_version()
    assert service_version() != "1.0.0" or _pyproject_version() == "1.0.0"


def test_health_payload_version_is_derived() -> None:
    payload = health_router._health_checker.get_health_dict()
    # The route overwrites result["version"] with service_version(); pin the
    # source-level wiring so a reverted literal cannot hide behind the dict.
    src = (APP_DIR / "src/agent_app/routers/health.py").read_text()
    assert 'result["version"] = service_version()' in src
    assert '"1.0.0"' not in src
    assert payload is not None


def test_root_endpoint_lists_real_mounted_paths() -> None:
    mini = FastAPI()
    mini.include_router(health_router.router)
    v1 = APIRouter()

    @v1.get("/tasks/submit")
    def _dummy() -> dict:
        return {}

    mini.include_router(v1, prefix="/v1")
    client = TestClient(mini)
    body = client.get("/").json()
    paths = body["endpoints"]
    assert "/v1/tasks/submit" in paths
    assert "/" in paths
    # Docs/schema surfaces are not advertised as API endpoints.
    assert not any(p.startswith(("/docs", "/openapi.json", "/redoc")) for p in paths)


def test_root_endpoint_on_real_app_has_no_dead_paths() -> None:
    client = TestClient(app)
    body = client.get("/").json()
    paths = set(body["endpoints"])
    # The old hand-written list advertised paths that 404.
    for dead in ("/messages/send", "/agents/register", "/tasks/submit", "/load-balancer/stats"):
        assert dead not in paths
    # Real GET surfaces are present with their true prefixes (submit is
    # POST-only, so it correctly does not appear in a GET listing).
    assert "/v1/tasks/status" in paths
    assert "/health" in paths
    assert any(p.startswith("/api/v1/agent/messages") for p in paths)
    assert body["version"] == service_version()


def test_monitoring_docstrings_reach_openapi() -> None:
    assert monitoring_router.get_prometheus_metrics.__doc__
    assert "Prometheus" in monitoring_router.get_prometheus_metrics.__doc__
    assert monitoring_router.get_metrics_summary.__doc__
    assert monitoring_router.get_health_metrics.__doc__


def test_black_targets_py313() -> None:
    data = tomllib.loads((APP_DIR / "pyproject.toml").read_text())
    assert "py313" in data["tool"]["black"]["target-version"]


def test_readme_describes_real_role() -> None:
    readme = (APP_DIR / "README.md").read_text()
    assert "Skeleton stub" not in readme
    for needle in ("escrow", "coin-request", "faucet", "load balanc", "hub"):
        assert needle.lower() in readme.lower(), needle
    # The live-fleet fact: coordinator runs on hub only.
    assert "island, hub" not in readme
