"""Pins for #3489 — no literal X-Api-Key injection on agent routes.

The hub vhost once overwrote the caller's ``X-Api-Key`` with one stale
literal on all six ``/agent`` and ``/api/v1/agent`` locations: shared-key
callers got 401 from outside, and refreshing the literal would have
handed the key to every anonymous caller. The repo example passes the
caller's key through (``$http_x_api_key``); hub's live config was
verified clean at pick time — what was missing is a check that keeps it
that way.

Pins cover: the deploy-check script's verdicts (literal/empty/other
variable flagged on agent_coordinator blocks; pass-through, absent
header, and sanctioned non-agent literals clean), the repo examples
staying clean, and install-nginx-node.sh invoking the check before it
touches the live site.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CHECKER = REPO_ROOT / "scripts" / "ci" / "check-nginx-agent-api-key.py"
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "setup" / "install-nginx-node.sh"
NGINX_EXAMPLE = REPO_ROOT / "examples" / "nginx" / "nginx-aitbc.conf.example"


def _check(*paths: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECKER), *paths],
        capture_output=True,
        text=True,
    )


def _write(tmp_path: Path, name: str, body: str) -> str:
    conf = tmp_path / name
    conf.write_text(body)
    return str(conf)


_AGENT_BLOCK = """\
server {
    location /agent/api/v1/ {
        proxy_pass http://agent_coordinator/api/v1/agent/;
        @HEADER@
    }
}
"""


def _agent_conf(header: str) -> str:
    return _AGENT_BLOCK.replace("@HEADER@", header)


def test_repo_examples_clean():
    res = _check()
    assert res.returncode == 0, res.stderr + res.stdout


def test_literal_on_agent_route_flagged(tmp_path):
    conf = _write(
        tmp_path,
        "bad.conf",
        _agent_conf("proxy_set_header X-Api-Key deadbeefcafe;"),
    )
    res = _check(conf)
    assert res.returncode == 1
    assert "deadbeefcafe" in res.stdout


def test_empty_strip_on_agent_route_flagged(tmp_path):
    conf = _write(
        tmp_path,
        "strip.conf",
        _agent_conf('proxy_set_header X-Api-Key "";'),
    )
    res = _check(conf)
    assert res.returncode == 1


def test_other_variable_on_agent_route_flagged(tmp_path):
    conf = _write(
        tmp_path,
        "var.conf",
        _agent_conf("proxy_set_header X-Api-Key $arg_token;"),
    )
    res = _check(conf)
    assert res.returncode == 1


def test_pass_through_clean(tmp_path):
    conf = _write(
        tmp_path,
        "ok.conf",
        _agent_conf("proxy_set_header X-Api-Key $http_x_api_key;"),
    )
    res = _check(conf)
    assert res.returncode == 0, res.stderr + res.stdout


def test_absent_header_clean(tmp_path):
    """No proxy_set_header means nginx forwards the client header — the
    desired pass-through."""
    conf = _write(tmp_path, "none.conf", _agent_conf(""))
    res = _check(conf)
    assert res.returncode == 0, res.stderr + res.stdout


def test_literal_on_non_agent_upstream_clean(tmp_path):
    """Sanctioned edge-injected keys (wallet X-API-Key, #1204) must not
    trip the agent-route check."""
    conf = _write(
        tmp_path,
        "wallet.conf",
        """\
server {
    location /api/v1/wallet/ {
        proxy_pass http://wallet_service/;
        proxy_set_header X-API-Key e1ea7e578bfa7fc5b9ad7d17335ea04c6ffced6712658f56;
    }
}
""",
    )
    res = _check(conf)
    assert res.returncode == 0, res.stderr + res.stdout


def test_backup_files_skipped(tmp_path):
    _write(
        tmp_path,
        "ok.conf",
        _agent_conf("proxy_set_header X-Api-Key $http_x_api_key;"),
    )
    _write(
        tmp_path,
        "legacy-old.conf",
        _agent_conf("proxy_set_header X-Api-Key stale;"),
    )
    res = _check(str(tmp_path))
    assert res.returncode == 0, res.stderr + res.stdout


def test_example_agent_locations_all_pass_through():
    """Every api-key header inside an agent_coordinator block in the
    shipped example is the pass-through form."""
    text = NGINX_EXAMPLE.read_text()
    assert text.count("proxy_set_header X-Api-Key $http_x_api_key;") >= 6
    import re

    for m in re.finditer(r"proxy_set_header\s+X-Api-Key\s+(\S+);", text):
        assert m.group(1) == "$http_x_api_key"


def test_install_script_runs_deploy_check():
    """install-nginx-node.sh must run the checker on the rendered config
    before moving it into sites-available."""
    src = INSTALL_SCRIPT.read_text()
    check_at = src.find("check-nginx-agent-api-key.py")
    install_at = src.find('install -m 0644 "$TMP_CONF"')
    assert check_at != -1, "deploy check not wired into install script"
    assert install_at != -1
    assert check_at < install_at, "check must run before the config goes live"
