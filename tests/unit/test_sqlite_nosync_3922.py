"""#3922 pin: the repo-wide sqlite test bypass reaches every connect path.

#3912 moved basetemp onto disk-backed filesystems, where per-test sqlite
fsyncs blew the pytest-timeout. coordinator-api got pragma bypasses in its
own conftest; this row generalized it: the root conftest sets
``AITBC_TEST_SQLITE_NOSYNC`` and wraps ``sqlite3.connect`` — covering raw
sqlite3, SQLAlchemy pysqlite and aiosqlite in-process — while alembic
``env.py`` files honor the inherited flag for ``python -m alembic``
subprocesses.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aitbc.testing.sqlite_nosync import NOSYNC_ENV, install_connect_wrapper, nosync_enabled


@pytest.fixture(autouse=True)
def _wrapper_installed():
    install_connect_wrapper()
    yield


def _pragma(conn: sqlite3.Connection, name: str):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def test_flag_is_set_by_the_suite() -> None:
    # The root conftest setdefaults it for every pytest run; tests that need
    # durable semantics delenv per-connection (the flag is checked at
    # connect time, not install time).
    assert nosync_enabled()


def test_connect_gets_nosync_pragmas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NOSYNC_ENV, "1")
    conn = sqlite3.connect(tmp_path / "t.db")
    try:
        assert _pragma(conn, "synchronous") == 0  # OFF
        assert _pragma(conn, "journal_mode").lower() == "memory"
    finally:
        conn.close()


def test_flag_unset_restores_durable_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NOSYNC_ENV, raising=False)
    conn = sqlite3.connect(tmp_path / "t.db")
    try:
        assert _pragma(conn, "synchronous") == 2  # FULL
        assert _pragma(conn, "journal_mode").lower() == "delete"
    finally:
        conn.close()


def test_app_pragmas_still_win(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Connect-time bypass is a default, not a lock — code setting WAL/NORMAL
    after connect (the #3869 recipe) keeps its values, so the pragma pins
    in apps/*/tests still measure the app's own behavior."""
    monkeypatch.setenv(NOSYNC_ENV, "1")
    conn = sqlite3.connect(tmp_path / "t.db")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        assert _pragma(conn, "journal_mode").lower() == "wal"
        assert _pragma(conn, "synchronous") == 1
    finally:
        conn.close()


def test_sqlalchemy_engine_connections_get_pragmas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pysqlite calls ``sqlite3.connect`` at connect time — the wrapper must
    reach engine pools too, not just raw sqlite3 users."""
    sqlalchemy = pytest.importorskip("sqlalchemy")
    monkeypatch.setenv(NOSYNC_ENV, "1")
    engine = sqlalchemy.create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar() == 0
            assert str(conn.exec_driver_sql("PRAGMA journal_mode").scalar()).lower() == "memory"
    finally:
        engine.dispose()


def test_dbapi2_connect_also_wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLAlchemy's pysqlite dialect resolves the DBAPI via
    ``from sqlite3 import dbapi2`` — a module whose ``connect`` is bound
    from the C ``_sqlite3`` module, separate from ``sqlite3.connect``.
    Patching only the public entry point leaves every engine unbypassed."""
    dbapi2 = pytest.importorskip("sqlite3.dbapi2")
    monkeypatch.setenv(NOSYNC_ENV, "1")
    conn = dbapi2.connect(tmp_path / "d.db")
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 0
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "memory"
    finally:
        conn.close()


def test_install_is_idempotent() -> None:
    import sqlite3 as sq

    first = sq.connect
    install_connect_wrapper()
    install_connect_wrapper()
    assert sq.connect is first
