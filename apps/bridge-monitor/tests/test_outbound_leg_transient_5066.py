"""#5066 pins — a transient failure ledgering an outbound leg must not drop
the leg for good.

AUDIT-BM-OUTBOUND-LEG-LOST-TRANSIENT-1: the #5023 containment swallowed the
failure, alerted, and let the scan cursor advance — the leg never entered
bridge_outbound and no later pass ever looked at the block again. The
prescription: retry transient ledger failures instead of moving the cursor
past them. The mechanism already exists for deposits — ``block_ok`` holds
the cursor — the outbound path simply never reported its failure into it.
"""

import os
import sqlite3
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import bridge_monitor.storage as storage  # noqa: E402
import bridge_monitor.runtime as runtime  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402

BRIDGE = "0x" + "a" * 40


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    return db_path


@pytest.fixture
def monitor(db, monkeypatch):
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", BRIDGE)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    m.cycle_timeout = 300
    return m


def _outbound_tx(tx_hash: str, value_wei: int = 10**17):
    """A send FROM the bridge wallet — the outbound-leg shape."""
    tx = MagicMock()
    tx.hash = MagicMock()
    tx.hash.hex.return_value = tx_hash
    tx.get = lambda k, d=None: {"to": "0x" + "d" * 40, "value": value_wei, "from": BRIDGE}.get(k, d)
    return tx


def _w3():
    w3 = MagicMock()
    receipt = MagicMock()
    receipt.__getitem__ = lambda self, k: {"gasUsed": 21000, "effectiveGasPrice": 10**9}[k]
    receipt.get = lambda k, d=None: {"status": 1}.get(k, d)
    w3.eth.get_transaction_receipt.return_value = receipt
    return w3


def _row(db_path: str, tx_hash: str):
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT tx_hash FROM bridge_outbound WHERE tx_hash = ?", (tx_hash,)).fetchone()


class TestOutboundLegRetry:
    def test_failed_leg_reports_not_ok(self, monitor, db):
        """ATTACK: a ledgering failure must surface as block-not-ok so the
        cursor holds — pre-fix the containment reports success unconditionally."""
        tx = _outbound_tx("0xbeef01")
        with patch.object(runtime, "record_outbound", side_effect=sqlite3.OperationalError("database is locked")):
            ok = monitor._handle_block_tx(_w3(), tx, 100)
        assert ok is False, "failed outbound ledgering must hold the cursor"

    def test_transient_failure_recovers_on_rescan(self, monitor, db):
        """ATTACK end-to-end: first scan pass fails transiently — cursor must
        hold; second pass (failure cleared) records the leg and advances."""
        tx_hash = "0xbeef02"
        block = {"transactions": [_outbound_tx(tx_hash)]}
        w3 = _w3()
        w3.eth.get_block.return_value = block
        with patch.object(runtime, "record_outbound", side_effect=sqlite3.OperationalError("database is locked")):
            monitor._scan_block_range(w3, 100, 100)
        cursor = storage.get_cursor("last_processed_block")
        assert cursor != 100, "cursor moved past a block whose outbound leg was never ledgered"
        # failure clears — the rescan must ledger the leg
        monitor._scan_block_range(w3, 100, 100)
        assert storage.get_cursor("last_processed_block") == 100
        assert _row(db, tx_hash) is not None, "retried leg never made the ledger"

    def test_alert_still_fires_on_failure(self, monitor, db):
        """CONTROL: the #5023 containment behavior is preserved — no raise
        escapes, the alert fires."""
        alerts = []
        monitor._float_alert = lambda key, msg: alerts.append(key)
        tx = _outbound_tx("0xbeef03")
        with patch.object(runtime, "record_outbound", side_effect=RuntimeError("boom")):
            monitor._handle_block_tx(_w3(), tx, 100)  # must not raise
        assert any("outbound_record" in k for k in alerts)

    def test_successful_leg_reports_ok(self, monitor, db):
        """CONTROL: a healthy leg still reports ok — the scan moves on."""
        tx = _outbound_tx("0xbeef04")
        ok = monitor._handle_block_tx(_w3(), tx, 100)
        assert ok is True
        assert _row(db, "0xbeef04") is not None
