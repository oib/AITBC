"""#5186 rpc-layer pins: fault 5 (403 for stranger authorize/revoke) and the
owner-ruling route's error mapping. Contract-level pins live in
test_dispute_small_faults_5186.py."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

import aitbc_chain.rpc.disputes as disputes
from aitbc_chain.models.dispute import AuthorizeArbitratorRequest, RevokeArbitratorRequest


@pytest.fixture(autouse=True)
def _signed(monkeypatch):
    monkeypatch.setattr(disputes, "get_signed_dispute_address", lambda *a, **kw: "0x" + "aa" * 20)


def _auth_request() -> AuthorizeArbitratorRequest:
    return AuthorizeArbitratorRequest(arbitrator_address="0x" + "bb" * 20, authorized=True, owner_signature="0xsig")


def _revoke_request() -> RevokeArbitratorRequest:
    return RevokeArbitratorRequest(arbitrator_address="0x" + "bb" * 20, owner_signature="0xsig")


@pytest.mark.parametrize(
    ("message", "status"),
    [
        ("Not contract owner", 403),
        ("Invalid owner signature", 403),
        ("Owner signature required", 403),
        ("Contract owner not set", 500),
        ("storage backend exploded", 500),
    ],
)
def test_authorize_refusal_status(monkeypatch, message, status):
    monkeypatch.setattr(
        disputes.dispute_resolution_service,
        "authorize_arbitrator",
        lambda **kw: {"success": False, "status": "error", "message": message},
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.authorize_arbitrator(_auth_request(), None, None)
    assert excinfo.value.status_code == status


@pytest.mark.parametrize(
    ("message", "status"),
    [
        ("Not contract owner", 403),
        ("Invalid owner signature", 403),
        ("storage backend exploded", 500),
    ],
)
def test_revoke_refusal_status(monkeypatch, message, status):
    monkeypatch.setattr(
        disputes.dispute_resolution_service,
        "revoke_arbitrator",
        lambda **kw: {"success": False, "status": "error", "message": message},
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.revoke_arbitrator(_revoke_request(), None, None)
    assert excinfo.value.status_code == status


def test_authorize_detail_names_the_refusal(monkeypatch):
    """Pre-fix the detail was always the generic fallback because the contract
    returns failures under the message key, not error — the 500 body must carry it."""
    monkeypatch.setattr(
        disputes.dispute_resolution_service,
        "authorize_arbitrator",
        lambda **kw: {"success": False, "status": "error", "message": "Not contract owner"},
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.authorize_arbitrator(_auth_request(), None, None)
    assert "Not contract owner" in str(excinfo.value.detail)


# --- the owner-ruling route (fault 1's rpc surface) ---


def _resolve_request():
    from aitbc_chain.models.dispute import ResolveEscalatedRequest

    return ResolveEscalatedRequest(dispute_id=7, winner="plaintiff", resolution_reason="owner ruled", owner_signature="0xsig")


@pytest.mark.parametrize(
    ("detail", "status"),
    [
        ("Dispute 7 not found", 404),
        ("Not contract owner", 403),
        ("Invalid owner signature", 403),
        ("Dispute is not escalated", 409),
        ("storage backend exploded", 500),
    ],
)
def test_resolve_escalated_refusal_status(monkeypatch, detail, status):
    monkeypatch.setattr(
        disputes.dispute_resolution_service,
        "resolve_escalated_dispute",
        lambda **kw: {"success": False, "status": "error", "message": detail, "error": detail},
    )
    with pytest.raises(HTTPException) as excinfo:
        disputes.resolve_escalated(_resolve_request(), None, None)
    assert excinfo.value.status_code == status


def test_resolve_escalated_winner_mapping(monkeypatch):
    """plaintiff/defendant vocabulary maps to in_favor_of_initiator like the vote route."""
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"success": True, "status": "Resolved", "message": "resolved", "winner": "0xabc"}

    monkeypatch.setattr(disputes.dispute_resolution_service, "resolve_escalated_dispute", fake)
    disputes.resolve_escalated(_resolve_request(), None, None)
    assert seen["in_favor_of_initiator"] is True
    assert seen["dispute_id"] == 7
