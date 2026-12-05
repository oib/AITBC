"""#4169 (AUDIT-MCPS-LIQUIDITY-BUILDERS-AMOUNT-FEE-LOCK-DAYS-UNVALIDATED-1):

``build_liquidity_deposit`` / ``withdraw`` / ``claim`` took ``amount_ait``
and ``fee_ait`` as unconstrained strings: negative, zero and sub-unit values
and a ``lock_days`` past the chain's 36,500-day limit were forwarded, and a
non-numeric string died as a bare UnexpectedToolError. The tools now type
the amounts as ``Decimal`` with ``gt=0``/``ge=0``, cap ``lock_days`` at
36,500, refuse amounts that round to zero units, and return JSON errors.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

mcp_server._HOSTS_CONFIG = {
    "roles": {"hub": "hub", "customer": "node0", "shop": "node2"},
    "default_host": "hub",
    "ssh_user": "",
}

import aitbc_mcp_liquidity_tools as liquidity_tools  # noqa: E402


def _posted_body(spy: mock.Mock) -> dict:
    return spy.call_args.kwargs.get("body") or spy.call_args.args[5]


class TestDepositValidation:
    def _deposit(self, **overrides: Any):
        kwargs: dict[str, Any] = {"address": "0xabc", "amount_ait": Decimal("10"), "pool_id": "main"}
        kwargs.update(overrides)
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(liquidity_tools, "_run_http", spy):
            out = liquidity_tools.build_liquidity_deposit(**kwargs, role="hub")
        return json.loads(out), spy

    def test_valid_deposit_converts_units(self):
        result, spy = self._deposit(lock_days=30, fee_ait=Decimal("0.01"))
        assert "error" not in result
        body = _posted_body(spy)
        assert body["amount"] == 360_000_000
        assert body["fee"] == 360_000
        assert body["lock_days"] == 30

    def test_zero_amount_refused(self):
        result, spy = self._deposit(amount_ait=Decimal("0"))
        assert "error" in result
        spy.assert_not_called()

    def test_negative_amount_refused(self):
        result, spy = self._deposit(amount_ait=Decimal("-5"))
        assert "error" in result
        spy.assert_not_called()

    def test_sub_unit_amount_refused(self):
        """Positive but rounds to zero compute units — must not forward."""
        result, spy = self._deposit(amount_ait=Decimal("0.0000000001"))
        assert "error" in result
        assert "zero compute units" in result["error"]
        spy.assert_not_called()

    def test_non_numeric_amount_is_json_error(self):
        result, spy = self._deposit(amount_ait="not-a-number")
        assert "error" in result
        spy.assert_not_called()

    def test_negative_fee_refused(self):
        result, spy = self._deposit(fee_ait=Decimal("-0.01"))
        assert "error" in result
        spy.assert_not_called()

    def test_zero_fee_allowed(self):
        result, spy = self._deposit(fee_ait=Decimal("0"))
        assert "error" not in result
        assert _posted_body(spy)["fee"] == 0

    def test_lock_days_over_chain_limit_refused(self):
        result, spy = self._deposit(lock_days=36501)
        assert "error" in result
        spy.assert_not_called()

    def test_lock_days_at_limit_allowed(self):
        result, spy = self._deposit(lock_days=36500)
        assert "error" not in result
        assert _posted_body(spy)["lock_days"] == 36500


class TestWithdrawClaimValidation:
    def _call(self, tool: Callable[..., str], fee_ait: Decimal | str):
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(liquidity_tools, "_run_http", spy):
            out = tool(
                address="0xabc",
                stake_id="stake-1",
                pool_id="main",
                fee_ait=fee_ait,
                role="hub",
            )
        return json.loads(out), spy

    def test_withdraw_negative_fee_refused(self):
        result, spy = self._call(liquidity_tools.build_liquidity_withdraw, Decimal("-1"))
        assert "error" in result
        spy.assert_not_called()

    def test_withdraw_non_numeric_fee_is_json_error(self):
        result, spy = self._call(liquidity_tools.build_liquidity_withdraw, "abc")
        assert "error" in result
        spy.assert_not_called()

    def test_claim_valid_fee(self):
        result, spy = self._call(liquidity_tools.build_liquidity_claim, Decimal("0.02"))
        assert "error" not in result
        assert _posted_body(spy)["fee"] == 720_000

    def test_claim_negative_fee_refused(self):
        result, spy = self._call(liquidity_tools.build_liquidity_claim, Decimal("-0.5"))
        assert "error" in result
        spy.assert_not_called()
