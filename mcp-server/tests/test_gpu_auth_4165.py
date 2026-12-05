"""#4165 (AUDIT-MCPS-GET-GPU-INFO-SENDS-NO-GPU-API-KEY-1):

``get_gpu_info`` called ``GET /v1/gpu/{gpu_id}`` with ``auth="none"`` — the
gpu service has required ``GPU_API_KEY`` on every ``/v1/gpu/*`` route except
``/status`` since #2808, so the tool was refused on every call. The tool now
passes ``auth="gpu"`` and ``aitbc http call --auth gpu`` resolves
``config.gpu_api_key`` (pinned CLI-side in
``cli/tests/test_http_auth_gpu_4165.py``).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from unittest import mock

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

# Deterministic role map (same pattern as test_aitbc_mcp_cli_tools.py).
mcp_server._HOSTS_CONFIG = {
    "roles": {"hub": "hub", "customer": "node0", "shop": "node2"},
    "default_host": "hub",
    "ssh_user": "",
}

import aitbc_mcp_chain_tools  # noqa: E402


class TestGpuAuthForwarding:
    def _options_for(self, auth: str) -> dict:
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(mcp_server, "_run_aitbc_cli", spy):
            mcp_server._run_http("hub", "gpu", "v1/gpu/gpu-1", "GET", None, None, 30, auth, "/etc/aitbc/x.env")
        return spy.call_args.args[4]

    def test_run_http_forwards_gpu_auth(self):
        options = self._options_for("gpu")
        assert options["auth"] == "gpu"
        # --auth-env is miner-only; gpu resolves its key from CLI config.
        assert "auth-env" not in options

    def test_dry_run_command_names_gpu_auth(self):
        cmd = mcp_server._http_dry_run_command("gpu", "v1/gpu/gpu-1", "GET", None, None, "gpu")
        assert "--auth=gpu" in cmd

    def test_get_gpu_info_sends_gpu_auth(self):
        """End-to-end: the typed tool reaches ``aitbc http call`` with
        ``--auth gpu`` so the configured GPU key rides as X-API-Key."""
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(mcp_server, "_run_aitbc_cli", spy):
            aitbc_mcp_chain_tools.get_gpu_info("gpu-1", role="hub")
        options = spy.call_args.args[4]
        assert options["auth"] == "gpu"


# Services whose typed-tool routes sit behind a service API-key gate. A new
# gated service must be added here together with its ``--auth`` kind.
GATED_HTTP_SERVICES = {"gpu"}


# Positional index of ``auth`` in each wrapper signature:
#   _http_read_tool(role, host, service, path, params, timeout, auth)
#   _http_write_tool(role, host, service, path, body, dry_run, confirm, timeout, auth)
_AUTH_ARG_INDEX = {"_http_read_tool": 6, "_http_write_tool": 8}


def _call_service_auth(stmt: ast.Call, wrapper: str) -> tuple[str | None, str]:
    """(service, auth) literals from one ``_http_*_tool`` call, else (None, 'none')."""
    service = None
    auth = "none"
    for arg, param in zip(stmt.args, ("role", "host", "service", "path"), strict=False):
        if param == "service" and isinstance(arg, ast.Constant):
            service = str(arg.value)
    for kw in stmt.keywords:
        if kw.arg == "service" and isinstance(kw.value, ast.Constant):
            service = str(kw.value.value)
        if kw.arg == "auth" and isinstance(kw.value, ast.Constant):
            auth = str(kw.value.value)
    idx = _AUTH_ARG_INDEX[wrapper]
    if len(stmt.args) > idx and isinstance(stmt.args[idx], ast.Constant):
        auth = str(stmt.args[idx].value)
    return service, auth


def _http_tool_calls() -> list[tuple[str, str, str | None]]:
    """(tool, service, auth) for every literal ``_http_*_tool`` call."""
    out: list[tuple[str, str, str | None]] = []
    for path in sorted(MCP_SERVER_DIR.glob("aitbc_mcp_*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for stmt in ast.walk(node):
                wrapper = getattr(stmt.func, "id", "") if isinstance(stmt, ast.Call) else ""
                if wrapper not in _AUTH_ARG_INDEX:
                    continue
                service, auth = _call_service_auth(stmt, wrapper)
                if service:
                    out.append((node.name, service, auth))
    return out


def test_gated_service_routes_carry_an_auth_kind():
    """Every typed tool reaching a gated service must pass a non-'none'
    auth kind — pairing each gated route with its credential path."""
    failures = [
        f"{tool}: service '{service}' is gated but auth={auth!r}"
        for tool, service, auth in _http_tool_calls()
        if service in GATED_HTTP_SERVICES and auth in (None, "none")
    ]
    assert not failures, "\n".join(failures)


def test_gpu_routes_all_use_gpu_auth():
    """Narrow pin: every 'gpu' service call uses auth='gpu' specifically."""
    bad = [
        f"{tool}: {service} auth={auth!r}" for tool, service, auth in _http_tool_calls() if service == "gpu" and auth != "gpu"
    ]
    assert not bad, "\n".join(bad)
