"""#3304 pins: the dead, broken aitbc-wallet-wrapper.py stays deleted.

The wrapper's PYTHONPATH was an unsubstituted REPO_DIR placeholder with a
wrong wallet/src path, it defaulted to a 0.0.0.0 bind with access logging
on, and nothing referenced it — the unit runs `python -m wallet_app.main`.
"""

from __future__ import annotations

from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]


def test_wrapper_file_absent() -> None:
    assert not (APP_DIR / "aitbc-wallet-wrapper.py").exists()


def test_unit_runs_module_entrypoint_not_wrapper() -> None:
    unit = (APP_DIR / "aitbc-wallet.service").read_text()
    assert "wallet_app.main" in unit
    assert "wrapper" not in unit
