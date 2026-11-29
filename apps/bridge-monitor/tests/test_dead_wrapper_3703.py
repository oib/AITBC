"""#3703: dead wrapper removed; README/admin docs match reality.

``aitbc-bridge-monitor-wrapper.py`` was dead — the unit runs
``python -m bridge_monitor.main`` and nothing else referenced the
wrapper. The README status table claimed ``PENDING``/``PROCESSING`` meant
"awaiting confirmation depth" (PENDING is the transient insert state;
PROCESSING is never written), and the abandon description omitted the
#1721 nonce-slot proof.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
APP = REPO_ROOT / "apps/bridge-monitor"
UNIT = APP / "aitbc-bridge-monitor.service"
README = APP / "README.md"
ADMIN = APP / "src/bridge_monitor/admin.py"
FEATURES_DOC = REPO_ROOT / "docs/features/bridge-monitoring.md"


def test_wrapper_file_is_gone() -> None:
    assert not (APP / "aitbc-bridge-monitor-wrapper.py").exists()


def test_unit_runs_module_entrypoint_not_wrapper() -> None:
    exec_start = [line for line in UNIT.read_text().splitlines() if line.startswith("ExecStart=")]
    assert exec_start == ["ExecStart=/opt/aitbc/venv/bin/python -m bridge_monitor.main"]


def test_features_doc_drops_wrapper_line() -> None:
    assert "aitbc-bridge-monitor-wrapper" not in FEATURES_DOC.read_text()


def test_readme_status_table_is_accurate() -> None:
    text = README.read_text()
    # the stale combined row must not come back
    assert "awaiting confirmation depth" not in text
    assert "| `PROCESSING` | reserved" in text
    assert "never written" in text


def test_abandon_text_names_the_nonce_slot_proof() -> None:
    for path in (README, ADMIN):
        assert "nonce-slot" in path.read_text() or "nonce slot" in path.read_text()
