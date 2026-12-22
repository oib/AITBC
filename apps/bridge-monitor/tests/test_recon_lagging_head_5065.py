"""#5065 pins — a scan pass that ends before the carried reconcile window's
since_block must neither account nor compare.

Gap in #5026: the carried window [since_block-1, end] assumes end >=
since_block. A lagging/reset RPC head breaks that twice:

1. COMPARE inversion: a pass ending at end < since_block compares the
   start balance against an EARLIER height — net outflow in between
   (a legitimate payout) reads as phantom balance growth -> false
   internal-transfer alert.
2. ACCOUNTING inversion: a rescan covering blocks below since_block
   (cursor reset, #4050) ledgers those blocks' outbound legs into the
   window even though they are already inside the starting balance —
   again phantom surplus.
"""

import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import bridge_monitor.storage as storage  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402

BRIDGE = "0x" + "a" * 40
V_OUT = 2 * 10**18  # a legitimate payout the bridge sent
GAS = 21000 * 10**9
B0 = 20 * 10**18
V_INVIS = 4 * 10**18


import pytest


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
    m.process_deposit = lambda *a, **k: None
    return m


def _outbound_tx(block: int):
    tx = MagicMock()
    tx.hash = MagicMock()
    tx.hash.hex.return_value = f"0xout{block}"
    tx.get = lambda k, d=None: {"from": BRIDGE, "to": "0x" + "f" * 40, "value": V_OUT, "input": "0x"}.get(k, d)
    return tx


class OutboundChain:
    """Bridge payout in block 8 (or 9): balance drops there; exact per height."""

    def __init__(self, out_block: int = 8):
        self.out_block = out_block

    def w3(self):
        w3 = MagicMock()
        w3.eth.get_block = self._get_block
        w3.eth.get_balance = self._get_balance
        w3.eth.get_transaction_receipt = self._get_receipt
        return w3

    def _get_block(self, num, full_transactions=True):
        txs = [_outbound_tx(num)] if num == self.out_block else []
        return {"transactions": txs}

    def _get_balance(self, addr, block_num):
        if block_num < self.out_block:
            return B0
        return B0 - V_OUT - GAS

    def _get_receipt(self, tx_hash):
        receipt = MagicMock()
        receipt.get = lambda k, d=None: {"status": 1}.get(k, d)
        receipt.__getitem__ = lambda self2, k: {"gasUsed": 21000, "effectiveGasPrice": 10**9}[k]
        return receipt


def _surplus_alerts(caplog):
    import logging

    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.CRITICAL and "internal/contract-wallet transfer" in r.getMessage()
    ]


def test_pass_ending_before_window_does_not_compare(monitor, caplog):
    """Window since=11; a lagging-head pass ends at block 8. The inverted
    compare reads the block-9..10 payout as phantom growth."""
    import logging

    chain = OutboundChain(out_block=9)
    w3 = chain.w3()
    monitor._recon_begin(w3, 11)  # window armed: start balance at block 10
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 11, 8)  # lagging head — empty scan, end < since
    assert _surplus_alerts(caplog) == []


def test_outbound_before_window_not_accounted(monitor, caplog):
    """Window since=11; a cursor-reset rescan covers blocks 6..15. The
    block-8 payout is inside the starting balance already — ledgering it
    as window outflow fabricates a surplus of exactly the payout."""
    import logging

    chain = OutboundChain(out_block=8)
    w3 = chain.w3()
    monitor._recon_begin(w3, 11)
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 6, 15)
    assert _surplus_alerts(caplog) == []


class InvisChain:
    """The #3702 control shape: invisible inflow inside the window."""

    def w3(self):
        w3 = MagicMock()
        w3.eth.get_block = lambda num, full_transactions=True: {"transactions": []}
        w3.eth.get_balance = self._get_balance
        w3.eth.get_transaction_receipt = self._receipt
        return w3

    def _get_balance(self, addr, block_num):
        if block_num < 12:
            return B0
        return B0 + V_INVIS

    def _receipt(self, tx_hash):
        receipt = MagicMock()
        receipt.get = lambda k, d=None: {"status": 1}.get(k, d)
        receipt.__getitem__ = lambda self2, k: {"gasUsed": 21000, "effectiveGasPrice": 10**9}[k]
        return receipt


def test_normal_forward_window_still_alerts(monitor, caplog):
    """Control: the guards must not blind the detector — an invisible
    inflow inside a forward window still reports."""
    import logging

    chain = InvisChain()
    w3 = chain.w3()
    monitor._recon_begin(w3, 11)
    with caplog.at_level(logging.CRITICAL):
        monitor._scan_block_range(w3, 11, 15)
    alerts = _surplus_alerts(caplog)
    assert len(alerts) == 1
    assert str(V_INVIS) in alerts[0]
