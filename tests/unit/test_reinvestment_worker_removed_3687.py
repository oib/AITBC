"""#3687 pins: the unwired ReinvestmentWorker skeleton stays deleted.

``miner_app.worker.ReinvestmentWorker`` was never wired into production —
the CLI uses only ``ReinvestmentEngine`` — and if wired it would have
published the STAKE *action count* (always 1) as GPU capacity and let one
over-budget batch kill ``run()``. The module is removed; these pins keep
it from silently returning.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_WORKER_MODULE = REPO_ROOT / "apps" / "miner" / "src" / "miner_app" / "worker.py"

# Symbols that only existed to serve the skeleton.
_DEAD_SYMBOLS = ("ReinvestmentWorker", "_publish_capacity_for_agent", "build_worker")


def test_worker_module_is_deleted() -> None:
    assert not _WORKER_MODULE.exists(), "miner_app/worker.py skeleton returned"


def test_no_live_code_references_the_skeleton() -> None:
    offenders = []
    for path in (
        list((REPO_ROOT / "apps").rglob("*.py"))
        + list((REPO_ROOT / "cli").rglob("*.py"))
        + list((REPO_ROOT / "packages").rglob("*.py"))
    ):
        text = path.read_text(errors="replace")
        if "miner_app.worker" in text or "miner_app import worker" in text:
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"live code imports the deleted worker module: {offenders}"


def test_dead_symbols_absent_from_miner_app() -> None:
    pkg = REPO_ROOT / "apps" / "miner" / "src" / "miner_app"
    offenders = []
    for path in pkg.rglob("*.py"):
        text = path.read_text(errors="replace")
        for sym in _DEAD_SYMBOLS:
            if sym in text:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{sym}")
    assert not offenders, f"skeleton symbols still present: {offenders}"
