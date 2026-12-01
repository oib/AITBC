"""#3753 AUDIT-AI-CALLERS-EXPECT-DIFFERENT-APPS-1 — the :8005 contract.

Three callers used to expect three different apps on port 8005: the
coordinator ``/v1/multi-modal-rl`` proxy called ``/jobs*`` + ``/health``
(only the examples job service serves those, and it 401s bearer-less
calls), the portfolio aggregator called ``/api/ai/trade`` (only the
``src/`` stub served it), and monitoring probed ``/health`` (the stub
served ``/api/health``).

The examples ``aitbc_ai`` job service is the engine: ``aitbc-ai.service``
now runs it on :8005, the proxy sends ``Authorization: Bearer
$AI_ENGINE_API_KEY`` (a proxy key that may assert the end-user
client_id), monitoring's ``/health`` already matches, and the retired
``src/ai_service`` stub plus the portfolio ``/api/ai/trade`` path are
gone. These pins keep every caller matched to that one app.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi import HTTPException

_REPO = Path(__file__).resolve().parents[3]
_AI_ENGINE = _REPO / "apps" / "ai-engine"

_DB_DIR = Path(tempfile.mkdtemp(prefix="aitbc_ai_contract_"))
os.environ.setdefault("AI_SERVICE_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_DIR / 'ai_contract.db'}")
# Same credential map the sibling examples suites pin — aitbc_ai.main is
# imported once per pytest process, so the first importer fixes the
# module-level key tables for everyone.
os.environ["AITBC_AI_CLIENT_KEYS"] = "test-key-a:tenant-a,test-key-b:tenant-b"
os.environ.setdefault("AITBC_AI_EXECUTE_JOBS", "false")
sys.path.insert(0, str(_AI_ENGINE / "examples" / "src"))

import aitbc_ai.main as aim  # noqa: E402
from aitbc_ai.main import app  # noqa: E402

# Every (path, method) the three callers use, per the audit evidence.
_CALLER_ROUTES = {
    ("/jobs", "POST"),  # multi-modal-rl submit_job
    ("/jobs", "GET"),  # multi-modal-rl list_jobs
    ("/jobs/{job_id}", "GET"),  # multi-modal-rl get_job
    ("/jobs/{job_id}/result", "GET"),  # multi-modal-rl get_job_result
    ("/jobs/{job_id}/cancel", "POST"),  # multi-modal-rl cancel_job
    ("/health", "GET"),  # multi-modal-rl health + monitoring-service probe
}


def _app_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        for method in methods:
            if method in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
                routes.add((route.path, method))
    return routes


def test_engine_serves_every_caller_path() -> None:
    """The app on :8005 must answer every route the callers use."""
    served = _app_routes()
    missing = _CALLER_ROUTES - served
    assert not missing, f"engine on :8005 does not serve caller routes: {sorted(missing)}"


def test_unit_runs_the_job_service_on_8005() -> None:
    """aitbc-ai.service must exec the aitbc_ai app on :8005 — not the
    retired src stub, not the examples __main__ default."""
    unit = (_AI_ENGINE / "aitbc-ai.service").read_text()
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    assert "aitbc_ai.main:app" in exec_start
    assert "--port 8005" in exec_start
    assert "src.ai_service" not in exec_start


def test_retired_src_app_is_gone() -> None:
    """src/ai_service.py served /api/ai/trade for the portfolio path —
    with that caller removed the app must not linger as a second engine."""
    assert not (_AI_ENGINE / "src" / "ai_service.py").exists()


def test_proxy_sends_engine_bearer() -> None:
    """The multi-modal-rl proxy must authenticate to the engine."""
    src = (_REPO / "apps/coordinator-api/src/coordinator_api/contexts/multimodal/routers/multi_modal_rl.py").read_text()
    assert "ai_engine_api_key" in src
    assert "Authorization" in src and "Bearer" in src


def test_portfolio_ai_trade_path_removed() -> None:
    """The portfolio aggregator must not call the retired stub's route."""
    src = (
        _REPO / "apps/coordinator-api/src/coordinator_api/contexts/portfolio/services/portfolio_aggregation_service.py"
    ).read_text()
    assert "/api/ai/trade" not in src
    assert "_get_ai_trade_signals" not in src


def test_monitoring_probes_the_engine_health_path() -> None:
    """monitoring's 'ai' entry targets :8005 and the engine serves /health."""
    src = (_REPO / "apps/monitoring-service/src/monitoring_service/main.py").read_text()
    assert "http://localhost:8005" in src
    assert ("/health", "GET") in _app_routes()


class _Credentials:
    def __init__(self, token: str) -> None:
        self.credentials = token


def _resolve(client_id: str, token: str | None, *, proxy_keys: set[str], client_keys: dict[str, str]) -> str:
    """Run get_client_id with patched key tables; returns tenant or raises."""
    old_proxy, old_clients, old_auth = aim._PROXY_KEYS, aim._CLIENT_KEYS, aim.REQUIRE_AUTH
    aim._PROXY_KEYS = frozenset(proxy_keys)
    aim._CLIENT_KEYS = dict(client_keys)
    aim.REQUIRE_AUTH = True
    try:
        creds = _Credentials(token) if token is not None else None
        return asyncio.run(aim.get_client_id(creds, client_id=client_id))  # type: ignore[arg-type]
    finally:
        aim._PROXY_KEYS, aim._CLIENT_KEYS, aim.REQUIRE_AUTH = old_proxy, old_clients, old_auth


def test_proxy_key_asserts_end_user_tenant() -> None:
    """A proxy key may name the tenant — that is how the coordinator
    preserves per-user isolation through one service credential."""
    tenant = _resolve("user-42", "proxy-secret", proxy_keys={"proxy-secret"}, client_keys={"k": "tenant-a"})
    assert tenant == "user-42"


def test_client_key_still_pins_its_tenant() -> None:
    """Direct keys keep the #1478 invariant: caller-supplied client_id is
    ignored, the key's mapped tenant wins."""
    tenant = _resolve("attacker-9", "k", proxy_keys={"proxy-secret"}, client_keys={"k": "tenant-a"})
    assert tenant == "tenant-a"


def test_proxy_key_rejects_malformed_client_id() -> None:
    with pytest.raises(HTTPException) as ei:
        _resolve("bad id;drop", "proxy-secret", proxy_keys={"proxy-secret"}, client_keys={})
    assert ei.value.status_code == 400


def test_unknown_credential_is_403() -> None:
    with pytest.raises(HTTPException) as ei:
        _resolve("user-1", "wrong", proxy_keys={"proxy-secret"}, client_keys={"k": "tenant-a"})
    assert ei.value.status_code == 403
