"""MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): wallet sqlite sites carry the
#3869 recipe — ``journal_mode=WAL``, ``synchronous=NORMAL``,
``busy_timeout=30000``.

The keystore holds encrypted private keys and sees concurrent readers;
the ledger mock shares files with live writers. Both previously opened
sqlite with the rollback journal and ~5s default busy wait.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def _pragma(conn: sqlite3.Connection, name: str):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def _assert_recipe(conn: sqlite3.Connection) -> None:
    assert _pragma(conn, "journal_mode").lower() == "wal"
    assert _pragma(conn, "synchronous") == 1  # NORMAL
    assert _pragma(conn, "busy_timeout") == 30000


def test_persistent_keystore_connect_sets_pragmas(tmp_path: Path, monkeypatch) -> None:
    from wallet_app.keystore.persistent_service import PersistentKeystoreService

    # db_path must sit under an allowlisted root — the service allowlists
    # CWD, so chdir into tmp_path first (same trick as the keystore pins).
    monkeypatch.chdir(tmp_path)
    svc = PersistentKeystoreService(db_path=tmp_path / "keystore.db")
    conn = svc._connect()  # noqa: SLF001
    try:
        _assert_recipe(conn)
    finally:
        conn.close()


def test_ledger_mock_adapter_connect_sets_pragmas(tmp_path: Path) -> None:
    from wallet_app.ledger_mock.sqlite_adapter import SQLiteLedgerAdapter

    adapter = SQLiteLedgerAdapter(tmp_path / "ledger.db")
    conn = adapter._connect()  # noqa: SLF001
    try:
        _assert_recipe(conn)
    finally:
        conn.close()
