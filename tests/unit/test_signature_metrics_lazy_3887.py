"""MEM-PROM-CLIENT-EAGER-1 (#3887): ``signature_metrics`` must not load prometheus eagerly.

``aitbc.crypto.consensus_signing`` imports ``signature_metrics`` at module
scope, so the module-level ``Counter(...)`` constructors made every
``import aitbc.crypto`` pull ``prometheus_client`` — wallet ops, CLI, and any
signing-only path paid for the metrics stack even when no ``/metrics`` endpoint
is mounted. The counters are now built on first recorded verification (and the
``SIGNATURE_VERIFICATIONS``/``SIGNATURE_VERIFICATION_FAILURES`` names resolve
through PEP 562 ``__getattr__``).

Pins run in fresh subprocesses (the package may already be resident in the
pytest process). Note: ``import aitbc`` itself still pulls ``prometheus_client``
via ``aitbc.middleware`` until #3883 (MEM-SHARED-LAZY-INIT-1) lands — that is a
separate row. These pins cover the crypto-side contribution: the
``signature_metrics`` module executes prometheus-free standalone, and importing
it through the package never builds the counters.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
METRICS_FILE = REPO_ROOT / "aitbc" / "crypto" / "signature_metrics.py"

# Imports through the package __init__ chain: ``prometheus_client`` may already
# be resident via ``aitbc.middleware`` (#3883, separate row), so the assertion
# is that signature_metrics itself stays counter-free.
PACKAGE_IMPORTS = [
    "import aitbc.crypto",
    "import aitbc.crypto.consensus_signing",
    "import aitbc.crypto.signature_metrics",
    "from aitbc.crypto import sign_consensus_message, verify_consensus_message",
    "from aitbc.crypto.signature_metrics import record_attempt, record_failure, MISMATCH",
]


def _run(code: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=120,
    )


_COUNTERS_UNBUILT = (
    "import aitbc.crypto.signature_metrics as _sm\nassert _sm._COUNTERS is None, 'counters built at import time'\n"
)


@pytest.mark.parametrize("stmt", PACKAGE_IMPORTS)
def test_signature_metrics_stays_counter_free(stmt: str) -> None:
    """Package-level crypto imports must not build the prometheus counters."""
    code = "import sys\n" + stmt + "\n" + _COUNTERS_UNBUILT
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_module_executes_prometheus_free_standalone() -> None:
    """The module file itself must import without touching prometheus_client."""
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('sm_standalone', {str(METRICS_FILE)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "loaded = sorted(m for m in sys.modules if m == 'prometheus_client' "
        "or m.startswith('prometheus_client.'))\n"
        "assert not loaded, f'prometheus_client imported at module scope: {loaded}'\n"
        "assert mod._COUNTERS is None\n"
        "assert mod.MISMATCH == 'mismatch' and mod.UNPARSEABLE == 'unparseable'\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_missing_attribute_does_not_build_counters() -> None:
    """A typo'd attribute must raise AttributeError without loading metrics."""
    code = (
        "import aitbc.crypto.signature_metrics as sm\n"
        "try:\n"
        "    sm.does_not_exist\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('expected AttributeError')\n"
        "assert sm._COUNTERS is None\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_first_record_loads_prometheus_and_counts() -> None:
    """Recording a verification builds the counters and increments them."""
    code = (
        "import sys\n"
        "from aitbc.crypto.signature_metrics import record_attempt, record_failure, UNPARSEABLE\n"
        "import aitbc.crypto.signature_metrics as sm\n"
        "assert sm._COUNTERS is None\n"
        "record_attempt('pin-context')\n"
        "record_failure('pin-context', UNPARSEABLE)\n"
        "assert sm._COUNTERS is not None\n"
        "assert float(sm.SIGNATURE_VERIFICATIONS.labels(context='pin-context')._value.get()) >= 1.0\n"
        "assert float(\n"
        "    sm.SIGNATURE_VERIFICATION_FAILURES.labels(context='pin-context', outcome=UNPARSEABLE)._value.get()\n"
        ") >= 1.0\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_counter_names_still_importable() -> None:
    """``from ... import SIGNATURE_VERIFICATIONS`` keeps working (PEP 562)."""
    code = (
        "from aitbc.crypto.signature_metrics import (\n"
        "    SIGNATURE_VERIFICATION_FAILURES,\n"
        "    SIGNATURE_VERIFICATIONS,\n"
        ")\n"
        "assert SIGNATURE_VERIFICATIONS is not None\n"
        "assert SIGNATURE_VERIFICATION_FAILURES is not None\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr
