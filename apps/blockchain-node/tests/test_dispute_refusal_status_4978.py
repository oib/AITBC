"""DISPUTE-REFUSALS-HTTP500-1 (#4978): definite dispute refusals are 4xx, not 500.

The S55 pub-fleet replay found ``dispute file`` with a filer who is not a party
of the agreement and ``dispute evidence add`` on an unknown dispute both
answering HTTP 500, which made the CLI report the outcome as unknown.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.models.dispute import FileDisputeRequest, SubmitEvidenceRequest


def _file_request() -> FileDisputeRequest:
    return FileDisputeRequest(
        agreement_id=1,
        respondent="0x" + "bb" * 20,
        dispute_type="Payment",
        reason="test",
        evidence_hash="0x" + "00" * 32,
    )


def _evidence_request() -> SubmitEvidenceRequest:
    return SubmitEvidenceRequest(
        dispute_id=7,
        evidence_hash="0x" + "00" * 32,
        evidence_type="transcript",
        description="probe",
    )


@pytest.fixture(autouse=True)
def _signed(monkeypatch):
    monkeypatch.setattr(disputes, "get_signed_dispute_address", lambda *a, **kw: "0x" + "aa" * 20)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("Filer is not a participant of the agreement", 403),
        ("Respondent must be the counterparty of the agreement", 400),
        ("Agreement verification unavailable: cannot reach EVM RPC x", 503),
        ("Agreement 9 not found or unverifiable on AIPowerRental", 404),
        ("contract backend unavailable", 500),
    ],
)
def test_file_refusal_status(monkeypatch, error, status):
    monkeypatch.setattr(disputes.dispute_resolution_service, "file_dispute", lambda **kw: {"success": False, "error": error})
    with pytest.raises(HTTPException) as excinfo:
        disputes.file_dispute(_file_request(), None, None)
    assert excinfo.value.status_code == status


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("Dispute 7 not found", 404),
        ("Dispute is closed", 409),
        ("Evidence submission deadline has passed", 409),
        ("storage backend unavailable", 500),
    ],
)
def test_evidence_refusal_status(monkeypatch, error, status):
    monkeypatch.setattr(
        disputes.dispute_resolution_service, "submit_evidence", lambda **kw: {"success": False, "error": error}
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.submit_evidence(_evidence_request(), None, None)
    assert excinfo.value.status_code == status
