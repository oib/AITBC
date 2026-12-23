"""#5062 AUDIT-BM-MANUAL-ROW-STARVES-CAP-1 — owner-ruled direction: C (both).

The defect: a manual payout larger than the float waits in PENDING_RETRY
("awaiting top-up") — no envelope, no nonce, nothing in motion — yet counts
as committed. Available drops to 0, the fraction cap is 0, and every later
deposit is terminally FAILED although the float could pay it; each stays
failed even after the top-up and needs its own manual payout or refund.

The owner's ruling (operator, 23 Dec): both halves combined.
1. Terminal FAIL is never right for a cap verdict — deferral preserves the
   protection property identically (the over-cap payout never executes in
   either world) without the customer harm; terminal failure buys zero
   safety. So a cap-exceeds verdict defers, always.
2. A row waiting for float must not count as committed — committed exists
   to stop sizing new payouts against float already in motion; a row with
   no envelope has nothing in motion and its execution re-validates at
   retry time. A row that cannot execute must not starve rows that can.
Plus the hard caveat: the low-float ALERT keeps counting waiting rows —
conservatism is correct for a warning signal even though it is wrong for
admission control; the two accountings answer different questions.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import (
    BridgeDepositStatus,
    create_deposit,
    get_deposit,
    sum_committed_ait,
    update_deposit,
)

import sqlite3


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
        m = BridgeMonitor()
    m._db_path = db_path  # #5091: the chain-dedup scan now gates every payout construction. This
    # file pins the cap/accounting semantics, not the scan — a clean chain
    # is the honest default; the scan itself is pinned end-to-end in
    # test_restored_ledger_repays_5091.py.
    m._payout_account_txs = lambda need_nonce=None, sender=None: []

    return m


def _units(ait: str):
    from aitbc.utils.units import ait_to_units

    return ait_to_units(Decimal(ait))


def _set_created(db_path: str, tx_hash: str, created: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE eth_deposits SET created_at = ? WHERE tx_hash = ?", (created, tx_hash))
    conn.commit()
    conn.close()


def _waiting_row(db_path, tx_hash, amount, created, *, signed: bool = False) -> None:
    """A PENDING_RETRY row — unbacked by default (no envelope, nothing in
    motion); ``signed=True`` plants a persisted envelope instead."""
    create_deposit(tx_hash, "0xfrom", "0.01", "0x" + "d" * 40)
    update_deposit(
        tx_hash,
        ait_amount=str(amount),
        status=BridgeDepositStatus.PENDING_RETRY,
        signed_tx='{"type":"TRANSFER","nonce":7}' if signed else "",
    )
    _set_created(db_path, tx_hash, created)


def _run_retry(monitor, balance_units):
    with (
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=balance_units),
    ):
        monitor.process_retry_queue()
    return build, post


class TestStarvationDefect:
    def test_p1_waiting_manual_row_does_not_starve_deposit(self, monitor):
        """The auditor's repro exactly: a waiting manual row of 150 AIT
        (older) plus a 10 AIT deposit behind it, float 100, fraction 0.5.
        The deposit must pay — the impossible spend must not reserve the
        entire float."""
        _waiting_row(monitor._db_path, "manual-wait1", 150, "2026-12-20T10:00:00")
        _waiting_row(monitor._db_path, "0xdep10", 10, "2026-12-20T11:00:00")
        build, post = _run_retry(monitor, _units("100"))
        dep = get_deposit("0xdep10")
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"deposit starved by the waiting row: {dep['status']} — {dep['error_message']}"
        )
        # and the manual row itself is untouched — still waiting for float
        manual = get_deposit("manual-wait1")
        assert manual["status"] == BridgeDepositStatus.PENDING_RETRY.value

    def test_p2_first_sight_deposit_behind_waiting_row_pays(self, monitor):
        """The auditor's first-sight case: a NEW deposit judged while the
        manual row waits. First sight is a separate gate
        (``_first_sight_cap_gate``) — the fix must cover both paths or the
        defect survives for exactly the deposits arriving during the wait."""
        _waiting_row(monitor._db_path, "manual-wait1", 150, "2026-12-20T10:00:00")
        with (
            patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
            patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}),
            patch.object(monitor, "_post_signed_tx", return_value="0xposted"),
            patch.object(monitor, "_payout_wallet_balance", return_value=_units("100")),
            patch.object(monitor, "_record_exchange_prepay", return_value=False),
        ):
            monitor.process_deposit("0xnewdep1", "0xfrom", Decimal("0.01"), "0xdata")
        dep = get_deposit("0xnewdep1")
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"first-sight deposit starved by the waiting row: {dep['status']} — {dep['error_message']}"
        )

    def test_p3_over_cap_deposit_defers_instead_of_failing(self, monitor):
        """The universal deferral half: a lone deposit genuinely over the cap
        (80 vs cap ~50 on float 100) must defer — never terminal, no budget
        spent — because deferral protects identically and completion stays
        possible."""
        _waiting_row(monitor._db_path, "0xdepbig", 80, "2026-12-20T10:00:00")
        build, post = _run_retry(monitor, _units("100"))
        dep = get_deposit("0xdepbig")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value, (
            f"over-cap deposit must defer, not terminate: {dep['status']}"
        )
        assert dep["status"] != BridgeDepositStatus.FAILED.value

    def test_p5_deferred_deposit_completes_after_topup(self, monitor):
        """The completion path the terminal failure destroyed: the same
        deposit, re-judged after the float grows, pays without any
        operator per-row intervention."""
        _waiting_row(monitor._db_path, "0xdepbig", 80, "2026-12-20T10:00:00")
        _run_retry(monitor, _units("100"))
        dep = get_deposit("0xdepbig")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        # the top-up lands and the deferral window passes — the deposit
        # re-evaluates against the real float
        conn = sqlite3.connect(monitor._db_path)
        conn.execute("UPDATE eth_deposits SET next_retry_at = '2020-01-01T00:00:00' WHERE tx_hash = '0xdepbig'")
        conn.commit()
        conn.close()
        build, post = _run_retry(monitor, _units("300"))
        dep = get_deposit("0xdepbig")
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"deferred deposit never completed after top-up: {dep['status']} — {dep['error_message']}"
        )

    def test_p9_first_sight_over_cap_defers_never_executes(self, monitor):
        """The first-sight deferral branch itself: a NEW deposit genuinely
        over the cap (80 vs ~50 on float 100) must defer at first sight —
        not die — and never sign. A mutation restoring terminal failure at
        the first-sight gate alone dies exactly here."""
        with (
            patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
            patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("80"), "3000", "0.5")),
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
            patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
            patch.object(monitor, "_payout_wallet_balance", return_value=_units("100")),
            patch.object(monitor, "_record_exchange_prepay", return_value=False),
        ):
            monitor.process_deposit("0xnewbig1", "0xfrom", Decimal("0.01"), "0xdata")
        dep = get_deposit("0xnewbig1")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value, (
            f"first-sight over-cap must defer, not terminate: {dep['status']}"
        )
        build.assert_not_called()
        post.assert_not_called()

    def test_p10_mutual_starvation_deadlock_breaks(self, monitor):
        """Why waiting rows must not count at execution validation either:
        manual row 90 (older) + unbacked deposit 60, float 100. If each
        counts the other, NEITHER can ever execute — a standby deadlock
        resolved only by operator intervention. In-motion accounting breaks
        it: the older row executes, the younger re-evaluates after."""
        _waiting_row(monitor._db_path, "manual-wait90", 90, "2026-12-20T10:00:00")
        _waiting_row(monitor._db_path, "0xdep60", 60, "2026-12-20T11:00:00")
        build, post = _run_retry(monitor, _units("100"))
        manual = get_deposit("manual-wait90")
        assert manual["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"mutual starvation: the executable row must execute — {manual['status']} — {manual['error_message']}"
        )


class TestProtectionPreserved:
    def test_p4_over_cap_deposit_never_executes(self, monitor):
        """Both-ways control — the protection property itself: while over
        the cap the payout is never built or broadcast, deferral or not."""
        _waiting_row(monitor._db_path, "0xdepbig", 80, "2026-12-20T10:00:00")
        build, post = _run_retry(monitor, _units("100"))
        build.assert_not_called()
        post.assert_not_called()
        dep = get_deposit("0xdepbig")
        assert dep["signed_tx"] in (None, "")

    def test_p6_envelope_carrying_row_still_counts(self, monitor):
        """Both-ways unit control: a PENDING_RETRY row carrying a signed
        envelope is money possibly in motion — it must stay committed in
        the admission accounting exactly as before."""
        _waiting_row(monitor._db_path, "0xsigned1", 60, "2026-12-20T10:00:00", signed=True)
        total = sum_committed_ait()
        assert total == Decimal("60"), f"envelope-carrying row un-counted: {total}"

    def test_p8_alert_accounting_keeps_counting_waiting_rows(self, monitor):
        """The owner's hard caveat: the low-float alert answers a different
        question than admission control — conservatism is correct for a
        warning. Scenario: float 200, an unbacked waiting row of 160 —
        admission sees available ~200 (the row cannot execute), but the
        alert must still read available ~40 and page the low float,
        exactly as before the split."""
        _waiting_row(monitor._db_path, "manual-wait1", 160, "2026-12-20T10:00:00")
        alerts: list[str] = []
        with (
            patch.object(monitor, "_payout_wallet_balance", return_value=_units("200")),
            patch.object(monitor, "_float_alert", side_effect=lambda key, msg: alerts.append(msg)),
        ):
            monitor._check_float()
        assert any("committed" in a for a in alerts), (
            "low-float alert went blind to waiting-row exposure — the two accountings must not unify"
        )


class TestCommittedSumSplit:
    def test_p7_unbacked_rows_invisible_to_admission(self, monitor):
        """Unit pin for the split: unbacked waiting rows — no envelope,
        nothing in motion — do not count in the admission accounting,
        while an envelope-carrying sibling counts in full."""
        _waiting_row(monitor._db_path, "manual-wait1", 150, "2026-12-20T10:00:00")
        _waiting_row(monitor._db_path, "0xdep10", 10, "2026-12-20T11:00:00")
        _waiting_row(monitor._db_path, "0xsigned1", 60, "2026-12-20T12:00:00", signed=True)
        total = sum_committed_ait(count_in_motion_only=True)
        assert total == Decimal("60"), f"split wrong: {total} (unbacked counted or envelope dropped)"
