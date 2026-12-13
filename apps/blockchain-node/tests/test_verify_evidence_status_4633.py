"""``verify_evidence`` must map service failures to honest status codes (#4633).

``POST /rpc/disputes/verify-evidence`` answered a blanket 500 for every
``{"success": False}`` service result — an unknown evidence id (the service
returns ``"Evidence N not found"``) was indistinguishable from a server
fault, and the CLI's retry/ambiguity logic treated it as ambiguous.
The route now maps "not found" to 404 and an unauthorized arbitrator to 403,
keeping any other failure at 500 — the same mapping the vote route uses.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest
from fastapi import HTTPException

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.models.dispute import VerifyEvidenceRequest

ARBITRATOR = "0x" + "ab" * 20


def _run(coro):
    return asyncio.run(coro) if inspect.iscoroutine(coro) else coro


@pytest.fixture
def call_verify(monkeypatch):
    monkeypatch.setattr(disputes, "get_signed_dispute_address", lambda *a, **k: ARBITRATOR)

    def _call(service_result):
        def _fake(**kwargs):
            return service_result

        monkeypatch.setattr(disputes.dispute_resolution_service, "verify_evidence", _fake)
        request = VerifyEvidenceRequest(dispute_id=7, evidence_id=99, verified=True)
        return _run(disputes.verify_evidence(request, http_request=None))

    return _call


def test_unknown_evidence_id_is_404(call_verify):
    with pytest.raises(HTTPException) as excinfo:
        call_verify({"success": False, "error": "Evidence 99 not found"})
    assert excinfo.value.status_code == 404
    assert "not found" in str(excinfo.value.detail).lower()


def test_unknown_dispute_id_is_404(call_verify):
    with pytest.raises(HTTPException) as excinfo:
        call_verify({"success": False, "error": "Dispute 7 not found"})
    assert excinfo.value.status_code == 404


def test_unauthorized_arbitrator_is_403(call_verify):
    with pytest.raises(HTTPException) as excinfo:
        call_verify({"success": False, "error": "Caller is not an authorized arbitrator"})
    assert excinfo.value.status_code == 403


def test_other_failure_stays_500(call_verify):
    with pytest.raises(HTTPException) as excinfo:
        call_verify({"success": False, "error": "contract backend unavailable"})
    assert excinfo.value.status_code == 500


def test_success_returns_response(call_verify):
    result = call_verify({"success": True, "status": "verified", "message": "ok"})
    assert result.status == "verified"
