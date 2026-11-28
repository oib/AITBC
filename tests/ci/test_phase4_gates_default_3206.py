"""#3206 AUDIT-SCR-PHASE4-GATES-DEFAULT-FILE-PATH-STALE-1.

``check_phase4_gates.py`` defaulted to ``docs/releases/v0.11/...`` — a path
that moved under ``docs/releases/2026/versions/v0.11/`` — so running the
gate with no arguments failed on a missing file. Pin the default to a
path that exists.
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_phase4_gates.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_phase4_gates", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_gate_file_exists():
    mod = _load()
    assert mod.DEFAULT_GATE_FILE.is_file(), f"default gate file missing: {mod.DEFAULT_GATE_FILE}"


def test_default_gate_file_is_under_versioned_releases():
    mod = _load()
    rel = mod.DEFAULT_GATE_FILE.relative_to(REPO_ROOT)
    assert rel.parts[:3] == ("docs", "releases", "2026"), f"unexpected location: {rel}"
