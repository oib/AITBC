"""MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): ops-signer spend ledger carries
the WAL + synchronous=NORMAL half of the #3869 recipe.

``busy_timeout`` is deliberately 10000 here — the admit-lock protocol
tunes it per-attempt (#3499) — so this pin locks only the journal-mode
half that was missing.
"""

from __future__ import annotations

from pathlib import Path


def test_daily_ledger_connect_sets_wal_and_synchronous(tmp_path: Path) -> None:
    from aitbc_ops_signer.ledger import DailyLedger

    ledger = DailyLedger(tmp_path / "spend_ledger.db")
    conn = ledger._connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        conn.close()
