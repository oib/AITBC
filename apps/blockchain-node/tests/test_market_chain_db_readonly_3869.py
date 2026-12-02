"""#3869 pins: the market listing readers open chain.db read-only.

``market_listings`` and ``_get_onchain_listing`` are pure SELECT paths but
used to open chain.db read-write with no ``query_only`` guard — a stray
write (or WAL side-file creation) could touch the consensus store. They now
go through ``_connect_chain_db_readonly``: ``mode=ro`` URI plus
``PRAGMA query_only=ON``, with a query_only-guarded rw fallback for WAL
stores whose ``-shm`` is gone (same pattern as the explorer's
``chain_db_connect``).
"""

from __future__ import annotations

import sqlite3

import pytest

from aitbc_chain.rpc import market as market_mod


def _make_db(path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    finally:
        conn.close()


def test_readonly_connection_sets_query_only_and_rejects_writes(tmp_path):
    path = tmp_path / "chain.db"
    _make_db(path)

    conn = market_mod._connect_chain_db_readonly(path)
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO t VALUES (1)")
        # Reads still work.
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    finally:
        conn.close()


def test_readonly_connection_prefers_mode_ro_uri(tmp_path, monkeypatch):
    path = tmp_path / "chain.db"
    _make_db(path)

    calls: list[tuple[tuple, dict]] = []
    real_connect = sqlite3.connect

    def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy)
    conn = market_mod._connect_chain_db_readonly(path)
    try:
        assert calls, "no sqlite3.connect call recorded"
        first_args, first_kwargs = calls[0]
        assert first_kwargs.get("uri") is True
        assert "mode=ro" in first_args[0]
        assert first_kwargs.get("timeout") == 60.0
    finally:
        conn.close()
