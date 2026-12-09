"""#4515: the operation ledger must not leak sqlite connections.

``with sqlite3.connect(...) as conn`` is a transaction context — commit or
rollback on exit, but never close — and the objects land in reference
cycles that only the cyclic GC reaps (WAL mode pins three fds per
connection: db + wal + shm). Under production timing the cyclic GC does
not keep up: every inspection/reconcile/purge call leaked one connection
and the wallet's 300s reconcile loop grew the process by ~6 fds per cycle
toward the 1024 soft limit (91 duplicate fds to wallet_operations.db after
6.5h on node0).

GC timing is nondeterministic, so these pins do not measure fds: they hold
a strong reference to every connection the ledger opens (denying the GC
any rescue) and then assert each one is CLOSED. A connection that depends
on garbage collection for its close is the leak — deterministically.
"""

from __future__ import annotations

import sqlite3

import pytest

import aitbc.operations as ops
from aitbc.operations import OperationLedger


@pytest.fixture
def conn_registry(tmp_path, monkeypatch):
    """Record every sqlite connection OperationLedger opens, strongly held."""
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(ops.sqlite3, "connect", recording_connect)
    ledger = OperationLedger(tmp_path / "operations.db", service="svc", lease_seconds=60)
    return ledger, opened


def _assert_all_closed(opened: list[sqlite3.Connection]) -> None:
    assert opened, "the ledger never opened a connection — pin harness broken"
    still_open = []
    for conn in opened:
        try:
            conn.execute("SELECT 1")
            still_open.append(conn)
        except sqlite3.ProgrammingError:
            pass  # closed — correct
    assert not still_open, f"{len(still_open)}/{len(opened)} connections never closed"


class TestConnectionLifetime:
    def test_reconcile_closes_its_connection(self, conn_registry):
        ledger, opened = conn_registry
        ledger.reconcile()
        _assert_all_closed(opened)

    def test_purge_closes_its_connection(self, conn_registry):
        ledger, opened = conn_registry
        ledger.purge()
        _assert_all_closed(opened)

    def test_get_and_list_close_their_connections(self, conn_registry):
        ledger, opened = conn_registry
        ledger.begin("k1", "op", "h1")
        ledger.get("k1")
        ledger.list_uncertain()
        _assert_all_closed(opened)

    def test_resolve_closes_its_connection(self, conn_registry):
        ledger, opened = conn_registry
        ledger.begin("k2", "op", "h2")
        ledger.resolve("k2")
        _assert_all_closed(opened)

    def test_begin_complete_fail_close_their_connections(self, conn_registry):
        ledger, opened = conn_registry
        ledger.begin("k3", "op", "h3")
        ledger.complete("k3", 1, {"ok": True}, response_status=200)
        ledger.begin("k4", "op", "h4")
        ledger.fail("k4", 1, "boom")
        _assert_all_closed(opened)

    def test_rows_still_commit_through_the_closing_wrapper(self, conn_registry):
        # the fix wraps the transaction context, it must not change semantics:
        # writes still land durably.
        ledger, _opened = conn_registry
        ledger.begin("k5", "op", "h5")
        ledger.complete("k5", 1, {"ok": True}, response_status=200)
        op = ledger.get("k5")
        assert op is not None and op.state == "completed"
        assert ledger.reconcile() == {"expired_to_failed": 0, "expired_to_uncertain": 0}
        assert ledger.purge() >= 0  # ran to completion without raising
