"""DISPUTE-VOTE-REFUSALS-HTTP500-1 (#4983): definite vote refusals are 4xx, not 500.

After #4978 the file/evidence routes map their refusals to 4xx; the vote route
still answered a duplicate vote and a vote on a closed dispute with HTTP 500.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.models.dispute import SubmitArbitrationVoteRequest


def _request() -> SubmitArbitrationVoteRequest:
    return SubmitArbitrationVoteRequest(dispute_id=7, vote="plaintiff", reasoning="test")


@pytest.fixture(autouse=True)
def _signed(monkeypatch):
    monkeypatch.setattr(disputes, "get_signed_dispute_address", lambda *a, **kw: "0x" + "aa" * 20)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("Duplicate arbitration vote", 409),
        ("Dispute is closed", 409),
        ("Arbitration deadline has passed", 409),
        ("Dispute 7 not found", 404),
        ("Not an authorized arbitrator", 403),
        ("storage backend unavailable", 500),
    ],
)
def test_vote_refusal_status(monkeypatch, error, status):
    monkeypatch.setattr(
        disputes.dispute_resolution_service,
        "submit_arbitration_vote",
        lambda **kw: {"success": False, "error": error},
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.submit_arbitration_vote(_request(), None, None)
    assert excinfo.value.status_code == status
