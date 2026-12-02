"""Durable store for agent-coordinator distributed-consensus state.

Persists ``DistributedConsensus`` nodes, open proposals (with cast votes),
finalized-proposal history, and the selected algorithm to the shared agent
SQLite database (``aitbc.db`` — same machinery ``TaskEscrowStore`` and the
coin-request ledger use) so consensus state survives coordinator restarts
(#2164).

``DistributedConsensus`` keeps the rows hot in memory as a write-through
cache and reloads them via :meth:`ConsensusStore.load_all` at startup.
Table creation is deferred to the first call (:meth:`_ensure`) so importing
the module — which happens at app import time via the consensus router —
never touches the database.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from aitbc.aitbc_logging import get_logger
from aitbc.db import get_db_session, init_db
from aitbc.models import (
    ConsensusHistoryRecord,
    ConsensusMetaRecord,
    ConsensusNodeRecord,
    ConsensusProposalRecord,
)

if TYPE_CHECKING:
    from ..consensus.distributed_consensus import ConsensusNode, ConsensusProposal

logger = get_logger(__name__)

_ALGORITHM_KEY = "current_algorithm"

# #3829 (MEM-AGENTCOORD-HISTORY-1): finalized-proposal history is a bounded
# recent window, not an ever-growing log. Each record carries
# ``proposal_data`` + the full ``votes`` dict (KBs each); unbounded append +
# full-table hydration + a per-node statistics scan made memory, restart
# RSS, and DB size grow monotonically. ``load_all`` hydrates only the
# newest ``CONSENSUS_HISTORY_WINDOW`` rows, ``append_history`` trims the
# table to the same bound, and ``purge_history`` (wired into the hourly
# ``expire_old_requests`` retention pass) trims rows written before the
# bound existed. ``DistributedConsensus.consensus_history`` mirrors this
# window, so ``get_consensus_statistics`` is computed over the retained
# window — its field names are unchanged.
CONSENSUS_HISTORY_WINDOW = 1000


def _trim_history_to_window(session: Any, keep: int) -> int:
    """Delete all but the newest ``keep`` ``consensus_history`` rows.

    The boundary is the ``keep``-th newest row id; everything older is
    deleted. Returns the number of rows deleted (0 when the table already
    fits inside the window).
    """
    boundary = (
        session.query(ConsensusHistoryRecord.id).order_by(ConsensusHistoryRecord.id.desc()).offset(keep - 1).limit(1).scalar()
    )
    if boundary is None:
        return 0
    return int(
        session.query(ConsensusHistoryRecord).filter(ConsensusHistoryRecord.id < boundary).delete(synchronize_session=False)
    )


class ConsensusStore:
    """SQLite-backed persistence for ``DistributedConsensus`` state."""

    def __init__(self) -> None:
        # init_db/create_all is deferred to first use — see module docstring.
        self._ensured = False

    def _ensure(self) -> None:
        """Create the shared tables once, lazily, on first DB access."""
        if not self._ensured:
            init_db()
            self._ensured = True

    def load_all(self) -> dict[str, Any]:
        """Return persisted consensus state as plain dicts for hydration.

        Shape::

            {
                "nodes":     [{node_id, endpoint, last_seen, reputation_score,
                               voting_power, is_active}],
                "proposals": [{proposal_id, proposer_id, proposal_data,
                               timestamp, deadline, required_votes,
                               current_votes, status}],
                "history":   [<consensus_history record dicts, append order,
                               newest CONSENSUS_HISTORY_WINDOW rows only>],
                "algorithm": <current_algorithm string or None>,
            }

        ``last_seen``/``timestamp``/``deadline`` are Unix epoch floats;
        ``proposal_data``/``current_votes``/history ``record`` are decoded
        JSON. Only *open* proposals are stored — finalized proposals are
        deleted on cleanup and live on as history rows.
        """
        self._ensure()
        with get_db_session() as session:
            nodes = [
                {
                    "node_id": node_row.node_id,
                    "endpoint": node_row.endpoint,
                    "last_seen": node_row.last_seen,
                    "reputation_score": node_row.reputation_score,
                    "voting_power": node_row.voting_power,
                    "is_active": node_row.is_active,
                }
                for node_row in session.query(ConsensusNodeRecord).all()
            ]
            proposals = []
            for proposal_row in session.query(ConsensusProposalRecord).all():
                try:
                    proposal_data = json.loads(proposal_row.proposal_data or "{}")
                except (TypeError, ValueError):
                    logger.warning("Unreadable proposal_data on %s", proposal_row.proposal_id)
                    proposal_data = {}
                try:
                    current_votes = json.loads(proposal_row.current_votes or "{}")
                except (TypeError, ValueError):
                    logger.warning("Unreadable current_votes on %s", proposal_row.proposal_id)
                    current_votes = {}
                proposals.append(
                    {
                        "proposal_id": proposal_row.proposal_id,
                        "proposer_id": proposal_row.proposer_id,
                        "proposal_data": proposal_data,
                        "timestamp": proposal_row.timestamp,
                        "deadline": proposal_row.deadline,
                        "required_votes": proposal_row.required_votes,
                        "current_votes": current_votes,
                        "status": proposal_row.status,
                    }
                )
            # #3829: hydrate only the newest window — the table is append-
            # ordered by autoincrement id, so DESC + LIMIT + reverse keeps
            # append order while bounding restart RSS.
            history = []
            history_rows = (
                session.query(ConsensusHistoryRecord)
                .order_by(ConsensusHistoryRecord.id.desc())
                .limit(CONSENSUS_HISTORY_WINDOW)
                .all()
            )
            history_rows.reverse()
            for history_row in history_rows:
                try:
                    history.append(json.loads(history_row.record))
                except (TypeError, ValueError):
                    logger.warning("Unreadable consensus history record %s", history_row.id)
            algorithm_row = session.get(ConsensusMetaRecord, _ALGORITHM_KEY)
        return {
            "nodes": nodes,
            "proposals": proposals,
            "history": history,
            "algorithm": algorithm_row.value if algorithm_row is not None else None,
        }

    def upsert_node(self, node: ConsensusNode) -> None:
        """Insert or update the durable row for ``node``."""
        self._ensure()
        with get_db_session() as session:
            row = session.get(ConsensusNodeRecord, node.node_id)
            if row is None:
                row = ConsensusNodeRecord()
                row.node_id = node.node_id
                session.add(row)
            row.endpoint = node.endpoint
            row.last_seen = node.last_seen.timestamp()
            row.reputation_score = node.reputation_score
            row.voting_power = node.voting_power
            row.is_active = node.is_active

    def upsert_proposal(self, proposal: ConsensusProposal) -> None:
        """Insert or update the durable row for ``proposal`` (votes included)."""
        self._ensure()
        with get_db_session() as session:
            row = session.get(ConsensusProposalRecord, proposal.proposal_id)
            if row is None:
                row = ConsensusProposalRecord()
                row.proposal_id = proposal.proposal_id
                session.add(row)
            row.proposer_id = proposal.proposer_id
            row.proposal_data = json.dumps(proposal.proposal_data)
            row.timestamp = proposal.timestamp.timestamp()
            row.deadline = proposal.deadline.timestamp()
            row.required_votes = proposal.required_votes
            row.current_votes = json.dumps(proposal.current_votes)
            row.status = proposal.status

    def delete_proposal(self, proposal_id: str) -> None:
        """Remove the durable row for a finalized/cleaned-up proposal."""
        self._ensure()
        with get_db_session() as session:
            row = session.get(ConsensusProposalRecord, proposal_id)
            if row is not None:
                session.delete(row)

    def append_history(self, record: dict[str, Any]) -> None:
        """Append a finalized-proposal record and trim to the window (#3829).

        The trim runs in the same session/transaction as the insert, so the
        table never exceeds ``CONSENSUS_HISTORY_WINDOW`` rows between calls.
        """
        self._ensure()
        with get_db_session() as session:
            history_row = ConsensusHistoryRecord()
            history_row.proposal_id = str(record.get("proposal_id", ""))
            history_row.record = json.dumps(record)
            session.add(history_row)
            # autoflush is off — flush so the new row's id is visible to the
            # boundary query, otherwise the trim deletes one row too many.
            session.flush()
            _trim_history_to_window(session, CONSENSUS_HISTORY_WINDOW)

    def purge_history(self, keep: int | None = None) -> int:
        """Delete all but the newest ``keep`` history rows; return the count.

        ``keep`` defaults to ``CONSENSUS_HISTORY_WINDOW``. Wired into the
        hourly ``expire_old_requests`` retention pass so rows written before
        the bound existed are trimmed without waiting for the next append.
        """
        window = max(1, CONSENSUS_HISTORY_WINDOW if keep is None else keep)
        self._ensure()
        with get_db_session() as session:
            deleted = _trim_history_to_window(session, window)
        if deleted:
            logger.info("Purged %s consensus history rows beyond the %s-record window", deleted, window)
        return deleted

    def set_algorithm(self, algorithm: str) -> None:
        """Persist the selected consensus algorithm."""
        self._ensure()
        with get_db_session() as session:
            row = session.get(ConsensusMetaRecord, _ALGORITHM_KEY)
            if row is None:
                row = ConsensusMetaRecord()
                row.key = _ALGORITHM_KEY
                session.add(row)
            row.value = algorithm
