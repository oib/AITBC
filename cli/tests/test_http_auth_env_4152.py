"""#4152 (AUDIT-MCPS-CALL-AITBC-HTTP-AUTH-ENV-ARGUMENT-IGNORED-1):
``aitbc http call --auth miner`` sourced ``MINER_API_KEYS`` only from the
hardcoded ``/etc/aitbc/aitbc-coordinator-api.env``. ``--auth-env`` now names
the env file, matching what the MCP ``call_aitbc_http`` schema always
promised. MCP-side forwarding is pinned in
``mcp-server/tests/test_http_auth_env_4152.py``.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import http as http_module
from aitbc_cli.commands.http import call_http


class _KeyHandler(BaseHTTPRequestHandler):
    """Answers 200 only when X-API-Key matches the key in the custom env file."""

    def do_GET(self) -> None:
        if self.headers.get("X-API-Key") == "key-from-custom-env":
            body = b'{"ok": true}'
            self.send_response(200)
        else:
            body = b'{"detail": "Missing API key"}'
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def keyed_server():
    srv = HTTPServer(("127.0.0.1", 0), _KeyHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture
def env_file(tmp_path):
    p = tmp_path / "custom-miner.env"
    p.write_text("MINER_API_KEYS=key-from-custom-env,other-key\n")
    return str(p)


@pytest.fixture
def no_config_key(monkeypatch):
    monkeypatch.setattr(http_module, "get_config", lambda: SimpleNamespace(api_key=None))


@pytest.fixture
def service_base(keyed_server, monkeypatch):
    """Register the test server as a service base — --url would suppress the
    configured credential by design (#2271 anti-exfiltration)."""
    monkeypatch.setitem(http_module._SERVICE_BASES, "keyed-svc", keyed_server)
    return "keyed-svc"


def _invoke(service: str, auth_env: str):
    return CliRunner().invoke(
        call_http,
        [service, "v1/ping", "--auth", "miner", "--auth-env", auth_env],
    )


def test_auth_env_sources_named_file(service_base, env_file, no_config_key):
    """Headline: --auth miner --auth-env <file> authenticates with that file's key."""
    result = _invoke(service_base, env_file)
    assert result.exit_code == 0, result.output
    assert "ok" in result.output


def test_auth_env_missing_file_surfaces_401(service_base, no_config_key, tmp_path):
    """A nonexistent --auth-env resolves no key → the server's 401, not a crash."""
    result = _invoke(service_base, str(tmp_path / "absent.env"))
    assert result.exit_code != 0


def test_resolve_miner_api_key_custom_path(env_file):
    assert http_module._resolve_miner_api_key(env_file) == "key-from-custom-env"


def test_resolve_miner_api_key_default_path_unchanged(env_file, monkeypatch):
    """env_path=None keeps the historical coordinator env path."""
    import pathlib

    real_path = pathlib.Path
    monkeypatch.setattr(
        pathlib,
        "Path",
        lambda p=".": real_path(env_file) if "aitbc-coordinator-api.env" in str(p) else real_path(p),
    )
    assert http_module._resolve_miner_api_key() == "key-from-custom-env"


def test_auth_env_ignored_for_non_miner_kinds(tmp_path, monkeypatch):
    """--auth-env only affects miner resolution; rpc/trading keys come from config."""
    cfg = SimpleNamespace(
        api_key=None,
        blockchain_rpc_api_key="rpc-key",
        trading_api_key=None,
    )
    monkeypatch.setattr(http_module, "get_config", lambda: cfg)
    assert http_module._resolve_auth_key(None, "rpc", str(tmp_path / "x.env")) == "rpc-key"
    assert http_module._resolve_auth_key(None, "trading", str(tmp_path / "x.env")) is None
