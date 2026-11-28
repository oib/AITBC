"""Pins for #3284 — trading exchange create-payment deposit-address gate.

The #2709 contract (501 while no deposit address is configured) landed only
in the coordinator-api copy; the trading copy kept answering 200 with
``payment_address`` = zero address and a pending row. The trading copy now
reads ``exchange_deposit_address`` from Settings and refuses the same way.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "apps" / "trading" / "src"))

_ZERO = "0x" + "0" * 40
_CONFIGURED = "0x" + "11" * 20


def _settings(**env: str):
    from trading_service.config import Settings

    for key in ("TRADING_EXCHANGE_DEPOSIT_ADDRESS",):
        os.environ.pop(key, None)
    os.environ.update(env)
    try:
        return Settings()
    finally:
        for key in env:
            os.environ.pop(key, None)


def test_default_config_is_unset() -> None:
    s = _settings()
    assert s.exchange_deposit_address == ""


def test_env_override_binds() -> None:
    s = _settings(TRADING_EXCHANGE_DEPOSIT_ADDRESS=_CONFIGURED)
    assert s.exchange_deposit_address == _CONFIGURED


def test_deposit_address_helper_rejects_unset_blank_and_zero() -> None:
    from trading_service.config import settings
    from trading_service.routers import exchange_compat

    original = settings.exchange_deposit_address
    try:
        for bad in ("", "   ", _ZERO, _ZERO.upper(), None):
            settings.exchange_deposit_address = bad  # type: ignore[assignment]
            assert exchange_compat._deposit_address() == "", bad
        settings.exchange_deposit_address = f"  {_CONFIGURED}  "
        assert exchange_compat._deposit_address() == _CONFIGURED
    finally:
        settings.exchange_deposit_address = original


def test_router_source_has_501_gate_before_row_write() -> None:
    text = (REPO / "apps/trading/src/trading_service/routers/exchange_compat.py").read_text()
    gate = text.index("status_code=501")
    write = text.index("payment_address=deposit_address")
    assert gate < write, "501 gate must precede the payment row construction"
    assert 'ETHEREUM_CONFIG["main_address"]' not in text.split("def create_exchange_payment")[1].split("@router.get")[0]


def test_payment_address_comes_from_config_not_constant() -> None:
    """create-payment must not fall back to the zero-address constant."""
    text = (REPO / "apps/trading/src/trading_service/routers/exchange_compat.py").read_text()
    body = text.split("async def create_exchange_payment")[1].split("@router.get")[0]
    assert "payment_address=deposit_address" in body
    assert 'ETHEREUM_CONFIG["main_address"]' not in body
