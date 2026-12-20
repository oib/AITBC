"""Pin for #4932: unidentified outbound sends must warn once, not per re-scan.

A bridge-monitor restart re-scans recent blocks; before the fix every old
``unidentified`` send re-logged ``matched nothing`` and a burst tripped
AITBCJournalWarnings. The warning now fires only when ``record_outbound``
actually writes the row (INSERT OR IGNORE dedupe) — a re-scan of an
already-ledgered send stays silent while a genuinely new unidentified send
still alerts.
"""

import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bridge_monitor.main import BridgeMonitor  # noqa: E402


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
    m._payout_wallet_balance = lambda: 10**15
    return m


def _tx(tx_hash: str, to: str, value_wei: int):
    tx = MagicMock()
    tx.hash = MagicMock()
    tx.hash.hex.return_value = tx_hash
    tx.get = lambda k, d=None: {"to": to, "value": value_wei}.get(k, d)
    return tx


def _w3():
    w3 = MagicMock()
    receipt = MagicMock()
    receipt.__getitem__ = lambda self, k: {"gasUsed": 21000, "effectiveGasPrice": 10**9}[k]
    receipt.get = lambda k, d=None: {"status": 1}.get(k, d)
    receipt["gasUsed"] = 21000
    receipt["effectiveGasPrice"] = 10**9
    receipt["status"] = 1
    w3.eth.get_transaction_receipt.return_value = receipt
    return w3


def _unidentified_warnings(caplog):
    return [r for r in caplog.records if r.levelno >= logging.WARNING and "matched nothing (unidentified)" in r.getMessage()]


def test_unidentified_warns_once_across_rescan(monitor, caplog):
    """Second _record_outbound for the same tx (post-restart re-scan) is silent."""
    dest = "0x" + "e" * 40
    with caplog.at_level(logging.WARNING):
        monitor._record_outbound(_w3(), _tx("0xdeadbeef", dest, 10**17), 55)
        monitor._record_outbound(_w3(), _tx("0xdeadbeef", dest, 10**17), 55)
    assert len(_unidentified_warnings(caplog)) == 1


def test_unidentified_still_warns_for_new_send(monitor, caplog):
    """A genuinely new unidentified send keeps alerting."""
    with caplog.at_level(logging.WARNING):
        monitor._record_outbound(_w3(), _tx("0xnewsend1", "0x" + "e" * 40, 10**17), 55)
        monitor._record_outbound(_w3(), _tx("0xnewsend2", "0x" + "f" * 40, 10**17), 55)
    assert len(_unidentified_warnings(caplog)) == 2


def test_identified_kinds_never_warn(monitor, caplog):
    """withdrawal/refund/self_send paths are unchanged — no warning either way."""
    monitor.funding_sources = {"0x" + "f" * 40}
    with caplog.at_level(logging.WARNING):
        monitor._record_outbound(_w3(), _tx("0xfundsend", "0x" + "f" * 40, 10**17), 55)
        monitor._record_outbound(_w3(), _tx("0xfundsend", "0x" + "f" * 40, 10**17), 55)
    assert _unidentified_warnings(caplog) == []
