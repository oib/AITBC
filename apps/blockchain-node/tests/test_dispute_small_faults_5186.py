"""AUDIT-BN-DISPUTE-SMALL-FAULTS-1 (#5181-family, row #5186): five small dispute faults.

1. A tie is final — escalated disputes have no decision path. Fix: owner-signed
   ruling on escalated disputes only.
2. An arbitrator cannot return to an earlier vote (yes/no/yes refused) — the
   duplicate check must compare against the arbitrator's LATEST vote only.
3. get_user_disputes is case-sensitive — both sides canonicalized.
4. get_arbitrator_disputes answers for non-arbitrators — empty list.
5. stranger authorize/revoke answers 500 — must be 403.
"""

from __future__ import annotations

import json

import pytest
from eth_keys import keys
from eth_utils import keccak, to_checksum_address

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

ARB_A = to_checksum_address("0x" + "aa" * 20)
ARB_B = to_checksum_address("0x" + "bb" * 20)
ARB_C = to_checksum_address("0x" + "cc" * 20)
OWNER_KEY = keys.PrivateKey(b"\x07" * 32)
OWNER_ADDR = OWNER_KEY.public_key.to_checksum_address()
OTHER_KEY = keys.PrivateKey(b"\x09" * 32)
INITIATOR = to_checksum_address("0x" + "ee" * 20)
RESPONDENT = to_checksum_address("0x" + "dd" * 20)


def _sign(priv_key, message_data: dict) -> str:
    message = json.dumps(message_data, sort_keys=True, separators=(",", ":")).encode()
    return priv_key.sign_msg_hash(keccak(message)).to_hex()


def _auth_sig(priv_key, arbitrator_address: str, reputation_score: int = 90) -> str:
    return _sign(
        priv_key,
        {"action": "authorize_arbitrator", "arbitrator_address": arbitrator_address, "reputation_score": reputation_score},
    )


def _resolve_sig(priv_key, dispute_id: int, in_favor_of_initiator: bool, reason: str) -> str:
    return _sign(
        priv_key,
        {
            "action": "resolve_escalated_dispute",
            "dispute_id": dispute_id,
            "in_favor_of_initiator": in_favor_of_initiator,
            "resolution_reason": reason,
        },
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS", raising=False)
    monkeypatch.delenv("AITBC_DISPUTE_STATE_FILE", raising=False)


def _contract(tmp_path, name="disputes.json"):
    return DisputeResolutionContract(state_path=tmp_path / name)


def _bootstrap(c, arbs=(ARB_A, ARB_B, ARB_C)):
    """Set owner + authorize the panel (three by default)."""
    c._owner = OWNER_ADDR.lower()
    for a in arbs:
        r = c.authorize_arbitrator(a, 90, OWNER_ADDR.lower(), _auth_sig(OWNER_KEY, a))
        assert r["success"] is True, r


def _file(c) -> int:
    result = c.file_dispute(
        agreement_id=0,
        respondent=RESPONDENT,
        dispute_type="Payment",
        reason="r",
        evidence_hash="0xabc",
        sender_address=INITIATOR,
    )
    assert result["success"] is True
    return result["dispute_id"]


def _vote(c, dispute_id, arb, in_favor: bool, reasoning="r"):
    return c.submit_arbitration_vote(
        dispute_id=dispute_id,
        vote_in_favor_of_initiator=in_favor,
        confidence=80,
        reasoning=reasoning,
        arbitrator_address=arb,
    )


def _status(c, dispute_id) -> str:
    got = c.get_dispute(dispute_id)
    assert got["success"] is True
    status = got["dispute"]["status"]
    return getattr(status, "value", status)


def _tied_escalated(c) -> int:
    """A dispute escalated on a 1-1 tie (two-arbitrator panel)."""
    dispute_id = _file(c)
    assert _vote(c, dispute_id, ARB_A, True)["success"] is True
    assert _vote(c, dispute_id, ARB_B, False)["success"] is True
    assert _status(c, dispute_id) == "escalated"
    return dispute_id


# --- fault 1: a tie must not be final — owner ruling on escalated disputes ---


def test_owner_resolves_tie_for_initiator(tmp_path):
    c = _contract(tmp_path)
    _bootstrap(c, arbs=(ARB_A, ARB_B))
    dispute_id = _tied_escalated(c)
    r = c.resolve_escalated_dispute(
        dispute_id,
        True,
        "evidence clearly favors the filer",
        OWNER_ADDR.lower(),
        _resolve_sig(OWNER_KEY, dispute_id, True, "evidence clearly favors the filer"),
    )
    assert r["success"] is True, r
    assert _status(c, dispute_id) == "resolved"
    got = c.get_dispute(dispute_id)["dispute"]
    assert got["winner"] == INITIATOR
    assert "evidence clearly favors the filer" in got["resolution_reason"]


def test_owner_resolves_tie_for_respondent(tmp_path):
    c = _contract(tmp_path)
    _bootstrap(c, arbs=(ARB_A, ARB_B))
    dispute_id = _tied_escalated(c)
    reason = "the counterparty delivered"
    r = c.resolve_escalated_dispute(
        dispute_id, False, reason, OWNER_ADDR.lower(), _resolve_sig(OWNER_KEY, dispute_id, False, reason)
    )
    assert r["success"] is True, r
    got = c.get_dispute(dispute_id)["dispute"]
    assert got["winner"] == RESPONDENT


def test_owner_cannot_decide_open_dispute(tmp_path):
    """Arbitration must not be short-circuited: the ruling path is for escalated only."""
    c = _contract(tmp_path)
    _bootstrap(c)
    dispute_id = _file(c)
    reason = "owner intervenes early"
    r = c.resolve_escalated_dispute(
        dispute_id, True, reason, OWNER_ADDR.lower(), _resolve_sig(OWNER_KEY, dispute_id, True, reason)
    )
    assert r["success"] is False
    assert _status(c, dispute_id) not in ("resolved",)


def test_stranger_cannot_decide_escalated(tmp_path):
    c = _contract(tmp_path)
    _bootstrap(c, arbs=(ARB_A, ARB_B))
    dispute_id = _tied_escalated(c)
    reason = "stranger ruling"
    stranger_addr = OTHER_KEY.public_key.to_checksum_address()
    r = c.resolve_escalated_dispute(
        dispute_id, True, reason, stranger_addr.lower(), _resolve_sig(OTHER_KEY, dispute_id, True, reason)
    )
    assert r["success"] is False
    assert _status(c, dispute_id) == "escalated"


def test_decided_dispute_accepts_no_further_votes(tmp_path):
    """The owner ruling is final: no arbitration resumes afterwards."""
    c = _contract(tmp_path)
    _bootstrap(c, arbs=(ARB_A, ARB_B))
    dispute_id = _tied_escalated(c)
    reason = "final"
    r = c.resolve_escalated_dispute(
        dispute_id, True, reason, OWNER_ADDR.lower(), _resolve_sig(OWNER_KEY, dispute_id, True, reason)
    )
    assert r["success"] is True
    # the third arbitrator is not on the panel here — use a panel vote attempt
    v = _vote(c, dispute_id, ARB_A, False, reasoning="changed mind")
    assert v["success"] is False


# --- fault 2: returning to an earlier vote must be accepted ---


def test_vote_revision_yes_no_yes_accepted(tmp_path):
    """The audit's exact matrix: yes, no, yes — the third is not a duplicate of
    the first because the LATEST vote of the arbitrator is the no."""
    c = _contract(tmp_path)
    _bootstrap(c)
    dispute_id = _file(c)
    assert _vote(c, dispute_id, ARB_A, True, reasoning="the delivery is incomplete")["success"] is True
    assert _vote(c, dispute_id, ARB_A, False, reasoning="the delivery is incomplete")["success"] is True
    r = _vote(c, dispute_id, ARB_A, True, reasoning="the delivery is incomplete")
    assert r["success"] is True, r


def test_identical_repeat_of_latest_still_refused(tmp_path):
    """Control: an exact re-cast of the arbitrator's LATEST vote stays a duplicate."""
    c = _contract(tmp_path)
    _bootstrap(c)
    dispute_id = _file(c)
    assert _vote(c, dispute_id, ARB_A, True, reasoning="same")["success"] is True
    r = _vote(c, dispute_id, ARB_A, True, reasoning="same")
    assert r["success"] is False
    assert "uplicate" in r["error"]


def test_revision_counts_as_latest(tmp_path):
    """The revised vote is the one the tally counts (composition with #2387 semantics)."""
    c = _contract(tmp_path)
    _bootstrap(c, arbs=(ARB_A, ARB_B))
    dispute_id = _file(c)
    _vote(c, dispute_id, ARB_A, True, reasoning="first")
    _vote(c, dispute_id, ARB_A, False, reasoning="reconsidered")
    _vote(c, dispute_id, ARB_B, False, reasoning="against")
    got = c.get_dispute(dispute_id)["dispute"]
    assert getattr(got["status"], "value", got["status"]) == "resolved"
    assert got["winner"] == RESPONDENT  # 0 in favor after the revision — 2 against


# --- fault 3: case-insensitive lookup ---


def test_get_user_disputes_matches_any_case(tmp_path):
    c = _contract(tmp_path)
    dispute_id = _file(c)  # initiator stored as the checksum-cased INITIATOR
    assert dispute_id in c.get_user_disputes(INITIATOR)["disputes"]
    assert dispute_id in c.get_user_disputes(INITIATOR.lower())["disputes"]
    assert dispute_id in c.get_user_disputes("0x" + "EE" * 20)["disputes"]


def test_get_user_disputes_lowercase_stored_matches_uppercase_query(tmp_path):
    """The state file may carry raw lowercase rows from older writes — canon both sides."""
    c = _contract(tmp_path)
    result = c.file_dispute(
        agreement_id=0,
        respondent=RESPONDENT.lower(),
        dispute_type="Payment",
        reason="r",
        evidence_hash="0xabc",
        sender_address=INITIATOR.lower(),
    )
    dispute_id = result["dispute_id"]
    assert dispute_id in c.get_user_disputes(INITIATOR)["disputes"]
    assert dispute_id in c.get_user_disputes("0x" + "EE" * 20)["disputes"]


# --- fault 4: the arbitrator queue must not answer for non-arbitrators ---


def test_arbitrator_disputes_empty_for_non_arbitrator(tmp_path):
    c = _contract(tmp_path)
    _bootstrap(c)
    _file(c)  # an open case exists
    got = c.get_arbitrator_disputes("0x" + "ff" * 20)
    assert got["success"] is True
    assert got["disputes"] == []
    assert got["count"] == 0


def test_arbitrator_disputes_listed_for_arbitrator(tmp_path):
    """Control: a genuine arbitrator still sees the open queue."""
    c = _contract(tmp_path)
    _bootstrap(c)
    dispute_id = _file(c)
    got = c.get_arbitrator_disputes(ARB_A)
    assert dispute_id in got["disputes"]


# --- fault 5 + the owner-ruling route: rpc-layer pins live in the rpc pin file ---
