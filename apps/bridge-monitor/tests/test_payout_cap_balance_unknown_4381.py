"""#4381 AUDIT-VAR-BM-PAYOUT-FRACTION-CAP-UNEVALUATED-ON-BALANCE-UNKNOWN-1.

When the payout-wallet balance read fails, the fraction cap cannot be
evaluated. The old code returned "balance unknown — cap unevaluated" and
paid anyway — one deposit could take the whole AIT float, silently (the
#3072 fail-open class). Now:

- ``_exceeds_payout_cap`` returns a tri-state verdict; "unknown" (balance
  unreadable AND no absolute BRIDGE_MAX_PAYOUT_AIT) defers the deposit to
  PENDING_RETRY without consuming retry budget — both at first sight and
  on the retry path.
- An absolute cap still bounds the payout while the balance is unreadable
  (over → FAILED, under → proceeds).
- ``_check_float`` raises the promised throttled CRITICAL alert on balance
  visibility loss.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import BridgeDepositStatus, create_deposit, get_deposit, update_deposit


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    """BridgeMonitor with temp DB and stubbed external deps."""
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")

    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    return m


class TestCapUnknownDefers:
    def test_first_sight_balance_unknown_defers(self, monitor):
        """No absolute cap + unreadable balance → PENDING_RETRY, no payout."""
        with (
            patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
            patch.object(monitor, "calculate_ait_amount", return_value=Decimal("100")),
            patch.object(monitor, "_payout_wallet_balance", return_value=None),
            patch.object(monitor, "_submit_payout") as submit,
            patch.object(monitor, "_build_signed_transfer") as build,
        ):
            monitor.process_deposit("0xunk1", "0xfrom", Decimal("0.01"), "0xdata")

        submit.assert_not_called()
        build.assert_not_called()
        dep = get_deposit("0xunk1")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        assert "cap unevaluated" in (dep["error_message"] or "")
        assert dep["next_retry_at"]  # deferred, not failed — retry budget untouched

    def test_retry_balance_unknown_defers_not_fails(self, monitor):
        """The retry path takes the same fail-closed defer — the row stays
        PENDING_RETRY instead of going FAILED on an unreadable probe."""
        create_deposit("0xunk2", "0xfrom", "0.01", "0x" + "d" * 40)
        update_deposit("0xunk2", ait_amount="100", status=BridgeDepositStatus.PENDING_RETRY)
        with (
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_build_signed_transfer") as build,
            patch.object(monitor, "_post_signed_tx") as post,
            patch.object(monitor, "_payout_wallet_balance", return_value=None),
        ):
            monitor.process_retry_queue()

        build.assert_not_called()
        post.assert_not_called()
        dep = get_deposit("0xunk2")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        assert "cap unevaluated" in (dep["error_message"] or "")

    def test_absolute_cap_still_bounds_under_unknown_balance(self, monitor):
        """BRIDGE_MAX_PAYOUT_AIT set + unreadable balance + amount under the
        absolute ceiling → the payout is still bounded, so it proceeds."""
        monitor.max_payout_ait = Decimal("200")
        with (
            patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
            patch.object(monitor, "calculate_ait_amount", return_value=Decimal("100")),
            patch.object(monitor, "_payout_wallet_balance", return_value=None),
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_submit_payout", return_value=True) as submit,
        ):
            monitor.process_deposit("0xunk3", "0xfrom", Decimal("0.01"), "0xdata")

        submit.assert_called_once()

    def test_verdict_tri_state(self, monitor):
        """Unit pin: unknown / ok / exceeds verdicts."""
        from aitbc.utils.units import ait_to_units

        with patch.object(monitor, "_payout_wallet_balance", return_value=None):
            assert monitor._exceeds_payout_cap(Decimal("1")) == (
                "unknown",
                "balance unknown — fraction cap unevaluated, no absolute cap set",
            )
        monitor.max_payout_ait = Decimal("0.5")
        with patch.object(monitor, "_payout_wallet_balance", return_value=None):
            assert monitor._exceeds_payout_cap(Decimal("1"))[0] == "exceeds"
            assert monitor._exceeds_payout_cap(Decimal("0.1"))[0] == "ok"
        monitor.max_payout_ait = None
        with patch.object(monitor, "_payout_wallet_balance", return_value=ait_to_units(100)):
            assert monitor._exceeds_payout_cap(Decimal("1"))[0] == "ok"
            assert monitor._exceeds_payout_cap(Decimal("100"))[0] == "exceeds"


class TestFloatVisibilityAlert:
    def test_check_float_alerts_on_balance_unknown(self, monitor, caplog):
        """The docstring-promised alert: unreadable balance → throttled
        CRITICAL, and it does not re-fire inside the interval."""
        monitor.eth_rpc.get_balance = MagicMock(return_value={"wei": 10**18})
        with patch.object(monitor, "_payout_wallet_balance", return_value=None):
            monitor._check_float()
            monitor._check_float()
        assert caplog.text.count("balance unreadable") == 1

    def test_check_float_recovers_silently_after_readable(self, monitor, caplog):
        """Once the balance reads again the visibility alert stops — a
        later outage alerts fresh (throttle key was reset on recovery)."""
        monitor.eth_rpc.get_balance = MagicMock(return_value={"wei": 10**18})
        with patch.object(monitor, "_payout_wallet_balance", return_value=None):
            monitor._check_float()
        caplog.clear()
        with patch.object(monitor, "_payout_wallet_balance", return_value=10**15):
            monitor._check_float()
        assert "balance unreadable" not in caplog.text
        with patch.object(monitor, "_payout_wallet_balance", return_value=None):
            monitor._check_float()
        assert "balance unreadable" in caplog.text
