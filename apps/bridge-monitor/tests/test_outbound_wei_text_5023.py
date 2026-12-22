"""#5023 pins — a large outbound transfer must not stall the deposit scan.

AUDIT-BM-OUTBOUND-WEI-OVERFLOW-STOPS-SCAN-1: ``bridge_outbound.value_wei``
was a SQLite INTEGER (signed 64-bit, max ~9.223 ETH in wei). A bigger send
overflowed the Python binding inside ``record_outbound``, the exception
escaped ``_handle_block_tx`` unscathed, ``poll_ethereum`` aborted before the
cursor moved, and every later poll re-hit the same block — the deposit scan
stopped for good.

Fixes pinned here:

- wei is stored as exact decimal TEXT (with the legacy INTEGER table
  rebuilt forward, rows preserved);
- a >2^63 send lands with its exact wei value and the scan cursor moves on;
- a failure inside ``_record_outbound`` is contained per transaction:
  alert, never an escaped raise. (#5066 later rewrote the cursor half of
  this contract — the scan now deliberately holds and retries rather than
  moving past a missing leg; see test_outbound_leg_transient_5066.py.)
"""

import os
import sqlite3
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import bridge_monitor.storage as storage  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402

# 2^63 = 9223372036854775808 — 10 ETH in wei overflows it, 9 ETH does not.
WEI_10_ETH = 10 * 10**18
assert WEI_10_ETH > 2**63 - 1


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "DB_PATH", db_path)
    return db_path


@pytest.fixture
def monitor(db, monkeypatch):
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
    tx.get = lambda k, d=None: {"to": to, "value": value_wei, "from": "0x" + "a" * 40}.get(k, d)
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
        return conn.execute("SELECT value_wei, kind FROM bridge_outbound WHERE tx_hash = ?", (tx_hash,)).fetchone()


# ---------------------------------------------------------------------------
# Exact large-value storage
# ---------------------------------------------------------------------------


def test_large_send_recorded_with_exact_wei(db):
    storage.init_db()
    assert storage.record_outbound("0xbig1", "0x" + "e" * 40, WEI_10_ETH, 7, "withdrawal")
    row = _row(db, "0xbig1")
    assert row is not None
    assert int(row[0]) == WEI_10_ETH
    # and the reconcile-facing totals read the exact value back
    assert storage.outbound_totals_wei()["withdrawal"] == WEI_10_ETH


def test_outbound_scan_branch_survives_large_send(monitor, db):
    """End to end through _handle_block_tx: the scan branch returns True
    (cursor may advance) and the row carries the exact wei."""
    ok = monitor._handle_block_tx(_w3(), _tx("0xbig2", "0x" + "e" * 40, WEI_10_ETH), 7)
    assert ok is True
    row = _row(db, "0xbig2")
    assert row is not None
    assert int(row[0]) == WEI_10_ETH


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _create_legacy_table(db_path: str) -> None:
    """The pre-#5023 shape: value_wei INTEGER, one small row already in it."""
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE bridge_outbound (
                tx_hash       TEXT PRIMARY KEY,
                to_address    TEXT NOT NULL,
                value_eth     NUMERIC NOT NULL,
                value_wei     INTEGER,
                gas_wei       INTEGER,
                block_height  INTEGER NOT NULL,
                kind          TEXT NOT NULL,
                matched_deposit_tx TEXT,
                note          TEXT,
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO bridge_outbound (tx_hash, to_address, value_eth, value_wei, gas_wei, block_height, kind) "
            "VALUES ('0xold1', '0xaaa', '0.005', 5000000000000000, 21000, 3, 'refund')"
        )
        conn.execute(
            "INSERT INTO bridge_outbound (tx_hash, to_address, value_eth, value_wei, gas_wei, block_height, kind) "
            "VALUES ('0xoldnull', '0xbbb', '0.001', NULL, NULL, 4, 'unidentified')"
        )
        conn.commit()


def test_migration_rebuilds_integer_column_and_preserves_rows(db):
    _create_legacy_table(db)
    storage.init_db()
    with sqlite3.connect(db) as conn:
        decl = {r[1]: r[2].upper() for r in conn.execute("PRAGMA table_info(bridge_outbound)")}
    assert decl["value_wei"] == "TEXT"
    # pre-migration rows survive with exact values and NULLs preserved
    assert int(_row(db, "0xold1")[0]) == 5000000000000000
    assert _row(db, "0xoldnull")[0] is None
    # and a post-migration large insert lands exactly — the whole point
    assert storage.record_outbound("0xbig3", "0x" + "e" * 40, WEI_10_ETH, 7, "withdrawal")
    assert int(_row(db, "0xbig3")[0]) == WEI_10_ETH


def test_migration_is_idempotent(db):
    _create_legacy_table(db)
    storage.init_db()
    storage.init_db()  # second service / restart — no error, no double copy
    with sqlite3.connect(db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM bridge_outbound").fetchone()[0]
    assert count == 2


# ---------------------------------------------------------------------------
# Per-transaction containment
# ---------------------------------------------------------------------------


def test_record_failure_contained_and_scan_continues(monitor, db, caplog):
    """A raising storage layer must not escape into the scan loop: the tx is
    contained with an alert. #5066 rewrote the rest of this contract: the
    containment used to report success and mark the reconcile uncertain,
    which dropped the leg from the ledger for good — the handler now
    reports not-ok so the cursor holds and the next poll retries, and no
    uncertainty is marked because a completed window always has every leg."""
    import logging

    monitor._recon_active = True
    monitor._recon_uncertain = False
    with patch(
        "bridge_monitor.runtime.record_outbound",
        side_effect=OverflowError("Python int too large to convert to SQLite INTEGER"),
    ):
        with caplog.at_level(logging.CRITICAL):
            ok = monitor._handle_block_tx(_w3(), _tx("0xfail1", "0x" + "e" * 40, WEI_10_ETH), 7)
    assert ok is False  # #5066: cursor holds, the leg retries next poll
    assert monitor._recon_uncertain is False  # #5066: retry recovers — no degraded carry
    assert any("outbound" in r.getMessage().lower() and "0xfail1" in r.getMessage() for r in caplog.records)


def test_scan_block_range_cursor_advances_past_large_send(monitor, db):
    """The audit's done-when end to end: _scan_block_range over a block
    carrying a 10 ETH outbound send advances the cursor past it — the
    pre-fix overflow aborted the poll with the cursor pinned before the
    block, so every later poll re-hit it and the scan stopped for good."""
    from bridge_monitor.storage import get_cursor

    def _block(num, txs):
        return {"transactions": txs}

    big_tx = _tx("0xbigscan", "0x" + "e" * 40, WEI_10_ETH)
    w3 = _w3()
    w3.eth.get_block = lambda num, full_transactions=True: _block(num, [big_tx] if num == 6 else [])

    monitor.cycle_timeout = 60
    with (
        patch.object(BridgeMonitor, "_recon_begin", lambda self, w3, start: None),
        patch.object(BridgeMonitor, "_reconcile_eth_range", lambda self, w3, end: None),
    ):
        monitor._scan_block_range(w3, 5, 8)

    assert get_cursor("last_processed_block") == 8
    row = _row(db, "0xbigscan")
    assert row is not None
    assert int(row[0]) == WEI_10_ETH
