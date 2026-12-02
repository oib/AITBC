"""Pin tests for MEM-WEB3-LAZY-1 (#3849).

``web3`` must not enter ``sys.modules`` when ``coordinator_api.main`` (or the
two modules that used to import it eagerly) is imported. web3 costs
~25-35MiB RSS and several seconds of import time; coordinator-api only ever
needed ``Web3Exception`` for the ``_OPS_ERRORS`` except-tuples in
``contexts/market/routers/market_gpu.py`` and
``contexts/payments/services/payments_helpers.py`` — no web3 functionality is
called on the coordinator-api startup path. The fix resolves the exception
type lazily inside the except expression: a real ``Web3Exception`` can only
be raised by a call that already imported web3, so the cost is already paid
by the time the except clause is evaluated.

Each check runs in a fresh subprocess because the pytest process itself may
already have web3 in ``sys.modules`` via unrelated chains — the pin is about
what *importing these modules* pulls in, not about process-global state.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Modules on the coordinator-api startup import path that must stay
# web3-free at import time.
_STARTUP_MODULES = [
    "coordinator_api.main",
    "coordinator_api.contexts.market.routers.market_gpu",
    "coordinator_api.contexts.payments.services.payments_helpers",
]


def _web3_in_sys_modules(module: str) -> bool:
    """Import *module* in a fresh interpreter; report whether web3 was pulled in."""
    code = f"import importlib, sys, json\nimportlib.import_module({module!r})\nprint(json.dumps('web3' in sys.modules))\n"
    env = dict(os.environ)
    pythonpath = os.pathsep.join([str(_REPO_ROOT), str(_REPO_ROOT / "apps/coordinator-api/src"), env.get("PYTHONPATH", "")])
    env["PYTHONPATH"] = pythonpath
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert result.returncode == 0, f"importing {module} failed in a fresh interpreter:\n{result.stdout}\n{result.stderr}"
    # The last stdout line is the JSON payload; earlier lines may be logging noise.
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line in ("true", "false"):
            return line == "true"
    raise AssertionError(f"no JSON payload in subprocess output:\n{result.stdout}\n{result.stderr}")


@pytest.mark.unit
@pytest.mark.parametrize("module", _STARTUP_MODULES)
def test_import_does_not_pull_web3(module: str) -> None:
    """Importing the module must not put web3 in sys.modules."""
    assert not _web3_in_sys_modules(module), f"importing {module} pulled web3 into sys.modules"


def test_ops_error_types_still_catch_web3_exception() -> None:
    """The lazy except tuple must still include Web3Exception when web3 exists."""
    web3 = pytest.importorskip("web3")
    del web3  # only need it importable; the modules resolve it lazily
    import importlib

    for module_name in (
        "coordinator_api.contexts.market.routers.market_gpu",
        "coordinator_api.contexts.payments.services.payments_helpers",
    ):
        module = importlib.import_module(module_name)
        caught = module._ops_error_types()
        from web3.exceptions import Web3Exception

        assert Web3Exception in caught, f"{module_name}._ops_error_types() lost Web3Exception coverage"
