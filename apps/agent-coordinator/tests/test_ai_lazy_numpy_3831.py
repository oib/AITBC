"""Pin test for MEM-AGENTCOORD-NUMPY-1 (#3831).

``agent_app.ai.advanced_ai`` imported numpy at module level, so the whole
``/v1/ai`` router chain — mounted unconditionally in ``agent_app.routers`` —
pulled numpy into ``sys.modules`` on every service start even though the
routes are default-disabled behind ``AGENT_AI_ROUTES_ENABLED`` (#3487).
numpy costs tens of MiB of RSS on a ~106MiB service; the fix defers it to
first real use via the repo's ``_LazyNumpy`` precedent
(``coordinator_api/.../dynamic_pricing_common.py``, #3818).

Each check runs in a fresh subprocess because the pytest process itself may
already have numpy in ``sys.modules`` via unrelated chains — the pin is about
what *importing these modules* pulls in, not about process-global state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_SRC = _REPO_ROOT / "apps" / "agent-coordinator" / "src"
_COORD_API_SRC = _REPO_ROOT / "apps" / "coordinator-api" / "src"

# Modules on the service startup import path that must stay numpy-free at
# import time. ``agent_app.routers`` is what ``main.create_app()`` mounts;
# the leaf modules pin the boundary itself.
_STARTUP_MODULES = [
    "agent_app.routers",
    "agent_app.routers.ai",
    "agent_app.routers.consensus",
    "agent_app.ai.advanced_ai",
    "agent_app.ai.realtime_learning",
    "agent_app.main",
]

_HEAVY = ("numpy", "sklearn", "torch", "pandas", "scipy")


def _imported_heavy_modules(module: str) -> list[str]:
    """Import *module* in a fresh interpreter; return heavy libs it pulled in."""
    code = (
        "import importlib, sys, json\n"
        f"importlib.import_module({module!r})\n"
        "heavy = [m for m in ('numpy', 'sklearn', 'torch', 'pandas', 'scipy') if m in sys.modules]\n"
        "print(json.dumps(heavy))\n"
    )
    env = dict(os.environ)
    # Same scratch-path env the suite's conftest installs — router imports
    # build JWT/api-key handlers that touch /var/lib/aitbc otherwise.
    scratch = tempfile.mkdtemp(prefix="test-3831-")
    env.update(
        {
            "SECRET_KEY": "test-secret-key",
            "JWT_SECRET": "test-secret-for-agent-coordinator-tests" * 2,
            "API_KEY_STORAGE_PATH": os.path.join(scratch, "api_keys.json"),
            "AGENT_DB_PATH": os.path.join(scratch, "agent.db"),
            "AITBC_DATA_DIR": scratch,
        }
    )
    pythonpath = os.pathsep.join([str(_REPO_ROOT), str(_APP_SRC), str(_COORD_API_SRC), env.get("PYTHONPATH", "")])
    env["PYTHONPATH"] = pythonpath
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, f"importing {module} failed in a fresh interpreter:\n{result.stdout}\n{result.stderr}"
    # The last stdout line is the JSON payload; earlier lines may be logging noise.
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("["):
            return list(json.loads(line))
    raise AssertionError(f"no JSON payload in subprocess output:\n{result.stdout}\n{result.stderr}")


@pytest.mark.unit
@pytest.mark.parametrize("module", _STARTUP_MODULES)
def test_import_does_not_pull_heavy_ml_libs(module: str) -> None:
    """Importing the module must not put numpy/sklearn/torch/pandas/scipy in sys.modules."""
    heavy = _imported_heavy_modules(module)
    assert heavy == [], f"importing {module} pulled heavy ML libs into sys.modules: {heavy}"


@pytest.mark.unit
def test_lazy_numpy_still_resolves_on_first_use() -> None:
    """The deferred handle must still reach real numpy when a route uses it.

    Flag-on behaviour is unchanged: the first ``np.`` attribute access inside
    ``advanced_ai`` performs the real import, so neural-network and ML-model
    endpoints work exactly as before — just not at module import time.
    """
    code = (
        "import json, sys\n"
        "from agent_app.ai.advanced_ai import ai_integration\n"
        "assert 'numpy' not in sys.modules, 'numpy must stay lazy until first use'\n"
        "result = ai_integration.create_neural_network({'input_size': 2, 'hidden_sizes': [4], 'output_size': 1})\n"
        "assert result['status'] == 'success', result\n"
        "assert 'numpy' in sys.modules, 'first np use must load real numpy'\n"
        "import numpy\n"
        "assert ai_integration.neural_networks[result['network_id']].weights[0].shape == (2, 4)\n"
        "print(json.dumps({'ok': True}))\n"
    )
    env = dict(os.environ)
    scratch = tempfile.mkdtemp(prefix="test-3831-")
    env.update(
        {
            "SECRET_KEY": "test-secret-key",
            "JWT_SECRET": "test-secret-for-agent-coordinator-tests" * 2,
            "API_KEY_STORAGE_PATH": os.path.join(scratch, "api_keys.json"),
            "AGENT_DB_PATH": os.path.join(scratch, "agent.db"),
            "AITBC_DATA_DIR": scratch,
        }
    )
    env["PYTHONPATH"] = os.pathsep.join([str(_REPO_ROOT), str(_APP_SRC), str(_COORD_API_SRC), env.get("PYTHONPATH", "")])
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, f"lazy-numpy smoke failed:\n{result.stdout}\n{result.stderr}"
