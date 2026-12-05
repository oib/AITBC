"""#3396 pins — concurrent task submits must not mint duplicate escrows.

Two concurrent ``_create_task_escrow`` calls for one ``task_id`` both
passed the check-then-create — ``get_escrow_for_task`` and
``create_escrow`` take the manager lock separately — so two LOCKED rows
landed on the same on-chain escrow and lock hash. The lookup-or-create
now runs under one lock in ``services/task_escrow_submit.py``, and
``init_db`` creates a partial unique index on ``task_escrows(task_id)``
for active statuses as the durable backstop.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from sqlalchemy.exc import IntegrityError  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.models import TaskPayment, TaskSubmission  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.storage.escrow_store import TaskEscrowStore  # noqa: E402

from aitbc.crypto import EscrowEntry, EscrowStatus, PaymentEscrow  # noqa: E402
from aitbc.db import agent_db  # noqa: E402
from aitbc.models import TaskEscrow  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
TASK_ID = "atask_3396_race"
CHAIN_ID = "ait-test-chain"


def _submission(task_id: str, *, amount: int = 100) -> TaskSubmission:
    return TaskSubmission(
        task_data={"task_id": task_id},
        payment=TaskPayment(amount=amount, requester=BUYER, agent=PROVIDER),
    )


@pytest.fixture
def escrow_env(monkeypatch):
    escrow = PaymentEscrow()
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    yield escrow
    monkeypatch.setattr(state, "payment_escrow", None)


def _entry(escrow_id: str, task_id: str, status: EscrowStatus) -> EscrowEntry:
    return EscrowEntry(
        escrow_id=escrow_id,
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester=BUYER,
        agent=PROVIDER,
        amount=100,
        status=status,
        created_at=time.time(),
        expires_at=time.time() + 3600,
    )


class TestConcurrentSubmitSingleEscrow:
    def test_concurrent_same_terms_submits_create_one_row(self, escrow_env, monkeypatch):
        """The reported race: both submits pass 'no escrow' and mint rows.

        ``create_escrow`` is slowed so the second lookup lands before the
        first insert — unfixed, both threads see ``existing=None``.
        """
        real_create = escrow_env.create_escrow

        def slow_create(**kwargs):
            time.sleep(0.05)
            return real_create(**kwargs)

        monkeypatch.setattr(escrow_env, "create_escrow", slow_create)

        results: list = []
        errors: list = []

        def submit():
            try:
                results.append(tasks_router._create_task_escrow(_submission(TASK_ID), TASK_ID, CHAIN_ID))
            # captured for assertion
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=submit) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        assert not errors, errors
        assert len(results) == 2
        # One escrow row — the loser replays the winner's entry.
        assert len({r[0] for r in results}) == 1
        assert len(escrow_env.get_all_escrows()) == 1

    def test_concurrent_different_terms_conflicts_not_duplicates(self, escrow_env, monkeypatch):
        """Under serialization the mismatched-terms submit conflicts (ValueError)
        instead of minting a second active row."""
        real_create = escrow_env.create_escrow

        def slow_create(**kwargs):
            time.sleep(0.05)
            return real_create(**kwargs)

        monkeypatch.setattr(escrow_env, "create_escrow", slow_create)

        outcomes: list = []

        def submit(req):
            try:
                outcomes.append(("ok", tasks_router._create_task_escrow(req, TASK_ID, CHAIN_ID)))
            except ValueError as e:
                outcomes.append(("conflict", str(e)))
            except Exception as e:  # noqa: BLE001
                outcomes.append(("error", e))

        threads = [
            threading.Thread(target=submit, args=(_submission(TASK_ID, amount=100),)),
            threading.Thread(target=submit, args=(_submission(TASK_ID, amount=200),)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        kinds = sorted(k for k, _ in outcomes)
        assert kinds == ["conflict", "ok"], outcomes
        assert len(escrow_env.get_all_escrows()) == 1


class TestActiveTaskUniqueIndex:
    """The durable backstop: init_db creates a partial unique index on
    task_escrows(task_id) for PENDING/LOCKED rows."""

    @pytest.fixture
    def escrow_db(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
        monkeypatch.setattr(agent_db, "_engine", None)
        monkeypatch.setattr(agent_db, "_SessionLocal", None)
        agent_db.init_db()
        yield
        agent_db._engine = None
        agent_db._SessionLocal = None

    def test_second_active_row_same_task_rejected(self, escrow_db):
        store = TaskEscrowStore()
        store.save(_entry("esc-1", "task-idx", EscrowStatus.PENDING))
        with pytest.raises(IntegrityError):
            store.save(_entry("esc-2", "task-idx", EscrowStatus.LOCKED))

    def test_terminal_and_active_rows_may_share_task_id(self, escrow_db):
        store = TaskEscrowStore()
        store.save(_entry("esc-1", "task-idx2", EscrowStatus.RELEASED))
        store.save(_entry("esc-2", "task-idx2", EscrowStatus.PENDING))
        store.save(_entry("esc-3", "task-idx2", EscrowStatus.REFUNDED))

    def test_active_status_transition_still_saves(self, escrow_db):
        """PENDING -> LOCKED on the same row stays inside the index."""
        store = TaskEscrowStore()
        entry = _entry("esc-1", "task-idx3", EscrowStatus.PENDING)
        store.save(entry)
        entry.status = EscrowStatus.LOCKED
        entry.tx_hash_lock = "0x" + "11" * 32
        store.save(entry)
        with agent_db.get_db_session() as session:
            row = session.get(TaskEscrow, "esc-1")
            assert row is not None and row.status == "LOCKED"
