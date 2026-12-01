"""#3322 pins — init_db REAL→NUMERIC migration hazards.

The old migration recreated eth_deposits with only the 9 original columns
(dropping recipient/ait_tx_hash/owner/signed_tx/… to NULL), ran as
autocommitted DDL (a crash orphaned ``_old_eth_deposits``), and the
ALTER ADD COLUMN path raced aitbc-bridge-monitor on duplicate-column.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def _legacy_db(path: Path) -> None:
    """A pre-NUMERIC eth_deposits carrying columns the old rebuild dropped."""
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE eth_deposits (
            id TEXT PRIMARY KEY,
            tx_hash TEXT UNIQUE NOT NULL,
            from_address TEXT NOT NULL,
            amount_eth REAL NOT NULL,
            amount_ait REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            verified_at TIMESTAMP,
            completed_at TIMESTAMP,
            recipient TEXT,
            owner TEXT,
            deposit_address TEXT,
            custom_extra TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO eth_deposits (id, tx_hash, from_address, amount_eth, amount_ait, status,"
        " recipient, owner, deposit_address, custom_extra)"
        " VALUES ('d1', '0xabc', '0xfrom', 1.5, 100.0, 'completed',"
        f" '0x{'d' * 40}', 'wallet', '0x{'e' * 40}', 'keepme')"
    )
    conn.execute(
        """
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            eth_usd_price REAL NOT NULL,
            eth_eur_price REAL NOT NULL,
            exchange_rate_usd REAL NOT NULL,
            exchange_rate_eur REAL NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO price_history (eth_usd_price, eth_eur_price, exchange_rate_usd, exchange_rate_eur)"
        " VALUES (1.0, 0.9, 1.1, 1.0)"
    )
    conn.commit()
    conn.close()


def _init(tmp_path, monkeypatch):
    from wallet_app.bridge import bridge_db

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()
    return db_path


def test_migration_preserves_every_column_and_row(tmp_path, monkeypatch):
    db_path = tmp_path / "bridge.db"
    _legacy_db(db_path)
    _init(tmp_path, monkeypatch)

    conn = sqlite3.connect(str(db_path))
    try:
        cols = {r[1]: r[2].upper() for r in conn.execute("PRAGMA table_info(eth_deposits)")}
        # columns the old 9-column rebuild dropped must still exist
        for c in ("recipient", "ait_tx_hash", "owner", "deposit_address", "custom_extra", "error_message", "signed_tx"):
            assert c in cols, f"{c} lost by migration"
        assert cols["amount_eth"] == "NUMERIC"
        assert cols["amount_ait"] == "NUMERIC"

        row = conn.execute(
            "SELECT recipient, owner, deposit_address, custom_extra, status, amount_eth FROM eth_deposits WHERE id='d1'"
        ).fetchone()
        assert row == ("0x" + "d" * 40, "wallet", "0x" + "e" * 40, "keepme", "completed", 1.5)

        pcols = {r[1]: r[2].upper() for r in conn.execute("PRAGMA table_info(price_history)")}
        assert pcols["eth_usd_price"] == "NUMERIC"

        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "_old_eth_deposits" not in names
        assert "_old_price_history" not in names
    finally:
        conn.close()


def test_tx_hash_unique_survives_rebuild(tmp_path, monkeypatch):
    db_path = tmp_path / "bridge.db"
    _legacy_db(db_path)
    _init(tmp_path, monkeypatch)

    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO eth_deposits (id, tx_hash, from_address, amount_eth, amount_ait)"
                " VALUES ('d2', '0xabc', '0xg', 1, 1)"
            )
    finally:
        conn.close()


class _FailCursor:
    """Cursor proxy that fails the eth_deposits INSERT (mid-migration crash)."""

    def __init__(self, real):
        self._real = real

    def execute(self, sql, *args):
        if sql.lstrip().upper().startswith("INSERT INTO") and "eth_deposits" in sql:
            raise sqlite3.OperationalError("simulated crash")
        return self._real.execute(sql, *args)

    def fetchall(self):
        return self._real.fetchall()

    def fetchone(self):
        return self._real.fetchone()


class _ProxyConn:
    def __init__(self, real):
        self._real = real

    def cursor(self):
        return _FailCursor(self._real.cursor())

    def execute(self, sql, *args):
        return self._real.execute(sql, *args)

    def executemany(self, sql, *args):
        return self._real.executemany(sql, *args)

    def commit(self):
        return self._real.commit()

    def rollback(self):
        return self._real.rollback()


def test_migration_is_atomic_on_crash(tmp_path, monkeypatch):
    """A failure mid-rebuild must roll back — no _old_ orphan, original intact."""
    from wallet_app.bridge import bridge_db

    db_path = tmp_path / "bridge.db"
    _legacy_db(db_path)
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    real = bridge_db._connect_db()
    proxy = _ProxyConn(real)

    with pytest.raises(sqlite3.OperationalError, match="simulated crash"):
        bridge_db._migrate_real_to_numeric(proxy)  # type: ignore[arg-type]
    real.close()

    conn = sqlite3.connect(str(db_path))
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "eth_deposits" in names
        assert "_old_eth_deposits" not in names
        cols = {r[1]: r[2].upper() for r in conn.execute("PRAGMA table_info(eth_deposits)")}
        assert cols["amount_eth"] == "REAL"  # untouched — rolled back
        assert conn.execute("SELECT COUNT(*) FROM eth_deposits").fetchone()[0] == 1
    finally:
        conn.close()


class _RaceCursor:
    """Cursor proxy simulating the monitor's ALTER winning the race."""

    def __init__(self, real, rival_conn):
        self._real = real
        self._rival_conn = rival_conn

    def execute(self, sql, *args):
        if "ALTER TABLE" in sql and "ADD COLUMN" in sql:
            # the other service's init_db commits the same ALTER first
            self._rival_conn.execute(sql, *args)
            self._rival_conn.commit()
            raise sqlite3.OperationalError("duplicate column name")
        return self._real.execute(sql, *args)

    def fetchall(self):
        return self._real.fetchall()

    def fetchone(self):
        return self._real.fetchone()


class _RaceConn:
    def __init__(self, real, rival):
        self._real = real
        self._rival = rival

    def cursor(self):
        return _RaceCursor(self._real.cursor(), self._rival)

    def execute(self, sql, *args):
        return self._real.execute(sql, *args)


def test_add_column_duplicate_race_forgiven(tmp_path):
    """ALTER raising duplicate-column is forgiven when the column now exists."""
    from wallet_app.bridge import bridge_db

    db_path = tmp_path / "r.db"
    setup = sqlite3.connect(str(db_path))
    setup.execute("CREATE TABLE t (id TEXT)")
    setup.commit()
    setup.close()

    real = sqlite3.connect(str(db_path), timeout=30)
    rival = sqlite3.connect(str(db_path), timeout=30)
    race = _RaceConn(real, rival)

    bridge_db._add_column_if_not_exists(race, "t", "owner", "TEXT")  # type: ignore[arg-type]

    cols = {r[1] for r in real.execute("PRAGMA table_info(t)")}
    assert "owner" in cols
    real.close()
    rival.close()


def test_add_column_real_error_reraises(tmp_path):
    """A duplicate-column error with the column still missing must raise."""
    from wallet_app.bridge import bridge_db

    db_path = tmp_path / "r2.db"
    setup = sqlite3.connect(str(db_path))
    setup.execute("CREATE TABLE t (id TEXT)")
    setup.commit()
    setup.close()

    real = sqlite3.connect(str(db_path), timeout=30)

    class _LockedCursor(_RaceCursor):
        def execute(self, sql, *args):
            if "ALTER TABLE" in sql:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args)

    class _LockedConn(_RaceConn):
        def cursor(self):
            return _LockedCursor(self._real.cursor(), self._rival)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        bridge_db._add_column_if_not_exists(_LockedConn(real, None), "t", "owner", "TEXT")  # type: ignore[arg-type]
    real.close()
