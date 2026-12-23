"""#5029 AUDIT-BM-MANUAL-PAYOUT-CAPPED-AFTER-ABANDON-1.

A manual payout is documented uncapped — it is the remedy for a deposit
that is over the cap. But after one abandoned envelope the sweep re-queues
the row to PENDING_RETRY, and the retry path judged it like any deposit:
the cap failed it terminally, with the advice to top up and manual-payout
— the very row that advice produced.

The retry gate now treats ``manual-*`` rows as deliberately uncapped: no
fraction/absolute cap applies, but the balance must still cover the amount
(committed-aware, one fee headroom) — an uncovered or unreadable float
defers the row without failing it and without spending retry budget.
An ordinary deposit over the cap still fails.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import BridgeDepositStatus, create_deposit, get_deposit, update_deposit

MANUAL_HASH = "manual-20261222T000000.000001"
ENVELOPE = {"type": "TRANSFER", "nonce": 3, "amount": "80"}


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()  # #5091: the chain-dedup scan now gates every payout construction. These
    # tests pin pre-scan behaviors (pricing, serialization, budget, cap) and
    # their harnesses cannot serve realistic full-chain history — a clean
    # chain is the honest default here; the scan itself is pinned end-to-end
    # in test_restored_ledger_repays_5091.py and test_payout_txs_paging_3697.py.
    m._payout_account_txs = lambda need_nonce=None, sender=None: []

    return m


def _manual_retry_row(amount: str = "80") -> None:
    """The audit repro: a manual payout whose envelope was abandoned —
    PENDING_RETRY, signed envelope cleared, priced amount locked."""
    create_deposit(MANUAL_HASH, "manual", "0", "0x" + "d" * 40)
    update_deposit(MANUAL_HASH, ait_amount=amount, status=BridgeDepositStatus.PENDING_RETRY, signed_tx="")


def _run_retry(monitor, balance_units):
    with (
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value=dict(ENVELOPE)) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=balance_units),
    ):
        monitor.process_retry_queue()
    return build, post


class TestManualRetryUncapped:
    def test_manual_retry_over_cap_is_resubmitted(self, monitor):
        """The audit's repro: float 100 AIT (fraction cap ~50), manual payout
        of 80 AIT — over the cap but covered by the float → re-signed and
        SUBMITTED, never FAILED."""
        from aitbc.utils.units import ait_to_units

        _manual_retry_row("80")
        build, post = _run_retry(monitor, ait_to_units(Decimal("100")))
        dep = get_deposit(MANUAL_HASH)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, dep["error_message"]
        build.assert_called_once()
        post.assert_called_once()
        assert "cap" not in (dep["error_message"] or "").lower()

    def test_manual_retry_float_short_defers_not_fails(self, monitor):
        """Uncapped is not unbacked: a float that cannot cover the manual
        amount defers the row — no envelope signed, retry budget unspent,
        not terminal."""
        from aitbc.utils.units import ait_to_units

        _manual_retry_row("80")
        build, post = _run_retry(monitor, ait_to_units(Decimal("50")))
        dep = get_deposit(MANUAL_HASH)
        build.assert_not_called()
        post.assert_not_called()
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        assert dep["status"] != BridgeDepositStatus.FAILED.value
        assert dep["signed_tx"] in (None, "")

    def test_manual_retry_balance_unknown_defers_not_fails(self, monitor):
        """An unreadable balance must not fail an operator's deliberate
        payout blind — defer like the cap gate's unknown verdict."""
        _manual_retry_row("80")
        build, post = _run_retry(monitor, None)
        dep = get_deposit(MANUAL_HASH)
        build.assert_not_called()
        post.assert_not_called()
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value

    def test_ordinary_retry_over_cap_defers_since_5062(self, monitor):
        """REGRESSION DOCUMENTATION, updated by #5062: this control pinned
        terminal failure for ordinary over-cap deposits — proof the manual
        exemption did not leak. The owner's #5062 ruling removed terminal
        failure for EVERY cap verdict (it buys zero safety over deferral),
        so the control now binds the other half of the protection: the cap
        still never executes an over-cap ordinary deposit — no envelope is
        built or broadcast — while the row defers instead of dying."""
        from aitbc.utils.units import ait_to_units

        create_deposit("0xordinary1", "0xfrom", "0.01", "0x" + "d" * 40)
        update_deposit("0xordinary1", ait_amount="80", status=BridgeDepositStatus.PENDING_RETRY)
        build, post = _run_retry(monitor, ait_to_units(Decimal("100")))
        dep = get_deposit("0xordinary1")
        build.assert_not_called()
        post.assert_not_called()
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        assert "payout exceeds per-deposit cap" in (dep["error_message"] or "")
