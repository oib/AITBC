"""#3462 pins: distributed-consensus vote math + honest status.

Defects pinned here (all die on the unfixed module):

- supermajority floored ``int(n * 0.67)`` — 4 nodes required only 2 votes,
  so a 2-2 tie could approve. Now ``ceil(2n/3)``.
- unanimous with zero registered nodes degenerated to ``required_votes=0``
  and auto-approved on creation (0 votes == 0 nodes).
- votes were unweighted — every node counted 1 regardless of
  ``voting_power``. Tallies are now weighted and thresholds are fractions
  of total registered voting weight.
- expired proposals were indistinguishable from rejections in history and
  statistics — history records now carry ``outcome`` and stats report
  ``expired_proposals``.
- the router returned HTTP 200 with ``{"status": "error"}`` bodies for
  business failures — now mapped to 4xx.
- ``/advanced-features/status`` hard-coded distributed_consensus "active"
  — now reports "simulated".
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from agent_app.consensus.distributed_consensus import DistributedConsensus
from agent_app.routers import consensus as consensus_router


def _node(node_id: str, voting_power: float = 1.0) -> dict:
    return {"node_id": node_id, "endpoint": f"http://{node_id}:9000", "voting_power": voting_power}


def _register(dc: DistributedConsensus, *specs: tuple[str, float]) -> None:
    for node_id, power in specs:
        assert dc.register_node(_node(node_id, power))["status"] == "success"


def test_supermajority_four_nodes_tie_cannot_approve() -> None:
    """4 nodes, supermajority: 2 yes + 2 no must not approve (needs 3)."""
    dc = DistributedConsensus()
    _register(dc, ("n1", 1.0), ("n2", 1.0), ("n3", 1.0), ("n4", 1.0))
    assert dc.set_consensus_algorithm("supermajority")["status"] == "success"
    proposal_id = dc.create_proposal({"proposer_id": "n1", "content": {}})["proposal_id"]

    for nid, vote in (("n1", True), ("n2", True), ("n3", False), ("n4", False)):
        dc.cast_vote(proposal_id, nid, vote)

    # Participation is met (4/4 votes) but no side holds 2/3 weight —
    # the proposal stays pending until the deadline expires it.
    assert dc.consensus_history == []


def test_supermajority_four_nodes_two_yes_insufficient() -> None:
    """Unfixed floor made 2 of 4 sufficient; ceil(2n/3) requires 3."""
    dc = DistributedConsensus()
    _register(dc, ("n1", 1.0), ("n2", 1.0), ("n3", 1.0), ("n4", 1.0))
    assert dc.set_consensus_algorithm("supermajority")["status"] == "success"
    proposal_id = dc.create_proposal({"proposer_id": "n1", "content": {}})["proposal_id"]

    dc.cast_vote(proposal_id, "n1", True)
    dc.cast_vote(proposal_id, "n2", True)
    # Participation gate: 2 votes >= 4 * 0.5 — outcome is decided here.
    assert dc.consensus_history == []

    dc.cast_vote(proposal_id, "n3", True)
    assert dc.consensus_history[0]["approved"] is True


def test_unanimous_with_zero_nodes_refused() -> None:
    """Unanimous over an empty node set used to approve on creation."""
    dc = DistributedConsensus()
    assert dc.set_consensus_algorithm("unanimous")["status"] == "success"
    result = dc.create_proposal({"proposer_id": "ghost", "content": {}})
    assert result["status"] == "error"
    assert dc.consensus_history == []
    assert dc.proposals == {}


def test_weighted_vote_heavy_node_decides_majority() -> None:
    """voting_power must weigh tallies: weight-3 yes beats weight-1 total."""
    dc = DistributedConsensus()
    _register(dc, ("heavy", 3.0), ("light", 1.0))
    proposal_id = dc.create_proposal({"proposer_id": "heavy", "content": {}})["proposal_id"]

    # One yes vote from the weight-3 node: 3 > (3+1)/2 → majority reached.
    dc.cast_vote(proposal_id, "heavy", True)
    assert dc.consensus_history[0]["approved"] is True


def test_expired_proposal_recorded_as_expired() -> None:
    """Deadline expiry must be distinguishable from rejection."""
    dc = DistributedConsensus()
    dc.voting_timeout = timedelta(seconds=-1)  # deadline already past
    _register(dc, ("n1", 1.0), ("n2", 1.0))
    proposal_id = dc.create_proposal({"proposer_id": "n1", "content": {}})["proposal_id"]

    dc.cast_vote(proposal_id, "n1", True)  # triggers the deadline check

    assert len(dc.consensus_history) == 1
    record = dc.consensus_history[0]
    assert record["outcome"] == "expired"
    assert record["approved"] is False

    stats = dc.get_consensus_statistics()
    assert stats["expired_proposals"] == 1
    assert stats["rejected_proposals"] == 0
    assert stats["approved_proposals"] == 0


def test_router_maps_business_error_to_404(monkeypatch) -> None:
    """Unknown proposal must surface as 404, not HTTP 200 + error body."""
    monkeypatch.setattr(consensus_router, "authorize_any_principal", lambda *a, **k: None)
    stub = MagicMock()
    stub.get_proposal_status = MagicMock(return_value={"status": "error", "message": "Proposal not found"})
    monkeypatch.setattr(consensus_router, "distributed_consensus", stub)

    with pytest.raises(HTTPException) as excinfo:
        consensus_router.get_proposal_status(request=None, proposal_id="missing", principal=None)
    assert excinfo.value.status_code == 404


def test_router_maps_validation_error_to_400(monkeypatch) -> None:
    """Closed/non-pending proposal errors map to 400."""
    monkeypatch.setattr(consensus_router, "authorize_admin_scope", lambda *a, **k: None)
    stub = MagicMock()
    stub.cast_vote = MagicMock(return_value={"status": "error", "message": "Proposal is approved"})
    monkeypatch.setattr(consensus_router, "distributed_consensus", stub)

    with pytest.raises(HTTPException) as excinfo:
        consensus_router.cast_consensus_vote(request=None, proposal_id="p1", node_id="n1", vote=True, principal=None)
    assert excinfo.value.status_code == 400


def test_advanced_features_reports_consensus_simulated(monkeypatch) -> None:
    """The status echo must not hard-code the simulated module as active."""
    monkeypatch.setattr(consensus_router, "authorize_any_principal", lambda *a, **k: None)
    monkeypatch.setattr(
        consensus_router,
        "distributed_consensus",
        MagicMock(get_consensus_statistics=MagicMock(return_value={"active_nodes": 1, "total_proposals": 0})),
    )
    out = consensus_router.get_advanced_features_status(request=None, principal=None)
    assert out["features"]["distributed_consensus"]["status"] == "simulated"
