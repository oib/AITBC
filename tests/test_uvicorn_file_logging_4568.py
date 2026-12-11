"""#4568: canonical file handlers must survive service startup.

Python 3.13's ``logging.config.dictConfig()`` closes every pre-existing
handler before applying the new config. Uvicorn runs that dictConfig by
default, so the rotating file handler installed by ``configure_logging()``
was closed before explorer emitted anything; it stayed attached in name only
until a later root record reopened it. ``log_config=None`` keeps uvicorn's
level control while leaving the canonical AITBC handler tree intact.

Hermes had a second, independent failure: its strict systemd sandbox made
``/var/log/aitbc`` read-only, so the handler could not be created even though
the root-owned ``ExecStartPre`` prepared the directory ownership.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

UVICORN_ENTRYPOINTS = (
    "apps/blockchain-explorer/main.py",
    "apps/hermes_agent/main.py",
    # #4572: the same dictConfig close applies to every service that installs
    # canonical logging before uvicorn.run — the pin list is the complete
    # production entrypoint inventory (examples and dev scripts excluded).
    # ``python -m uvicorn module:app`` units are a different shape — uvicorn
    # applies its config before importing the service module, so the canonical
    # handler does not exist yet to be closed; they need no conversion (#4573
    # analysis, adopted here).
    "apps/agent-coordinator/src/agent_app/main.py",
    "apps/api-gateway/src/api_gateway/main.py",
    "apps/ollama_gate/main.py",
    "apps/edge/src/aitbc_edge/main.py",
    "apps/trading/src/trading_service/main.py",
    "apps/ffmpeg/main.py",
    "apps/governance/src/governance_service/main.py",
    "apps/whisper/main.py",
    "apps/market/src/market_service/main.py",
    "apps/exchange/simple_exchange/server.py",
    "apps/gpu/src/gpu_service/main.py",
    "apps/memory/src/memory_app/main.py",
    "apps/monitoring-service/src/monitoring_service/main.py",
    "apps/wallet/src/wallet_app/main.py",
    "apps/blockchain-node/src/aitbc_chain/gossip/relay.py",
)

# In-process programmatic startup — uvicorn.Config() constructed after
# canonical logging is installed hits the same close (#4573 shape, adopted).
UVICORN_CONFIG_PATHS = (
    "apps/blockchain-node/src/aitbc_chain/combined_main.py",
    "apps/blockchain-node/src/aitbc_chain/sync_manager_http.py",
)


def _uvicorn_run_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    ]


def test_uvicorn_run_does_not_reconfigure_over_canonical_logging() -> None:
    for relpath in UVICORN_ENTRYPOINTS:
        calls = _uvicorn_run_calls(REPO / relpath)
        assert calls, f"{relpath} no longer calls uvicorn.run()"
        for call in calls:
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            log_config = kwargs.get("log_config")
            assert isinstance(log_config, ast.Constant) and log_config.value is None, (
                f"{relpath} must pass log_config=None; uvicorn's default dictConfig closes "
                "the configure_logging() file handler before startup"
            )


def _uvicorn_config_calls(path: Path) -> list[ast.Call]:
    calls = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        direct_import = isinstance(func, ast.Name) and func.id == "Config"
        uvicorn_attr = (
            isinstance(func, ast.Attribute)
            and func.attr == "Config"
            and isinstance(func.value, ast.Name)
            and func.value.id == "uvicorn"
        )
        if direct_import or uvicorn_attr:
            calls.append(node)
    return calls


def test_inprocess_uvicorn_config_does_not_close_canonical_logging() -> None:
    """#4573 shape adopted into #4572: in-process uvicorn.Config() construction
    is the same vulnerability as uvicorn.run — the default dictConfig closes
    the canonical handlers installed before it."""
    for relpath in UVICORN_CONFIG_PATHS:
        calls = _uvicorn_config_calls(REPO / relpath)
        assert calls, f"{relpath} no longer constructs uvicorn.Config()"
        for call in calls:
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            log_config = kwargs.get("log_config")
            assert isinstance(log_config, ast.Constant) and log_config.value is None, (
                f"{relpath} must pass log_config=None to uvicorn.Config; the default dictConfig "
                "closes the configure_logging() file handler before startup"
            )


def test_hermes_unit_can_write_service_log_tree() -> None:
    unit = (REPO / "apps/hermes_agent/aitbc-hermes-agent.service").read_text(encoding="utf-8")
    read_write_lines = [line.split("=", 1)[1].split() for line in unit.splitlines() if line.startswith("ReadWritePaths=")]
    assert read_write_lines, "hermes unit lost its ReadWritePaths sandbox hole"
    assert any("/var/log/aitbc" in paths for paths in read_write_lines), (
        "ProtectSystem=strict makes /var/log/aitbc read-only unless the unit names it in ReadWritePaths"
    )
