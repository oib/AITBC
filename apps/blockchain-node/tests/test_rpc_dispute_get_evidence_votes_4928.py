"""PLAYER-G3-PLAYER-G3-DISPUTE-GET-EMPTY-1 (#4928):
``GET /rpc/disputes/{id}`` hardcoded ``evidence``/``votes`` to ``[]``, so
``aitbc dispute get`` never showed what ``dispute evidence list`` and
``dispute votes`` returned. ``get_dispute`` now fills both through the
same readers the list endpoints use.

The pin drives a real in-memory ``DisputeResolutionContract`` through
file → evidence → arbitrator vote and asserts the response carries the
same items the sibling endpoints emit.
"""

from __future__ import annotations

import pytest

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

INITIATOR = "0x" + "11" * 20
RESPONDENT = "0x" + "22" * 20
# Historical placeholder arbitrator — effective whenever no env seeds or
# owner grants exist (the "memory" contract's default set).
ARBITRATOR = "0x1111111111111111111111111111111111111111"


class _ServiceAdapter:
    """Delegate the three dispute readers to a real contract instance."""

    def __init__(self, contract: DisputeResolutionContract) -> None:
        self._contract = contract

    def get_dispute(self, dispute_id: int):
        return self._contract.get_dispute(dispute_id)

    def get_dispute_evidence(self, dispute_id: int):
        return self._contract.get_dispute_evidence(dispute_id)

    def get_arbitration_votes(self, dispute_id: int):
        return self._contract.get_arbitration_votes(dispute_id)


def _contract_with_filled_dispute() -> tuple[DisputeResolutionContract, int]:
    contract = DisputeResolutionContract("memory")
    filed = contract.file_dispute(
        agreement_id=7,
        respondent=RESPONDENT,
        dispute_type="Payment",
        reason="job never delivered",
        evidence_hash="0x" + "ab" * 32,
        sender_address=INITIATOR,
    )
    dispute_id = filed["dispute_id"]
    contract.submit_evidence(
        dispute_id,
        evidence_type="transcript",
        evidence_data="coordinator job log line",
        submitter_address=INITIATOR,
        evidence_hash="0x" + "cd" * 32,
    )
    contract.submit_arbitration_vote(
        dispute_id,
        vote_in_favor_of_initiator=True,
        confidence=90,
        reasoning="evidence is conclusive",
        arbitrator_address=ARBITRATOR,
    )
    return contract, dispute_id


@pytest.fixture
def filled_dispute(monkeypatch):
    contract, dispute_id = _contract_with_filled_dispute()
    monkeypatch.setattr(disputes, "dispute_resolution_service", _ServiceAdapter(contract))
    return dispute_id


def test_get_dispute_shows_evidence_and_votes(filled_dispute):
    """done_when: one evidence item + one vote both appear in `get`."""
    resp = disputes.get_dispute(filled_dispute)

    assert len(resp.evidence) == 1
    item = resp.evidence[0]
    # Same shape the /evidence endpoint emits (GetEvidenceResponse dump).
    assert item["evidence_id"] == 1
    assert item["dispute_id"] == filled_dispute
    assert item["description"] == "coordinator job log line"
    assert item["submitted_by"] == INITIATOR
    assert item["evidence_type"] == "transcript"

    assert len(resp.votes) == 1
    vote = resp.votes[0]
    # Flat vote dicts — the /votes endpoint's per-vote {dispute_id, votes}
    # wrapper is an endpoint serialization detail, not part of `get`.
    assert vote["arbitrator"] == ARBITRATOR
    assert vote["vote_in_favor_of_initiator"] is True
    assert vote["confidence"] == 90
    assert vote["reasoning"] == "evidence is conclusive"
    assert vote["dispute_id"] == filled_dispute


def test_get_dispute_matches_sibling_endpoints(filled_dispute):
    """`get` embeds exactly what the list endpoints return."""
    resp = disputes.get_dispute(filled_dispute)
    evidence_endpoint = disputes.get_dispute_evidence(filled_dispute)
    votes_endpoint = disputes.get_arbitration_votes(filled_dispute)

    assert resp.evidence == [e.model_dump() for e in evidence_endpoint]
    assert resp.votes == [v for w in votes_endpoint for v in w.votes]


def test_get_dispute_empty_lists_stay_empty(monkeypatch):
    """A dispute with nothing attached still answers — honest empties,
    not the old hardcoded shape and not an error."""
    contract = DisputeResolutionContract("memory")
    filed = contract.file_dispute(
        agreement_id=9,
        respondent=RESPONDENT,
        dispute_type="Other",
        reason="no evidence yet",
        evidence_hash="0x" + "ef" * 32,
        sender_address=INITIATOR,
    )
    monkeypatch.setattr(disputes, "dispute_resolution_service", _ServiceAdapter(contract))

    resp = disputes.get_dispute(filed["dispute_id"])
    assert resp.evidence == []
    assert resp.votes == []
