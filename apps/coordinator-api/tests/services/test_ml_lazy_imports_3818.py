"""Pin tests for MEM-TORCH-LAZY-1 (#3818).

torch/numpy/sklearn must not enter ``sys.modules`` when the multimodal router
module (the last surviving piece of the retired advanced_rl/multimodal
service stack — the dead halves were deleted in #3845) and the routers
package are imported. torch costs hundreds of MiB of native RSS and several
seconds of import time; coordinator-api mounts the routers at startup
whether or not the endpoints are ever used. The repo's established pattern
(``_LazyNumpy`` in ``trading_market/dynamic_pricing_common.py``,
``ai_analytics/advanced_learning.py``, ``fhe_service.py``) defers the heavy
import to first real use.

Each check runs in a fresh subprocess because the pytest process itself may
already have numpy in ``sys.modules`` via unrelated chains — the pin is about
what *importing these modules* pulls in, not about process-global state.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]

# Modules on the startup import path that must stay heavy-ML-free at import
# time. The advanced_rl context and the multimodal services/domain/storage
# subtrees were unreachable dead code and were deleted in #3845; only the
# mounted multi_modal_rl proxy router remains.
_STARTUP_MODULES = [
    "coordinator_api.contexts.multimodal",
    "coordinator_api.contexts.multimodal.routers.multi_modal_rl",
    "coordinator_api.routers",
]

_HEAVY = ("torch", "numpy", "sklearn")


def _imported_heavy_modules(module: str) -> list[str]:
    """Import *module* in a fresh interpreter; return heavy libs it pulled in."""
    code = (
        "import importlib, sys, json\n"
        f"importlib.import_module({module!r})\n"
        "heavy = [m for m in ('torch', 'numpy', 'sklearn') if m in sys.modules]\n"
        "print(json.dumps(heavy))\n"
    )
    env = dict(os.environ)
    pythonpath = os.pathsep.join([str(_REPO_ROOT), str(_REPO_ROOT / "apps/coordinator-api/src"), env.get("PYTHONPATH", "")])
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
            import json

            return list(json.loads(line))
    raise AssertionError(f"no JSON payload in subprocess output:\n{result.stdout}\n{result.stderr}")


@pytest.mark.unit
@pytest.mark.parametrize("module", _STARTUP_MODULES)
def test_import_does_not_pull_heavy_ml_libs(module: str) -> None:
    """Importing the module must not put torch/numpy/sklearn in sys.modules."""
    heavy = _imported_heavy_modules(module)
    assert heavy == [], f"importing {module} pulled heavy ML libs into sys.modules: {heavy}"
