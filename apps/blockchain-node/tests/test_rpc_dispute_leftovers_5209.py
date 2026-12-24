"""#5209 rpc pins (point 1): the evidence refusals answer client statuses,
not HTTP 500 (AUDIT-BN-DISPUTE-SMALL-LEFTOVERS-1).

Pre-fix the route knows only "not found" (404) and "is closed"/"deadline
has passed" (409) — the three #5180 refusal texts (stranger, text too long,
entries full) all fall through to a bare 500, which the CLI reports as an
unknown outcome (#4978's fault shape). The audit's wanted mapping: 403 for
a stranger, 413 or 400 for a text that is too long, 409 for a full list.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.models.dispute import SubmitEvidenceRequest


@pytest.fixture(autouse=True)
def _signed(monkeypatch):
    monkeypatch.setattr(disputes, "get_signed_dispute_address", lambda *a, **kw: "0x" + "aa" * 20)


def _evidence_request() -> SubmitEvidenceRequest:
    return SubmitEvidenceRequest(dispute_id=7, evidence_hash="0xabc", evidence_type="transcript", description="x")


def _raise_with(message: str):
    def fake(**kw):
        return {"success": False, "error": message}

    return fake


@pytest.mark.parametrize(
    ("message", "status"),
    [
        # the audit's wanted mapping for the three evidence refusals
        ("Evidence may only be submitted by a party to the dispute or an arbitrator", 403),
        ("Evidence text exceeds the 8192-character limit — larger artifacts belong behind the evidence hash", 413),
        ("Dispute already carries the maximum of 50 evidence entries", 409),
        # the new #5207/#5208 refusal families map consistently
        ("Submitter already carries the maximum of 25 evidence entries in this dispute", 409),
        ("Evidence type exceeds the 128-character limit", 413),
        ("Evidence hash exceeds the 256-character limit", 413),
        # the pre-existing mapping must not regress
        ("Dispute 7 not found", 404),
        ("Dispute is closed", 409),
        ("Evidence submission deadline has passed", 409),
        ("storage backend exploded", 500),
    ],
)
def test_submit_evidence_refusal_status(monkeypatch, message, status):
    monkeypatch.setattr(disputes.dispute_resolution_service, "submit_evidence", _raise_with(message))
    with pytest.raises(HTTPException) as excinfo:
        disputes.submit_evidence(_evidence_request(), None, None)
    assert excinfo.value.status_code == status


@pytest.mark.parametrize(
    ("message", "status"),
    [
        # filing-side refusals — the #5208 length caps and the open-filings
        # cap are client errors, not 500s
        ("Filing reason exceeds the 2048-character limit", 413),
        ("Evidence hash exceeds the 256-character limit", 413),
        ("Initiator already carries the maximum of 10 open disputes", 409),
        # pre-existing filing mapping must not regress
        ("not a valid DisputeType", 400),
        ("Agreement not found", 404),
        ("Caller is not a participant", 403),
        ("storage backend exploded", 500),
    ],
)
def test_file_dispute_refusal_status(monkeypatch, message, status):
    from aitbc_chain.models.dispute import FileDisputeRequest

    monkeypatch.setattr(disputes.dispute_resolution_service, "file_dispute", _raise_with(message))
    request = FileDisputeRequest(
        agreement_id=0, respondent="0x" + "bb" * 20, dispute_type="Payment", reason="r", evidence_hash="0xabc"
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.file_dispute(request, None, None)
    assert excinfo.value.status_code == status
