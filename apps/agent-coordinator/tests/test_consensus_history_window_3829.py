"""#3829 pins — bounded consensus-history window (MEM-AGENTCOORD-HISTORY-1).

``consensus_history`` grew without bound: every finalized proposal appended
a record carrying ``proposal_data`` + the full ``votes`` dict (KBs each),
``ConsensusStore.load_all`` hydrated the ENTIRE table with no LIMIT on
restart, and ``get_consensus_statistics`` iterated the list once per
registered node — O(history × nodes) per call.

The fix keeps a bounded recent window end to end:

- ``DistributedConsensus.consensus_history`` keeps only the newest
  ``CONSENSUS_HISTORY_WINDOW`` records in memory.
- ``ConsensusStore.load_all`` hydrates ``ORDER BY id DESC LIMIT n``
  (reversed back to append order).
- ``ConsensusStore.append_history`` trims the table to the same window in
  the same session, and ``purge_history`` — wired into the hourly
  ``expire_old_requests`` retention pass — trims rows written before the
  bound existed.

``get_consensus_statistics`` is computed over the retained window; its
field names are unchanged.
"""

from __future__ import annotations

import json

import pytest

from aitbc.db import agent_db, get_db_session
from aitbc.models import ConsensusHistoryRecord

from agent_app.consensus import distributed_consensus as dc_module
from agent_app.consensus.distributed_consensus import DistributedConsensus
from agent_app.storage import consensus_store as store_module
from agent_app.storage.consensus_store import ConsensusStore

WINDOW = 4


@pytest.fixture
def consensus_db(monkeypatch, tmp_path):
    """A fresh agent SQLite DB; the engine is a module global, so reset it."""
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "consensus.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()
    yield
    agent_db._engine = None
    agent_db._SessionLocal = None


@pytest.fixture
def small_window(monkeypatch):
    """Shrink both window constants so the pins need a handful of rows."""
    monkeypatch.setattr(dc_module, "CONSENSUS_HISTORY_WINDOW", WINDOW)
    monkeypatch.setattr(store_module, "CONSENSUS_HISTORY_WINDOW", WINDOW)


def _node(node_id: str) -> dict:
    return {"node_id": node_id, "endpoint": f"http://{node_id}:9000"}


def _finalize_one(dc: DistributedConsensus, tag: str) -> str:
    """Create and approve one proposal; returns the proposal_id."""
    proposal_id = dc.create_proposal({"proposer_id": "n1", "content": {"tag": tag}})["proposal_id"]
    assert dc.cast_vote(proposal_id, "n1", True)["status"] == "success"
    return proposal_id


def _insert_history_rows(count: int, prefix: str = "p") -> None:
    """Insert history rows directly, bypassing append_history's trim."""
    with get_db_session() as session:
        for i in range(count):
            session.add(
                ConsensusHistoryRecord(
                    proposal_id=f"{prefix}{i}",
                    record=json.dumps({"proposal_id": f"{prefix}{i}", "approved": True, "votes": {}}),
                )
            )


def _history_proposal_ids() -> list[str]:
    with get_db_session() as session:
        return [row.proposal_id for row in session.query(ConsensusHistoryRecord).order_by(ConsensusHistoryRecord.id)]


def test_finalize_trims_in_memory_history(small_window) -> None:
    """The in-memory list keeps only the newest window of records."""
    dc = DistributedConsensus()
    assert dc.register_node(_node("n1"))["status"] == "success"

    for i in range(WINDOW + 2):
        _finalize_one(dc, f"t{i}")

    assert len(dc.consensus_history) == WINDOW
    # The retained records are the LAST WINDOW finalized proposals.
    assert [r["proposal_data"]["tag"] for r in dc.consensus_history] == [f"t{i}" for i in range(2, WINDOW + 2)]

    # Statistics stay computable over the retained window.
    stats = dc.get_consensus_statistics()
    assert stats["status"] == "success"
    assert stats["total_proposals"] == WINDOW
    assert stats["approved_proposals"] == WINDOW


def test_load_all_limits_history_and_preserves_order(consensus_db, small_window) -> None:
    """Hydration reads only the newest window rows, still in append order."""
    _insert_history_rows(WINDOW + 3)

    state = ConsensusStore().load_all()
    assert len(state["history"]) == WINDOW
    # Rows p3..p(WINDOW+2) survive — the oldest WINDOW+? are dropped — and
    # they come back oldest-first, matching append order.
    assert [r["proposal_id"] for r in state["history"]] == [f"p{i}" for i in range(3, WINDOW + 3)]


def test_append_history_trims_table_to_window(consensus_db, small_window) -> None:
    """Each append keeps the table at the window bound."""
    store = ConsensusStore()
    for i in range(WINDOW + 2):
        store.append_history({"proposal_id": f"a{i}", "approved": True, "votes": {}})

    assert _history_proposal_ids() == [f"a{i}" for i in range(2, WINDOW + 2)]


def test_purge_history_trims_rows_predating_the_bound(consensus_db, small_window) -> None:
    """The retention pass trims rows written before the bound existed."""
    _insert_history_rows(WINDOW + 3)

    deleted = ConsensusStore().purge_history()
    assert deleted == 3
    assert _history_proposal_ids() == [f"p{i}" for i in range(3, WINDOW + 3)]
    # Idempotent: nothing left to purge.
    assert ConsensusStore().purge_history() == 0


def test_restart_hydrates_bounded_window(consensus_db, small_window) -> None:
    """End to end: finalized proposals past the window never rehydrate."""
    first = DistributedConsensus(store=ConsensusStore())
    assert first.register_node(_node("n1"))["status"] == "success"
    for i in range(WINDOW + 1):
        _finalize_one(first, f"r{i}")
    assert len(first.consensus_history) == WINDOW

    second = DistributedConsensus(store=ConsensusStore())
    second.ensure_hydrated()
    assert len(second.consensus_history) == WINDOW
    assert second.consensus_history[0]["proposal_data"]["tag"] == "r1"
    assert second.consensus_history[-1]["proposal_data"]["tag"] == f"r{WINDOW}"

    stats = second.get_consensus_statistics()
    assert stats["status"] == "success"
    assert stats["total_proposals"] == WINDOW
