"""#3884: exception-only heavy imports stay out of the coordinator-api graph.

``agent_identity/wallet_adapter_enhanced`` used to try-import
``eth_keys.exceptions`` at top level to complete its ``_OPS_ERRORS``
except-tuples — ~6MiB of eth stack for exception types only reachable from
code paths that already lazy-import the eth libraries. The types now
resolve lazily via ``_ops_error_types()`` inside the except expression.

``routers/__init__.py`` also eagerly imported the ``partners`` router,
which ``main.py`` deliberately never mounts — ~0.8MiB for dead weight.

Each check runs in a fresh subprocess because the pytest process itself may
already have the heavy modules in ``sys.modules``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = Path(__file__).resolve().parents[1] / "src"


def _fresh_run(code: str) -> dict:
    env = dict(os.environ)
    pythonpath = os.pathsep.join([str(_REPO_ROOT), str(_SRC), env.get("PYTHONPATH", "")])
    env["PYTHONPATH"] = pythonpath
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=240,
    )
    assert result.returncode == 0, f"fresh import failed:\n{result.stdout}\n{result.stderr}"
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON payload in subprocess output:\n{result.stdout}\n{result.stderr}")


def test_wallet_adapter_enhanced_does_not_load_eth_stack() -> None:
    mods = _fresh_run(
        "import sys, json;"
        "import coordinator_api.agent_identity.wallet_adapter_enhanced;"
        "print(json.dumps({"
        "'eth_keys': 'eth_keys' in sys.modules,"
        "'eth_utils': 'eth_utils' in sys.modules,"
        "'eth_hash': 'eth_hash' in sys.modules,"
        "'eth_account': 'eth_account' in sys.modules,"
        "}))"
    )
    for heavy in ("eth_keys", "eth_utils", "eth_hash", "eth_account"):
        assert mods[heavy] is False, f"wallet_adapter_enhanced pulled {heavy} into sys.modules"


def test_routers_package_does_not_import_unmounted_partners() -> None:
    mods = _fresh_run(
        "import sys, json;"
        "import coordinator_api.routers;"
        "print(json.dumps({"
        "'partners': any(m.startswith('coordinator_api.contexts.enterprise_integration.routers.partners') for m in sys.modules),"
        "}))"
    )
    assert mods["partners"] is False, "coordinator_api.routers pulled the unmounted partners router"


def test_partners_router_still_resolves_lazily() -> None:
    """``coordinator_api.routers.partners`` must keep working for its tests
    and external importers — it just must not load eagerly (#3884)."""
    mods = _fresh_run(
        "import sys, json;"
        "import coordinator_api.routers;"
        "router = coordinator_api.routers.partners;"
        "print(json.dumps({"
        "'resolved': router is not None,"
        "'loaded': 'coordinator_api.contexts.enterprise_integration.routers.partners' in sys.modules,"
        "}))"
    )
    assert mods["resolved"] is True
    assert mods["loaded"] is True
