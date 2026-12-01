"""#3356: minimum-size sale below the refund fee + below_fee admin exit.

Two halves of the row:

- ``_validate_sell_quote_params`` now floors the minimum sell strictly
  above the escrow sweep fee (``DEFAULT_TX_FEE_AIT`` + one chain unit) —
  a sale at/below the fee could only ever park 'below_fee'.
- ``sell_admin sweep-now`` accepts 'below_fee' rows: the operator can
  spend the fee float deliberately to recover AIT the auto-refund
  refused — the row's only exit before this change.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from aitbc.utils.units import DEFAULT_TX_FEE_AIT, UNITS_PER_AIT
from wallet_app.bridge import sell_admin, sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_routes import _validate_sell_quote_params

FEE = Decimal(str(DEFAULT_TX_FEE_AIT))
UNIT = Decimal(1) / Decimal(UNITS_PER_AIT)
ETH_ADDR = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
AIT_ADDR = "0x" + "44" * 20


def _body(ait_amount: str) -> dict[str, Any]:
    return {"ait_amount": ait_amount, "eth_address": ETH_ADDR, "ait_address": AIT_ADDR}


def test_min_size_sale_at_fee_rejected() -> None:
    """0.01 AIT == the refund fee — the exact stranded case."""
    with pytest.raises(HTTPException) as exc:
        _validate_sell_quote_params(_body(str(FEE)))
    assert exc.value.status_code == 400
    assert "Minimum sell" in exc.value.detail


def test_min_size_sale_below_fee_rejected() -> None:
    with pytest.raises(HTTPException):
        _validate_sell_quote_params(_body("0.005"))


def test_sale_one_unit_above_fee_accepted() -> None:
    amount = FEE + UNIT
    ait_amount, eth, ait = _validate_sell_quote_params(_body(str(amount)))
    assert ait_amount == amount
    assert eth == ETH_ADDR
    assert ait == AIT_ADDR


def test_env_min_still_wins_when_higher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIN_AIT_WITHDRAW", "1.5")
    with pytest.raises(HTTPException):
        _validate_sell_quote_params(_body("1.0"))
    ait_amount, _, _ = _validate_sell_quote_params(_body("2.0"))
    assert ait_amount == Decimal("2.0")


def _below_fee_row() -> dict[str, Any]:
    return {
        "ait_tx_hash": "0x" + "ab" * 32,
        "status": "below_fee",
        "amount_ait": "0.01",
        "shop_ait_address": AIT_ADDR,
        "error": "deadline — lock 0.01 AIT at/below 0.01 AIT refund sweep fee; escrowed AIT left for operator review",
    }


def test_sweep_now_accepts_below_fee() -> None:
    assert "below_fee" in sell_admin._SWEEP_NOW_STATUSES
    assert "below_fee" not in sell_admin._FEE_QUEUED_STATUSES


def test_sweep_plan_below_fee_is_refund_lane() -> None:
    cfg = SimpleNamespace(treasury_address="0x" + "33" * 20)
    to_address, reason, intent_status, fee_park_status, required = sell_admin._sweep_plan(sellmon, cfg, _below_fee_row())
    assert to_address.lower() == AIT_ADDR.lower()
    assert reason == "below_fee_refund"
    assert intent_status == "refunding"
    # A short float re-parks the row back to below_fee — its only status.
    assert fee_park_status == "below_fee"
    assert required == Decimal("0.01") + FEE


def test_sweep_plan_still_routes_queued_refund() -> None:
    cfg = SimpleNamespace(treasury_address="0x" + "33" * 20)
    row = _below_fee_row() | {"status": "queued_fee_refund", "error": "stale price; escrow fee float deficit 0.02 AIT"}
    _to, reason, intent_status, fee_park_status, _req = sell_admin._sweep_plan(sellmon, cfg, row)
    assert intent_status == "refunding"
    assert fee_park_status == "queued_fee_refund"
    assert reason == "stale price"


def test_below_fee_still_terminal_for_monitor() -> None:
    """The auto-refund guard is unchanged — below_fee remains a terminal
    mark; only the admin verb can move it."""
    from wallet_app.bridge import bridge_db_sell

    assert "below_fee" not in bridge_db_sell._SELL_OPEN_STATUSES
