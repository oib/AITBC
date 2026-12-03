"""Test-only sqlite durability bypass for disk-backed basetemp (#3922).

#3912 moved pytest's basetemp onto real disk (btrfs on the fleet's storage
nodes) to escape the tmpfs OOM trap. The cost: every throwaway sqlite DB a
test creates now pays btrfs transaction commits + fsync per write, and
sqlite-heavy suites blew the 60s pytest-timeout. These databases are
throwaway — durability is not under test — so connections get
``synchronous=OFF`` + ``journal_mode=MEMORY``.

Two install points share this module:

* the repo-root ``conftest.py`` wraps the sqlite connect entry points
  in-process. That is *two* of them: ``sqlite3.connect`` (raw users and
  aiosqlite, which calls it in its worker thread) and ``sqlite3.dbapi2``'s
  ``connect`` — SQLAlchemy's pysqlite dialect resolves the DBAPI through
  ``from sqlite3 import dbapi2``, whose ``connect`` is bound straight from
  the C ``_sqlite3`` module and would otherwise bypass the patch;
* alembic ``env.py`` files call :func:`install_connect_wrapper` when
  ``AITBC_TEST_SQLITE_NOSYNC`` is set, covering the ``python -m alembic``
  subprocesses tests shell out to (they inherit the env var but not the
  in-process patch).

Applications that set their own pragmas (``journal_mode=WAL``,
``synchronous=NORMAL``) do so after connect and keep winning — the pins
that assert those values are unaffected. Tests asserting sqlite *defaults*
would see the bypass; none exist (audit for #3922).
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from types import ModuleType

NOSYNC_ENV = "AITBC_TEST_SQLITE_NOSYNC"
_WRAPPED_ATTR = "_aitbc_nosync_wrapped"


def nosync_enabled() -> bool:
    """True when the test suite asked for the durability bypass."""
    return os.environ.get(NOSYNC_ENV, "").lower() in {"1", "true", "yes", "on"}


def apply_test_pragmas(dbapi_connection: object) -> None:
    """Apply synchronous=OFF + journal_mode=MEMORY to a raw sqlite3 connection.

    ``journal_mode`` changes need a momentary exclusive lock, so a pooled or
    concurrently-opening second connection can see ``database is locked`` —
    skip it there; ``synchronous=OFF`` (the fsync bypass that actually fixes
    the timeouts) applies unconditionally.
    """
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA synchronous=OFF")
    try:
        cursor.execute("PRAGMA journal_mode=MEMORY")
    except sqlite3.OperationalError:
        pass
    cursor.close()


def _wrap_module_connect(module: ModuleType) -> None:
    connect = module.connect
    if getattr(connect, _WRAPPED_ATTR, False):
        return
    original: Callable[..., sqlite3.Connection] = connect

    def _connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original(*args, **kwargs)
        if nosync_enabled():
            apply_test_pragmas(conn)
        return conn

    setattr(_connect, _WRAPPED_ATTR, True)
    module.connect = _connect  # type: ignore[attr-defined]


def install_connect_wrapper() -> None:
    """Wrap the sqlite connect entry points once, idempotently.

    Safe to call from the root conftest and again from an alembic
    ``env.py`` running inside the same interpreter. The flag is re-checked
    per connect, so a test can ``monkeypatch.delenv`` the var to opt a
    specific connection back into durable semantics.
    """
    _wrap_module_connect(sqlite3)
    try:
        from sqlite3 import dbapi2
    except ImportError:  # pragma: no cover - dbapi2 exists on every supported CPython
        return
    _wrap_module_connect(dbapi2)
