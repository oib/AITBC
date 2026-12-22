"""#3702 pins: balance-delta reconcile catches internal-transfer deposits.

The block scan only sees top-level ``tx.to == bridge`` transactions, so
ETH arriving via an internal call (Safe ``execTransaction``, ERC-4337
``handleOps``, batch senders) leaves no ledger row and no alert while the
cursor moves past it. Per completed scan range the monitor now compares
``eth_getBalance`` at the range endpoints against the ledgered
inflow/outflow/gas and alerts on unexplained surplus.

#5026 reshaped the mechanism: the reconcile window is a persistent carry
checked forward until REALLY checked, and the alert is a direct CRITICAL
per distinct finding — the once-per-hour throttle key is gone, so these
tests pin the log behavior (caplog), not ``_float_alert_last``. The
scan-time receipt read keys on the tx object (misses these string-keyed
mocks); entries go pending and the reconcile retry resolves them by
their canonical hash — the tests exercise that retry path naturally.
"""

import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor  # noqa: E402

BRIDGE = "0x" + "a" * 40
FUND = "0x" + "f" * 40
CONTRACT = "0x" + "9" * 40


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", BRIDGE)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        return BridgeMonitor()


def _w3(balances: dict[int, int], blocks: dict[int, dict], receipts: dict | None = None):
    """Minimal web3 stand-in: state-at-block balances, block fetches,
    and per-tx receipts."""
    w3 = MagicMock()
    w3.eth.get_balance.side_effect = lambda addr, block=None: balances.get(block, 0)
    w3.eth.get_block.side_effect = lambda n, full_transactions=False: blocks.get(n, {"transactions": []})
    w3.eth.get_transaction_receipt.side_effect = lambda h: (receipts or {}).get(h)
    return w3


def _alerts(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.CRITICAL and "internal/contract-wallet transfer" in r.getMessage()
    ]


def _tx(to: str, value: int, tx_hash: str, **fields):
    tx = MagicMock()
    tx.hash.hex.return_value = tx_hash
    data = {"to": to, "value": value, "from": FUND, "input": "0x", **fields}
    tx.get.side_effect = lambda k, d="": data.get(k, d)
    return tx


def test_internal_only_inflow_alerts_surplus(monitor, caplog):
    """A block whose only bridge-directed value is an internal transfer
    (top-level tx.to is a contract) → balance delta unexplained → ALERT."""
    internal = _tx(CONTRACT, 10**15, "0xinternal1")
    blocks = {5: {"transactions": [internal]}, 6: {"transactions": []}}
    # bridge balance grows by the internal value with nothing ledgered
    w3 = _w3({4: 10**18, 6: 10**18 + 10**15}, blocks)
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 5, 6)
    assert len(_alerts(caplog)) == 1


def test_top_level_inflow_is_explained_no_alert(monitor, caplog):
    """Same delta but the inflow IS a scanned top-level deposit (funding
    row) → accounted → no surplus alert."""
    monitor.funding_sources = {FUND}
    deposit = _tx(BRIDGE, 10**15, "0xdeposit1")
    receipts = {"0xdeposit1": {"status": 1, "gasUsed": 21000, "effectiveGasPrice": 10**9}}
    blocks = {5: {"transactions": [deposit]}, 6: {"transactions": []}}
    w3 = _w3({4: 10**18, 6: 10**18 + 10**15}, blocks, receipts)
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 5, 6)
    assert not _alerts(caplog)


def test_reverted_inflow_does_not_count(monitor, caplog):
    """A reverted deposit tx moves no value — it must not be accounted
    as inflow (else a real internal inflow in the same range would be
    masked... and vice versa the delta stays honest)."""
    monitor.funding_sources = {FUND}
    reverted = _tx(BRIDGE, 10**15, "0xreverted1")
    receipts = {"0xreverted1": {"status": 0, "gasUsed": 21000, "effectiveGasPrice": 10**9}}
    blocks = {5: {"transactions": [reverted]}, 6: {"transactions": []}}
    # balance UNCHANGED — reverted tx moved nothing
    w3 = _w3({4: 10**18, 6: 10**18}, blocks, receipts)
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 5, 6)
    assert not _alerts(caplog)


def test_unreadable_receipt_carries_window_unchecked(monitor, caplog):
    """Receipt unavailable → the entry stays pending, the reconcile cannot
    complete and the window carries forward unchecked (#5026) — no alert
    on a guess, but no silent discard either: the persisted carry holds
    the pending entry for the next poll's retry."""
    monitor.funding_sources = {FUND}
    deposit = _tx(BRIDGE, 10**15, "0xnoreceipt")
    blocks = {5: {"transactions": [deposit]}, 6: {"transactions": []}}
    w3 = _w3({4: 10**18, 6: 10**18 + 10**15}, blocks, receipts={})
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 5, 6)
    assert not _alerts(caplog)
    # the window was carried, not dropped: the carry record persists with
    # the deposit still pending its receipt
    import json as _json

    from bridge_monitor.storage import get_monitor_state

    carry = _json.loads(get_monitor_state("eth_recon_carry_v1"))
    assert carry["since_block"] == 5
    assert carry["txs"]["0xnoreceipt"]["moved"] is None


def test_held_cursor_carry_makes_rescan_idempotent(monitor, caplog):
    """An incomplete scan (block_ok False) does not reconcile that poll —
    but the partial accounting is NOT discarded (#5026): it persists in
    the carry keyed per tx, so the rescan accounting is idempotent. When
    the rescan completes, the inflow is counted exactly once — the delta
    stays fully explained and no phantom deficit or surplus fires."""
    monitor.funding_sources = {FUND}
    good = _tx(BRIDGE, 10**15, "0xgood1")
    # non-funding sender → reaches _safe_process_deposit → returns False
    bad = _tx(BRIDGE, 10**15, "0xbad1", **{"from": "0xdead"})
    blocks = {
        5: {"transactions": [good]},
        6: {"transactions": [bad]},  # process fails → cursor holds
    }
    receipts = {
        "0xgood1": {"status": 1, "gasUsed": 21000, "effectiveGasPrice": 10**9},
        "0xbad1": {"status": 1, "gasUsed": 21000, "effectiveGasPrice": 10**9},
    }
    w3 = _w3({4: 10**18, 6: 10**18 + 2 * 10**15, 7: 10**18 + 2 * 10**15}, blocks, receipts)
    with patch.object(monitor, "_safe_process_deposit", return_value=False):
        monitor._scan_block_range(w3, 5, 6)  # holds at 5 — block 6 unprocessed
    with caplog.at_level(logging.WARNING):
        with patch.object(monitor, "_safe_process_deposit", return_value=True):
            monitor._scan_block_range(w3, 6, 7)  # rescan completes
    assert not _alerts(caplog)
    deficits = [r.getMessage() for r in caplog.records if "reconcile deficit" in r.getMessage()]
    assert not deficits, "double-counted rescan would show as a deficit"
