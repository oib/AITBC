"""Pins for AUDIT-WALLET-RESERVE-CORE-TABLE-FAILOPEN-1 (#4374).

#3072 made reserve read *faults* fail closed, but kept a
``missing_table_zero`` carve-out for "pre-feature" databases. That
carve-out was also applied to terms reading CORE ledger tables —
``eth_withdrawals`` (withdrawals term) and ``eth_deposits`` +
``exchange_monitor_marks`` (exchange_prepay_deposits term) — which
``init_db`` creates unconditionally in the same routine as every other
bridge table. A missing core table can only mean a corrupt/partial
schema or a wrong ``BRIDGE_DEPOSITS_DB`` path; treating it as zero
liability lets the float gate spend custodied funds it cannot see.

These pins drop each core table and prove the reserve reports
``ReserveUnknownError`` — the payout lanes' existing fail-closed
handling then blocks releases instead of paying out blind. Feature
tables (``bridge_sell_locks``, ``exchange_settlements``) keep the
unprovisioned-is-zero carve-out pinned by ``test_reserve_failopen_3072``.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge.bridge_db import init_db


def _bridge_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "bridge_deposits.db"
    monkeypatch.setattr("wallet_app.bridge.bridge_db.DB_PATH", str(db))
    init_db()
    return db


def _no_exchange_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{tmp_path}/absent/exchange.db")


def _drop(db: Path, table: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()


class TestCoreTableMissingFailsClosed:
    @pytest.mark.parametrize(
        "table",
        ["eth_withdrawals", "eth_deposits", "exchange_monitor_marks"],
    )
    def test_missing_core_table_makes_reserve_unknown(self, tmp_path, monkeypatch, table):
        """Each core ledger table absent → UNKNOWN, never zero."""
        db = _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        _drop(db, table)
        with pytest.raises(wdm.ReserveUnknownError):
            wdm._pending_eth_reserve()

    def test_absent_bridge_db_file_is_unknown(self, tmp_path, monkeypatch):
        """A DB path that does not exist yet connects as an empty file —
        every core table is missing, so the reserve must fail closed
        rather than report a fake-zero float."""
        db = tmp_path / "never_initialized.db"
        monkeypatch.setattr("wallet_app.bridge.bridge_db.DB_PATH", str(db))
        _no_exchange_db(tmp_path, monkeypatch)
        with pytest.raises(wdm.ReserveUnknownError):
            wdm._pending_eth_reserve()

    def test_missing_feature_tables_still_zero(self, tmp_path, monkeypatch):
        """Guard against over-correction: the pre-feature carve-out
        still applies to sell/exchange-settlement tables — dropping them
        leaves the healthy core terms summing normally."""
        db = _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE bridge_sell_locks")
        conn.execute("DROP TABLE exchange_settlements")
        conn.commit()
        conn.close()
        assert wdm._pending_eth_reserve() == Decimal("0")

    def test_healthy_reserve_unchanged(self, tmp_path, monkeypatch):
        """All core tables present → reserve computes as before."""
        _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        assert wdm._pending_eth_reserve() == Decimal("0")
