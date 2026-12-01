"""#3696 pins: the oracle-down and below-minimum gate branches must not
adopt a row the wallet side owns.

Race: ``process_deposit`` checks ``get_deposit`` then
``_compute_amount_and_gate`` calls ``create_deposit`` — a wallet-side
writer can land the same tx hash in between, ``create_deposit`` returns
None, and pre-fix code ignored that and still ran ``_mark_for_retry`` /
the FAILED ``update_deposit`` CAS — flipping a wallet-owned 'pending'
row to PENDING_RETRY or FAILED.
"""

import os
import sqlite3
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor import storage  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402

TX = "0x" + "d" * 64
FROM = "0x" + "e" * 40
RECIP = "0x" + "f" * 40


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
        return BridgeMonitor()


def _seed_wallet_row(tx_hash: str) -> None:
    """Insert the row exactly as the wallet side writes it."""
    with sqlite3.connect(str(storage.DB_PATH)) as conn:
        conn.execute(
            """
            INSERT INTO eth_deposits
            (id, tx_hash, from_address, recipient, amount_eth, amount_ait, status, created_at, owner)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("dep_wallet1", tx_hash, FROM, RECIP, "0.5", "0", "pending", "2026-11-29T00:00:00+00:00", "wallet"),
        )
        conn.commit()


def _row(tx_hash: str) -> dict:
    with sqlite3.connect(str(storage.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM eth_deposits WHERE tx_hash = ?", (tx_hash,)).fetchone())


def test_oracle_down_leaves_wallet_row_to_owner(monitor, monkeypatch):
    """Oracle outage + raced wallet row → no PENDING_RETRY adoption."""
    _seed_wallet_row(TX)
    monkeypatch.setattr(monitor, "calculate_ait_amount", lambda *a, **k: None)

    ait_amount, _eth, _ait = monitor._compute_amount_and_gate(TX, FROM, Decimal("0.5"), RECIP)

    assert ait_amount is None
    row = _row(TX)
    assert row["status"] == "pending", "wallet-owned row must not be flipped to pending_retry"
    assert row["owner"] == "wallet"
    assert row["retry_count"] in (0, None)


def test_below_min_leaves_wallet_row_to_owner(monitor, monkeypatch):
    """Below-minimum + raced wallet row → no FAILED flip."""
    _seed_wallet_row(TX)
    monkeypatch.setattr(monitor, "calculate_ait_amount", lambda *a, **k: Decimal("0.5"))

    ait_amount, _eth, _ait = monitor._compute_amount_and_gate(TX, FROM, Decimal("0.5"), RECIP)

    assert ait_amount is None
    row = _row(TX)
    assert row["status"] == "pending", "wallet-owned row must not be flipped to failed"
    assert row["owner"] == "wallet"


def test_oracle_down_still_retries_own_row(monitor, monkeypatch):
    """Positive control: with no foreign row the monitor creates + retries."""
    monkeypatch.setattr(monitor, "calculate_ait_amount", lambda *a, **k: None)

    monitor._compute_amount_and_gate(TX, FROM, Decimal("0.5"), RECIP)

    row = _row(TX)
    assert row["owner"] == "monitor"
    assert row["status"] == "pending_retry"


def test_below_min_still_fails_own_row(monitor, monkeypatch):
    """Positive control: monitor-created below-min row still goes FAILED."""
    monkeypatch.setattr(monitor, "calculate_ait_amount", lambda *a, **k: Decimal("0.5"))

    monitor._compute_amount_and_gate(TX, FROM, Decimal("0.5"), RECIP)

    row = _row(TX)
    assert row["owner"] == "monitor"
    assert row["status"] == "failed"
