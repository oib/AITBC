"""#5026 pins — the balance-delta reconcile must carry an unchecked window
forward until it is really checked, and report every distinct surplus.

AUDIT-BM-RECONCILE-HICCUP-HIDES-SURPLUS-1: the internal-transfer detector
(#3702) compared balances only when a whole scan range completed inside
one poll. One failed RPC call — a block fetch, the start- or end-balance
read, one receipt — and the window was never checked: the next poll
re-armed with a starting balance that already contained the unexplained
ETH. And the once-per-hour single-key throttle collapsed two transfers in
consecutive ranges into one alert naming only the first.

Done when (audit): each failure still ends in an alert on a later clean
poll, and two transfers in consecutive ranges are both reported.

Scenario shape (the audit's repro): the window starts at block 5, an
internal transfer lands in block 5 (no top-level transaction — only the
balance moves), a normal deposit lands in block 6, the scan covers
blocks 5..10 across one or two polls.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import bridge_monitor.storage as storage  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402

BRIDGE = "0x" + "a" * 40
V_INVIS = 4 * 10**18  # the internal transfer — invisible to the block scan
V_DEP = 1 * 10**18  # the normal deposit in block 6
B0 = 20 * 10**18  # bridge balance at block 4


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", BRIDGE)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    storage.init_db()
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    m.cycle_timeout = 600
    # deposit processing is not what these pins cover — keep the scan clean
    m.process_deposit = lambda *a, **k: None
    return m


class ChainSim:
    """A tiny deterministic chain: internal transfer in block 5, one real
    deposit tx in block 6, balances exact per height. Failure injection is
    scripted per call kind and consumed across polls."""

    def __init__(self):
        self.fail_block_fetch_at: set[int] = set()
        self.fail_balance_at: set[int] = set()  # heights whose balance read raises
        self.fail_receipt_for: set[str] = set()
        self.balance_calls = 0

    def w3(self):
        w3 = MagicMock()
        w3.eth.get_block = self._get_block
        w3.eth.get_balance = self._get_balance
        w3.eth.get_transaction_receipt = self._get_receipt
        return w3

    def _get_block(self, num, full_transactions=True):
        if num in self.fail_block_fetch_at:
            self.fail_block_fetch_at.discard(num)
            raise ConnectionError(f"block {num} fetch failed")
        txs = []
        if num == 6:
            tx = MagicMock()
            tx.hash = MagicMock()
            tx.hash.hex.return_value = "0xdep6"
            tx.get = lambda k, d=None: {"to": BRIDGE, "from": "0x" + "e" * 40, "value": V_DEP}.get(k, d)
            txs = [tx]
        return {"transactions": txs}

    def _get_balance(self, addr, block_num):
        self.balance_calls += 1
        if block_num in self.fail_balance_at:
            raise ConnectionError(f"balance at {block_num} unreadable")
        if block_num < 5:
            return B0
        if block_num < 6:
            return B0 + V_INVIS
        return B0 + V_INVIS + V_DEP

    def _get_receipt(self, tx_hash):
        key = tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash)
        if "dep6" in str(key) and "dep6" in self.fail_receipt_for:
            raise ConnectionError("receipt unreadable")
        receipt = MagicMock()
        receipt.get = lambda k, d=None: {"status": 1}.get(k, d)
        receipt.__getitem__ = lambda self2, k: {"gasUsed": 21000, "effectiveGasPrice": 10**9}[k]
        return receipt


def _scan_poll(monitor, chain, start, end):
    """One poll's scan, containing injected RPC failures the way poll_ethereum
    contains endpoint errors — the scan aborts, the cursor keeps whatever it
    reached. Only the injected ConnectionError is swallowed here: a real bug
    in the scan must still fail the pin."""
    try:
        monitor._scan_block_range(chain.w3(), start, end)
    except ConnectionError:
        pass


def _alerted_surplus(caplog):
    import logging

    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.CRITICAL and "internal/contract-wallet transfer" in r.getMessage()
    ]


# ---------------------------------------------------------------------------
# Control: a clean scan alerts on the invisible inflow
# ---------------------------------------------------------------------------


def test_control_clean_scan_alerts(monitor, caplog):
    import logging

    chain = ChainSim()
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 10)
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]


# ---------------------------------------------------------------------------
# The four single-failure shapes — each must still alert on a later poll
# ---------------------------------------------------------------------------


def test_block_fetch_failure_still_alerts_later(monitor, caplog):
    """Block 7's fetch dies once mid-scan. The scan aborts with the cursor
    short of the head; the next poll scans the remainder — and the window
    must still cover block 5's invisible inflow."""
    import logging

    chain = ChainSim()
    chain.fail_block_fetch_at = {7}
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 10)  # aborts at 7 — cursor at 6
        _scan_poll(monitor, chain, 7, 10)  # the remainder
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]


def test_start_balance_failure_still_alerts_later(monitor, caplog):
    """The block-4 balance read fails through the whole first poll — the
    window cannot even arm. The carry must hold the window open until a
    later clean poll really checks it."""
    import logging

    chain = ChainSim()
    chain.fail_balance_at = {4}  # unreadable through the whole first poll
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 10)
        chain.fail_balance_at = set()  # endpoint recovers
        _scan_poll(monitor, chain, 11, 12)  # the chain grew — production never rescans 5..10
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]


def test_end_balance_failure_still_alerts_later(monitor, caplog):
    """The end-of-range balance read fails during the first poll's
    reconcile — one hiccup — and the check must still happen later."""
    import logging

    chain = ChainSim()
    chain.fail_balance_at = {10}
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 10)
        chain.fail_balance_at = set()
        _scan_poll(monitor, chain, 11, 12)  # fresh blocks — the unchecked window must carry
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]


def test_receipt_failure_still_alerts_later(monitor, caplog):
    """One receipt read fails — the inflow accounting is uncertain for the
    window. The receipt is immutable chain state: a later poll re-reads it
    and the window really gets checked."""
    import logging

    chain = ChainSim()
    chain.fail_receipt_for = {"dep6"}  # fails through the whole first poll — scan read AND in-poll retry
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 10)
        chain.fail_receipt_for = set()  # endpoint recovers
        _scan_poll(monitor, chain, 11, 12)  # fresh blocks — the pending receipt must be re-read
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]


# ---------------------------------------------------------------------------
# Distinct surpluses are all reported
# ---------------------------------------------------------------------------


def test_two_transfers_consecutive_ranges_both_reported(monitor, caplog):
    """The audit's second gap: two internal transfers in consecutive ranges
    must produce two alerts — the throttle may not collapse distinct
    findings into the first one."""
    import logging

    chain = ChainSim()
    # a second invisible inflow in block 8 (the second range)
    original_balance = chain._get_balance

    def balance2(addr, block_num):
        base = original_balance(addr, block_num)
        if block_num >= 8:
            return base + V_INVIS
        return base

    chain._get_balance = balance2
    with caplog.at_level(logging.CRITICAL):
        _scan_poll(monitor, chain, 5, 7)
        _scan_poll(monitor, chain, 8, 10)
    alerts = _alerted_surplus(caplog)
    assert len(alerts) == 2
    assert all(str(V_INVIS) in a for a in alerts)
