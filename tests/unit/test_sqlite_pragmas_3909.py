"""MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): every sqlite connect site carries
the #3869 recipe — ``journal_mode=WAL``, ``synchronous=NORMAL``,
``busy_timeout=30000``.

#3869 fixed the chain DB and the agent DB; this row swept the residual
sites the audit found still opening sqlite with the rollback journal and
pysqlite's ~5s default busy wait. Sites whose apps need conftest env
isolization (wallet, ops-signer) carry their pins in the app test dirs;
this file covers the import-clean sites.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def _pragma(conn: sqlite3.Connection, name: str):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def _assert_recipe(conn: sqlite3.Connection) -> None:
    assert _pragma(conn, "journal_mode").lower() == "wal"
    assert _pragma(conn, "synchronous") == 1  # NORMAL
    assert _pragma(conn, "busy_timeout") == 30000


class TestOperationsLedger:
    def test_connect_sets_pragmas(self, tmp_path: Path) -> None:
        from aitbc.operations import OperationLedger

        ledger = OperationLedger(tmp_path / "ops.db", service="pin")
        conn = ledger._connect()  # noqa: SLF001
        try:
            _assert_recipe(conn)
        finally:
            conn.close()


class TestEdgeStorageEngine:
    async def test_pooled_connections_get_pragmas(self) -> None:
        pytest.importorskip("aiosqlite")
        from aitbc_edge import storage

        if storage.engine.dialect.name != "sqlite":
            pytest.skip("edge engine is not sqlite in this environment")
        async with storage.engine.connect() as conn:
            assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar().lower() == "wal"
            assert (await conn.exec_driver_sql("PRAGMA synchronous")).scalar() == 1
            assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar() == 30000


class TestMessageStorage:
    async def test_sqlite_fallback_sets_pragmas(self, tmp_path: Path) -> None:
        pytest.importorskip("aiosqlite")
        from agent_app.storage.message_storage import MessageStorage

        store = MessageStorage(
            redis_url="redis://127.0.0.1:1/0",  # unreachable — exercises sqlite fallback
            database_url=f"sqlite:///{tmp_path / 'messages.db'}",
        )
        await store.start()
        try:
            assert store.sqlite_conn is not None
            for pragma, expected in (
                ("journal_mode", "wal"),
                ("synchronous", 1),
                ("busy_timeout", 30000),
            ):
                row = await store.sqlite_conn.execute(f"PRAGMA {pragma}")
                value = (await row.fetchone())[0]
                assert str(value).lower() == str(expected).lower()
        finally:
            if store.sqlite_conn is not None:
                await store.sqlite_conn.close()
