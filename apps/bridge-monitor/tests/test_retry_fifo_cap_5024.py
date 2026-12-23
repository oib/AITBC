"""#5024 AUDIT-BM-LATER-DEPOSIT-FAILS-QUEUED-ONE-1.

A deposit that passed the cap at first sight and queued behind the payout
in flight could be terminally FAILED on retry by deposits that arrived
after it: ``sum_committed_ait`` counted every pending_retry row age-blind,
so the oldest row in the FIFO queue was judged against float that the
younger rows behind it merely hoped to use.

The audit's repro (float 100→90 after deposit 1 seals, cap fraction 0.5):
deposit 2 = 40 AIT (older), deposit 3 = 20 AIT (younger). The float covers
both (60 of 90) — yet deposit 2 failed with "40 AIT > payout cap 34.995
AIT (float 90 AIT, 20 AIT committed)".

Fix: the retry-path cap evaluation counts pending_retry rows only when
they strictly precede the evaluated row in the FIFO queue. In-flight
exposure (submitted/processing, wallet-side mint rows) counts regardless
of age — that money is real however young the row.
"""

import os
import sqlite3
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
    m._db_path = db_path  # #5091: the chain-dedup scan now gates every payout construction. These
    # tests pin pre-scan behaviors (pricing, serialization, budget, cap) and
    # their harnesses cannot serve realistic full-chain history — a clean
    # chain is the honest default here; the scan itself is pinned end-to-end
    # in test_restored_ledger_repays_5091.py and test_payout_txs_paging_3697.py.
    m._payout_account_txs = lambda need_nonce=None, sender=None: []

    return m


def _set_created(db_path: str, tx_hash: str, created: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE eth_deposits SET created_at = ? WHERE tx_hash = ?", (created, tx_hash))
    conn.commit()
    conn.close()


def _retry_row(db_path, tx_hash, amount, created):
    create_deposit(tx_hash, "0xfrom", "0.01", "0x" + "d" * 40)
    update_deposit(tx_hash, ait_amount=str(amount), status=BridgeDepositStatus.PENDING_RETRY)
    _set_created(db_path, tx_hash, created)


def _run_retry(monitor, balance_units):
    with (
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}),
        patch.object(monitor, "_post_signed_tx", return_value="0xposted"),
        patch.object(monitor, "_payout_wallet_balance", return_value=balance_units),
    ):
        monitor.process_retry_queue()


class TestAuditRepro:
    def test_older_row_not_failed_by_younger(self, monitor):
        """The audit's exact table: both rows pay — deposit 2 (40) is NOT
        failed by deposit 3's 20, and deposit 3 then passes against the
        real exposure of deposit 2's submitted envelope."""
        from aitbc.utils.units import ait_to_units

        _retry_row(monitor._db_path, "0xdep2", 40, "2026-12-20T10:00:00")
        _retry_row(monitor._db_path, "0xdep3", 20, "2026-12-20T11:00:00")
        _run_retry(monitor, ait_to_units(Decimal("90")))
        dep2 = get_deposit("0xdep2")
        dep3 = get_deposit("0xdep3")
        assert dep2["status"] == BridgeDepositStatus.SUBMITTED.value, dep2["error_message"]
        assert dep3["status"] == BridgeDepositStatus.SUBMITTED.value, dep3["error_message"]

    def test_oldest_genuinely_over_cap_defers_since_5062(self, monitor):
        """REGRESSION DOCUMENTATION, updated by #5062: this test originally
        pinned terminal failure for a genuinely over-cap row at the front
        of the line. The owner ruled (23 Dec) that terminal failure buys
        zero safety over deferral — the over-cap payout never executes in
        either world — while stranding customer money even after a top-up.
        80 AIT against a lone float of 100 (cap ~50) now DEFERS: never
        executed, never terminal, completion possible once the float grows."""
        from aitbc.utils.units import ait_to_units

        _retry_row(monitor._db_path, "0xdepbig", 80, "2026-12-20T10:00:00")
        _run_retry(monitor, ait_to_units(Decimal("100")))
        dep = get_deposit("0xdepbig")
        assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
        assert "payout exceeds per-deposit cap" in (dep["error_message"] or "")
        assert dep["signed_tx"] in (None, "")


class TestCommittedSumPositions:
    def test_younger_pending_retry_not_counted(self, monitor):
        """Unit pin: with row_position set, only strictly-older
        pending_retry rows enter the committed sum."""
        _retry_row(monitor._db_path, "0xolder", 10, "2026-12-20T10:00:00")
        _retry_row(monitor._db_path, "0xmiddle", 20, "2026-12-20T11:00:00")
        _retry_row(monitor._db_path, "0xyounger", 30, "2026-12-20T12:00:00")
        # evaluating 0xmiddle: 0xolder counts, 0xyounger does not
        total = sum_committed_ait(row_position=("2026-12-20T11:00:00", "0xmiddle"))
        assert total == Decimal("10"), total
        # no position (first-sight semantics): everything counts
        total_all = sum_committed_ait()
        assert total_all == Decimal("60"), total_all

    def test_younger_submitted_still_counted(self, monitor):
        """In-flight money is real exposure however young the row: a
        younger SUBMITTED row counts against an older retry row."""
        _retry_row(monitor._db_path, "0xoldretry", 10, "2026-12-20T10:00:00")
        create_deposit("0xyoungsub", "0xfrom", "0.01", "0x" + "d" * 40)
        update_deposit("0xyoungsub", ait_amount="25", status=BridgeDepositStatus.SUBMITTED)
        _set_created(monitor._db_path, "0xyoungsub", "2026-12-20T12:00:00")
        total = sum_committed_ait(row_position=("2026-12-20T10:00:00", "0xoldretry"))
        assert total == Decimal("25"), total

    def test_same_timestamp_tiebreak_deterministic(self, monitor):
        """Rows sharing a created_at second order by tx_hash — a row never
        counts itself, and the tie order is stable."""
        _retry_row(monitor._db_path, "0xaaa", 10, "2026-12-20T10:00:00")
        _retry_row(monitor._db_path, "0xbbb", 20, "2026-12-20T10:00:00")
        total = sum_committed_ait(row_position=("2026-12-20T10:00:00", "0xbbb"))
        assert total == Decimal("10"), total
