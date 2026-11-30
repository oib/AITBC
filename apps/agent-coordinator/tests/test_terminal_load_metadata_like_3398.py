"""#3398: ``load_terminal`` must exclude rows by the ``settle_probe_confirmed_at``
JSON *key*, not by a substring LIKE over the whole metadata blob.

Unfixed, a terminal row whose metadata merely *contains* that string —
e.g. a buyer-controlled ``payload_ref`` — was hidden from the #3026 settle
sweep after restart, so a dropped settle tx was never demoted.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from aitbc.crypto import EscrowEntry, EscrowStatus  # noqa: E402
from aitbc.db import agent_db  # noqa: E402

from agent_app.storage.escrow_store import TaskEscrowStore  # noqa: E402


@pytest.fixture
def escrow_db(monkeypatch, tmp_path):
    """Same fresh-agent-DB trick as test_escrow_persistence."""
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    yield tmp_path / "agent.db"

    agent_db._engine = None
    agent_db._SessionLocal = None


def _entry(escrow_id: str, metadata: dict | None) -> EscrowEntry:
    return EscrowEntry(
        escrow_id=escrow_id,
        task_id=f"task-{escrow_id}",
        chain_id="test",
        requester="0xBuyer",
        agent="0xAgent",
        amount=100,
        status=EscrowStatus.RELEASED,
        released_at=1.0,
        expires_at=2.0,
        metadata=metadata or {},
    )


def _saved_ids(store: TaskEscrowStore) -> set[str]:
    return {e.escrow_id for e in store.load_terminal(("RELEASED", "REFUNDED", "EXPIRED"))}


def test_metadata_substring_does_not_hide_terminal_row(escrow_db):
    """The audit repro: 'settle_probe_confirmed_at' as a *value* must not
    opt the row out — only the JSON key stamps resolution."""
    store = TaskEscrowStore()
    store.save(_entry("esc-substring", {"payload_ref": "see settle_probe_confirmed_at docs"}))
    assert "esc-substring" in _saved_ids(store)


def test_nested_key_does_not_hide_terminal_row(escrow_db):
    """json_extract is top-level — a nested object carrying the key name
    is not the stamp."""
    store = TaskEscrowStore()
    store.save(_entry("esc-nested", {"outer": {"settle_probe_confirmed_at": 1.0}}))
    assert "esc-nested" in _saved_ids(store)


def test_real_stamp_still_excludes_row(escrow_db):
    """Guard (passes fixed and unfixed): the actual stamp keeps excluding."""
    store = TaskEscrowStore()
    store.save(_entry("esc-stamped", {"settle_probe_confirmed_at": 1234.5}))
    assert "esc-stamped" not in _saved_ids(store)


def test_null_metadata_row_is_returned(escrow_db):
    """Guard: a row with no metadata at all stays in the sweep."""
    store = TaskEscrowStore()
    entry = _entry("esc-bare", {})
    entry.metadata = {}
    store.save(entry)
    # Force a NULL blob the way a metadata-less write would leave it.
    from aitbc.db import get_db_session
    from aitbc.models import TaskEscrow

    with get_db_session() as session:
        row = session.get(TaskEscrow, "esc-bare")
        row.extra_metadata = None
    assert "esc-bare" in _saved_ids(store)
