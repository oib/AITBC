"""#4497 respin pins: persistent bridge-db connections kill WAL/shm churn.

The validator's post-deploy falsification of the first fix: even with no-op
write elimination, the wallet still wrote ~2.8MB/60s because every helper
call opened and closed a fresh sqlite connection — and in WAL mode the
close of the last connection attempts a checkpoint while every open
rebuilds wal-index shm state. These tests pin the connection-persistence
contract that removes the churn.
"""

from __future__ import annotations

import threading

import pytest
from wallet_app.bridge import bridge_db


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db = str(tmp_path / "bridge.db")
    monkeypatch.setattr(bridge_db, "DB_PATH", db)
    # drop any cached connection keyed at a previous path for hygiene
    yield db


def test_repeated_connect_returns_same_underlying_connection(isolated_db):
    first = bridge_db._connect_db()
    second = bridge_db._connect_db()
    assert first is second  # the cache itself, not just equality


def test_close_is_noop_and_connection_stays_usable(isolated_db):
    conn = bridge_db._connect_db()
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()  # must NOT close — persistence is the whole point
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    assert conn.execute("SELECT x FROM t").fetchone() == (1,)


def test_context_manager_delegates_transaction(isolated_db):
    conn = bridge_db._connect_db()
    conn.execute("CREATE TABLE t2 (x INTEGER)")
    conn.commit()
    with conn:
        conn.execute("INSERT INTO t2 VALUES (5)")
    assert conn.execute("SELECT x FROM t2").fetchone() == (5,)


def test_thread_isolation(isolated_db):
    main_conn = bridge_db._connect_db()
    seen = []

    def worker():
        seen.append(bridge_db._connect_db())

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert seen and seen[0] is not main_conn


def test_explicit_paths_are_keyed_independently(isolated_db, tmp_path):
    a = bridge_db._connect_db(str(tmp_path / "a.db"))
    b = bridge_db._connect_db(str(tmp_path / "b.db"))
    assert a is not b
    assert bridge_db._connect_db(str(tmp_path / "a.db")) is a


def test_close_rolls_back_uncommitted_remnant(isolated_db):
    """close() must reproduce the old implicit rollback: a write never
    committed before close() must not survive into the next user."""
    conn = bridge_db._connect_db()
    conn.execute("CREATE TABLE t3 (x INTEGER)")
    conn.commit()
    conn.execute("INSERT INTO t3 VALUES (9)")
    # no commit — simulate a helper raising mid-write; close is end-of-use
    conn.close()
    again = bridge_db._connect_db()
    assert again is conn
    assert again.execute("SELECT COUNT(*) FROM t3").fetchone() == (0,)
    # and committed work is unaffected
    with again:
        again.execute("INSERT INTO t3 VALUES (1)")
    assert again.execute("SELECT COUNT(*) FROM t3").fetchone() == (1,)


def test_cache_is_bounded_and_eviction_really_closes(isolated_db, tmp_path):
    """The validator's Errno-24 reproduction: hundreds of throwaway paths
    must not accumulate open descriptors — eviction really closes."""
    conns = []
    for i in range(bridge_db._LRU_CAPACITY + 5):
        conns.append(bridge_db._connect_db(str(tmp_path / f"db{i}.sqlite")))
    cache = bridge_db._thread_local.bridge_conns
    assert len(cache) <= bridge_db._LRU_CAPACITY
    # the oldest connections were evicted and REALLY closed — use raises
    import sqlite3 as _s

    with pytest.raises(_s.ProgrammingError):
        conns[0].execute("SELECT 1")
    # the freshest is alive
    assert conns[-1].execute("SELECT 1").fetchone() == (1,)
