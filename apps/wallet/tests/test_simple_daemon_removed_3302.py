"""#3302 pins: the dead, unauthenticated simple_daemon.py stays deleted.

The file was an unreferenced runnable __main__ that returned a constant
fake signature, acknowledged unlock without a password, could write
plaintext private keys under the default umask, and bound 0.0.0.0:8003.
Nothing imports it; the unit runs `python -m wallet_app.main`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]


def test_simple_daemon_file_absent() -> None:
    assert not (APP_DIR / "simple_daemon.py").exists()


def test_simple_daemon_not_importable() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import simple_daemon"],
        cwd=APP_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0


def test_unit_runs_module_entrypoint_not_simple_daemon() -> None:
    unit = (APP_DIR / "aitbc-wallet.service").read_text()
    assert "wallet_app.main" in unit
    assert "simple_daemon" not in unit
