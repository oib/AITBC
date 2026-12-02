"""#3884: eth_keys/eth_utils/eth_hash stay out of the wallet import graph.

``bridge_monitor``, ``bridge_withdraw_shared`` and ``persistent_service``
used to import ``eth_keys.exceptions`` / ``eth_utils.exceptions`` at top
level purely to complete their ``_OPS_ERRORS`` except-tuples — ~6MiB of
eth stack per service process for exception types that can only be raised
by code paths that already lazy-import the eth libraries.

The types are now resolved lazily by ``_ops_error_types()`` inside the
except expression (same pattern as #3849/#3851): the call is evaluated only
when an exception propagates, and a real ``BadSignature``/``ValidationError``
can only come from a call that already paid the eth import cost.

Each check runs in a fresh subprocess because the pytest process itself may
already have the eth stack in ``sys.modules``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = Path(__file__).resolve().parents[1] / "src"

_WALLET_MODULES = [
    "wallet_app.bridge.bridge_monitor",
    "wallet_app.bridge.bridge_withdraw_shared",
    "wallet_app.keystore.persistent_service",
]


def _fresh_modules(module: str) -> dict[str, bool]:
    """Import *module* in a fresh interpreter; report eth-stack presence."""
    code = (
        "import sys, json;"
        f"import {module};"
        "print(json.dumps({"
        "'eth_keys': 'eth_keys' in sys.modules,"
        "'eth_utils': 'eth_utils' in sys.modules,"
        "'eth_hash': 'eth_hash' in sys.modules,"
        "'eth_account': 'eth_account' in sys.modules,"
        "'eth_typing': 'eth_typing' in sys.modules,"
        "}))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(_REPO_ROOT), str(_SRC), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert proc.returncode == 0, f"importing {module} failed in a fresh interpreter:\n{proc.stdout}\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON payload in subprocess output:\n{proc.stdout}\n{proc.stderr}")


def test_wallet_modules_do_not_load_eth_stack() -> None:
    for module in _WALLET_MODULES:
        mods = _fresh_modules(module)
        for heavy in ("eth_keys", "eth_utils", "eth_hash", "eth_account", "eth_typing"):
            assert mods[heavy] is False, f"{module} pulled {heavy} into sys.modules"
