"""#3238 pins: exchange config/docs drift — env name, host default, env
example target, stale comments, and the history contract."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_EXCHANGE = _REPO_ROOT / "apps" / "exchange"


def _src(rel: str) -> str:
    return (_EXCHANGE / rel).read_text()


def test_rpc_env_reads_fleet_name_with_specific_override():
    """base.py must honour BLOCKCHAIN_RPC_URL (the name the unit and every
    other service set) — the old code read only BLOCKCHAIN_RPC_BASE_URL, so
    a fleet RPC override never reached the exchange."""
    src = _src("simple_exchange/handlers/base.py")
    assert 'os.getenv("BLOCKCHAIN_RPC_BASE_URL")' in src
    assert 'os.getenv("BLOCKCHAIN_RPC_URL")' in src
    # specific override wins over the fleet name
    assert src.index('os.getenv("BLOCKCHAIN_RPC_BASE_URL")') < src.index('os.getenv("BLOCKCHAIN_RPC_URL")')


def _rpc_base_url(env: dict[str, str]) -> str:
    """Import base.py in a subprocess so RPC_BASE_URL binds against `env`."""
    code = "import apps.exchange.simple_exchange.handlers.base as b;print(b.RPC_BASE_URL)"
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("BLOCKCHAIN_RPC")}
    run_env.update(env)
    # Append, don't replace: harnesses that carry deps via PYTHONPATH (no
    # installed venv behind sys.executable) lose them if the subprocess
    # env drops the inherited value (#3808).
    run_env["PYTHONPATH"] = os.pathsep.join(p for p in (str(_REPO_ROOT), os.environ.get("PYTHONPATH", "")) if p)
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_rpc_env_fleet_name_is_effective():
    assert _rpc_base_url({"BLOCKCHAIN_RPC_URL": "http://10.0.0.9:9999"}) == "http://10.0.0.9:9999"


def test_rpc_env_specific_name_wins():
    assert (
        _rpc_base_url({"BLOCKCHAIN_RPC_URL": "http://fleet:8202", "BLOCKCHAIN_RPC_BASE_URL": "http://specific:8203"})
        == "http://specific:8203"
    )


def test_rpc_env_default_unchanged():
    assert _rpc_base_url({}) == "http://localhost:8202"


def test_server_host_default_is_loopback():
    src = _src("simple_exchange/server.py")
    assert 'default="127.0.0.1"' in src
    assert "0.0.0.0" not in src


def test_env_example_targets_service_env_not_shared_blockchain_env():
    example = _src("simple_exchange/.env.example")
    assert "copy to /etc/aitbc/aitbc-exchange.env" in example
    assert "copy to /etc/aitbc/blockchain.env" not in example


def test_no_stale_0_0_0_0_bind_comment():
    src = _src("simple_exchange/handlers/exchange_nodes.py")
    assert "binds 0.0.0.0" not in src


def test_internal_settlement_flag_off_is_503_not_404():
    """The settlement endpoint answers 503 flag-off (retryable) — comments
    must not keep describing the old 404."""
    settlement = _src("simple_exchange/handlers/exchange_settlement.py")
    assert '"exchange settlement disabled"}, status=503' in settlement
    init = _src("simple_exchange/handlers/__init__.py")
    # the internal-settlement dispatch comment must not claim 404
    block = init.split('path == "/api/internal/exchange-settlement"')[1].split("elif")[0]
    assert "404" not in block


def test_docs_have_no_readyz_or_zero_host_default():
    doc = (_REPO_ROOT / "docs" / "apps" / "exchange" / "exchange.md").read_text()
    assert "/readyz" not in doc
    assert "default `0.0.0.0`" not in doc
    readme = (_EXCHANGE / "README.md").read_text()
    assert "stdlib HTTP server" not in readme
    assert "FastAPI" in readme
