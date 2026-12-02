"""Pin tests for MEM-TORCH-LAZY-1 (#3818).

torch/numpy/sklearn must not enter ``sys.modules`` when the advanced_rl and
multimodal router/service modules are imported. torch costs hundreds of MiB
of native RSS and several seconds of import time; coordinator-api mounts the
routers at startup whether or not the endpoints are ever used. The repo's
established pattern (``_LazyNumpy`` in
``trading_market/dynamic_pricing_common.py``, ``ai_analytics/advanced_learning.py``,
``fhe_service.py``) defers the heavy import to first real use.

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

# Modules on the startup import path (or re-exported from package __init__
# files on that path) that must stay heavy-ML-free at import time.
_STARTUP_MODULES = [
    "coordinator_api.contexts.advanced_rl",
    "coordinator_api.contexts.advanced_rl.services",
    "coordinator_api.contexts.advanced_rl.services.advanced_rl",
    "coordinator_api.contexts.advanced_rl.services.advanced_rl.engine",
    "coordinator_api.contexts.advanced_rl.services.advanced_rl.market_optimizer",
    "coordinator_api.contexts.advanced_rl.services.advanced_rl.agents",
    "coordinator_api.contexts.multimodal",
    "coordinator_api.contexts.multimodal.services.multi_modal_fusion",
    "coordinator_api.contexts.multimodal.services.multi_modal_fusion.fusion_engine",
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


@pytest.mark.unit
def test_package_reexports_still_resolve() -> None:
    """PEP 562 lazy re-exports must not break ``from x import Y`` (#3818).

    Attribute access on the package is the lazy boundary: it must resolve to
    the real classes. In a torchless environment the underlying leaf import
    raises ImportError — which is exactly the pre-existing behavior for these
    torch-bound modules — so the check runs attribute resolution in a
    subprocess and accepts either a resolved class or an ImportError for the
    torchless leaf, but never an AttributeError from the package itself.
    """
    code = (
        "import json\n"
        "results = {}\n"
        "for pkg, names in {\n"
        "    'coordinator_api.contexts.advanced_rl.services.advanced_rl': [\n"
        "        'AdvancedReinforcementLearningEngine', 'MarketStrategyOptimizer',\n"
        "        'PPOAgent', 'SACAgent', 'RainbowDQNAgent'],\n"
        "    'coordinator_api.contexts.advanced_rl.services.advanced_rl.agents': [\n"
        "        'PPOAgent', 'SACAgent', 'RainbowDQNAgent'],\n"
        "    'coordinator_api.contexts.multimodal.services.multi_modal_fusion': [\n"
        "        'MultiModalFusionEngine', 'CrossModalAttention', 'MultiModalTransformer',\n"
        "        'AdaptiveModalityWeighting'],\n"
        "}.items():\n"
        "    import importlib\n"
        "    mod = importlib.import_module(pkg)\n"
        "    for name in names:\n"
        "        try:\n"
        "            getattr(mod, name)\n"
        "            results[f'{pkg}.{name}'] = 'ok'\n"
        "        except ImportError:\n"
        "            results[f'{pkg}.{name}'] = 'import-error'\n"
        "        except AttributeError as exc:\n"
        "            results[f'{pkg}.{name}'] = f'attribute-error: {exc}'\n"
        "        # torchless leaf modules (agents, neural modules) may raise\n"
        "        # ModuleNotFoundError — that is an ImportError subclass.\n"
        "print(json.dumps(results))\n"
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
    assert result.returncode == 0, f"re-export probe failed:\n{result.stdout}\n{result.stderr}"
    import json

    payload = None
    for line in reversed(result.stdout.splitlines()):
        if line.strip().startswith("{"):
            payload = json.loads(line.strip())
            break
    assert payload is not None, f"no JSON payload:\n{result.stdout}\n{result.stderr}"
    attribute_errors = {k: v for k, v in payload.items() if v.startswith("attribute-error")}
    assert attribute_errors == {}, f"lazy package __getattr__ failed to resolve re-exports: {attribute_errors}"
