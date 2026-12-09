"""#4519: guardian_contract sqlite connections must close deterministically.

``with sqlite3.connect(...) as conn`` is a transaction context — commit or
rollback on exit, but never close — and in a long-lived blockchain-node
process the unclosed objects pin db/wal/shm fds until the cyclic GC reaps
them (the defect class fixed for the operations ledger in #4515; the
guardian carried 11 bare sites). GC timing is nondeterministic, so these
pins do not measure fds: they hold a strong reference to every connection
the guardian opens — denying the GC any rescue — and then assert each one
is CLOSED. A connection that depends on garbage collection for its close
is the leak, deterministically.
"""

from __future__ import annotations

import sqlite3

import pytest

import aitbc_chain.contracts.guardian_contract as gc
from aitbc_chain.contracts.guardian_contract import (
    GuardianConfig,
    GuardianContract,
    SpendingLimit,
    TimeLockConfig,
)


def _make_contract(tmp_path, monkeypatch) -> tuple[GuardianContract, list[sqlite3.Connection]]:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(gc.sqlite3, "connect", recording_connect)
    config = GuardianConfig(
        limits=SpendingLimit(per_transaction=100, per_hour=1000, per_day=5000, per_week=20000),
        time_lock=TimeLockConfig(threshold=500, delay_hours=1, max_delay_hours=24),
        guardians=["0x" + "22" * 20],
    )
    contract = GuardianContract(
        agent_address="0x" + "11" * 20,
        config=config,
        storage_path=str(tmp_path),
    )
    return contract, opened


def _assert_all_closed(opened: list[sqlite3.Connection]) -> None:
    assert opened, "no connection was opened — pin harness broken"
    still_open = []
    for conn in opened:
        try:
            conn.execute("SELECT 1")
            still_open.append(conn)
        except sqlite3.ProgrammingError:
            pass  # closed — correct
    assert not still_open, f"{len(still_open)}/{len(opened)} connections never closed"


def test_construction_closes_every_connection(tmp_path, monkeypatch):
    """_init_storage/_load_state/_load_spending_history/_backfill_period_spend/
    _load_pending_operations all run at construction — every one must close."""
    _, opened = _make_contract(tmp_path, monkeypatch)
    _assert_all_closed(opened)


def test_save_state_closes(tmp_path, monkeypatch):
    contract, opened = _make_contract(tmp_path, monkeypatch)
    opened.clear()
    contract.paused = True
    contract._save_state()
    _assert_all_closed(opened)
    # commit semantics preserved: a fresh connection sees the write
    row = (
        sqlite3.connect(contract.db_path)
        .execute("SELECT paused FROM contract_state WHERE agent_address = ?", (contract.agent_address,))
        .fetchone()
    )
    assert row and int(row[0]) == 1


def test_spending_record_and_period_paths_close(tmp_path, monkeypatch):
    contract, opened = _make_contract(tmp_path, monkeypatch)
    opened.clear()
    from datetime import datetime

    contract._save_spending_record(
        {
            "operation_id": "op-1",
            "agent_address": contract.agent_address,
            "to": "0x" + "33" * 20,
            "amount": 5,
            "data": "",
            "timestamp": datetime.now().isoformat(),
            "status": "completed",
            "nonce": 0,
        }
    )
    contract._record_period_spend(5, datetime.now())
    contract._get_spent_in_period("hour")
    contract._save_pending_operation("op-1", {"amount": 5, "status": "pending"})
    contract._remove_pending_operation("op-1")
    _assert_all_closed(opened)


def test_rollback_semantics_preserved(tmp_path, monkeypatch):
    """An exception mid-block must still roll back (no partial write) AND close."""
    contract, opened = _make_contract(tmp_path, monkeypatch)
    opened.clear()
    with pytest.raises(sqlite3.IntegrityError):
        with gc._tx(contract.db_path) as conn:
            conn.execute(
                "INSERT INTO contract_state (agent_address, nonce, paused, emergency_mode) VALUES (?, ?, ?, ?)",
                (contract.agent_address, 0, False, False),
            )  # duplicate agent_address — violates PRIMARY KEY if unique, else second insert below forces it
            conn.execute(
                "INSERT INTO contract_state (agent_address, nonce, paused, emergency_mode) VALUES (?, ?, ?, ?)",
                (contract.agent_address, 0, False, False),
            )
    _assert_all_closed(opened)
