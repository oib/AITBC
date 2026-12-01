"""#3324 pins — get_deposit_by_tx_hash must not full-scan eth_deposits.

The lookup is WHERE lower(tx_hash) IN (?, ?) which cannot use the
tx_hash UNIQUE index; an expression index on LOWER(tx_hash) puts it back
on an index SEARCH.
"""

from __future__ import annotations

import sqlite3


def _db_conn(tmp_path, monkeypatch) -> sqlite3.Connection:
    from wallet_app.bridge import bridge_db

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()
    return sqlite3.connect(str(db_path))


def test_tx_hash_lower_index_exists(tmp_path, monkeypatch):
    conn = _db_conn(tmp_path, monkeypatch)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_eth_deposits_tx_hash_lower" in names
    finally:
        conn.close()


def test_lookup_uses_index_not_scan(tmp_path, monkeypatch):
    conn = _db_conn(tmp_path, monkeypatch)
    try:
        plan = "\n".join(
            r[-1]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, "
                "created_at, verified_at, completed_at, recipient, ait_tx_hash FROM eth_deposits "
                "WHERE lower(tx_hash) IN (?, ?)",
                ("0x" + "a" * 64, "0x" + "b" * 64),
            )
        )
        assert "idx_eth_deposits_tx_hash_lower" in plan
        assert "SCAN eth_deposits" not in plan
    finally:
        conn.close()


def test_lookup_still_matches_case_variants(tmp_path, monkeypatch):
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_db_deposits as deposits

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    tx = "0x" + "AB" * 32
    deposits.insert_deposit(tx, "0xfrom", 1, 100, recipient="0x" + "d" * 40)

    # stored canonical (lowercase); a mixed-case lookup must still hit
    assert deposits.get_deposit_by_tx_hash(tx.upper().replace("0X", "0x"))["tx_hash"].lower() == tx.lower()
