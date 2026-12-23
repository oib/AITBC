"""#5181 pins: a mid-dispute arbitrator change must not deadlock the ruling
(AUDIT-BN-DISPUTE-ARBITRATOR-CHANGE-1).

Pre-fix ``_maybe_resolve`` required the voter set to equal the *current*
arbitrator set exactly, and nothing recounted when the set changed: a
revoked arbitrator's sealed vote poisoned the comparison forever, and a
dispute whose panel shrank waited for votes that could never come (the
revoked cannot vote) — escalation without a winner every time.

The chosen rule (written down per the done-when): **the panel is the
current arbitrator set at every moment; only votes of current arbitrators
count, each arbitrator's latest; resolution is recounted after every vote
and after every authorize/revoke.** Unanimous participation of the current
panel is still required — adding an arbitrator mid-dispute means their
vote becomes required, which is the audit's row-3 behavior either way.
"""

from __future__ import annotations

import json

import pytest
from eth_keys import keys
from eth_utils import keccak, to_checksum_address

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract, DisputeStatus

ARB_A = to_checksum_address("0x" + "aa" * 20)
ARB_B = to_checksum_address("0x" + "bb" * 20)
ARB_C = to_checksum_address("0x" + "cc" * 20)
ARB_D = to_checksum_address("0x" + "dd" * 20)
OWNER_KEY = keys.PrivateKey(b"\x07" * 32)
OWNER_ADDR = OWNER_KEY.public_key.to_checksum_address()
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


def _revoke_sig(priv_key, arbitrator_address: str) -> str:
    return _sign(priv_key, {"action": "revoke_arbitrator", "arbitrator_address": arbitrator_address})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS", raising=False)
    monkeypatch.delenv("AITBC_DISPUTE_STATE_FILE", raising=False)


@pytest.fixture()
def contract(tmp_path):
    """A contract with owner plus three granted arbitrators A, B, C."""
    c = DisputeResolutionContract(state_path=tmp_path / "disputes.json")
    c.set_owner(OWNER_ADDR)
    for arb in (ARB_A, ARB_B, ARB_C):
        result = c.authorize_arbitrator(arb, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, arb))
        assert result["success"] is True, result
    assert set(c.arbitrators) == {ARB_A, ARB_B, ARB_C}
    return c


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
    return int(result["dispute_id"])


def _vote(c, dispute_id, arb, favor_initiator=True, reasoning="r"):
    return c.submit_arbitration_vote(
        dispute_id=dispute_id,
        vote_in_favor_of_initiator=favor_initiator,
        confidence=90,
        reasoning=reasoning,
        arbitrator_address=arb,
    )


def _status(c, dispute_id) -> str:
    got = c.get_dispute(dispute_id)
    assert got["success"] is True
    status = got["dispute"]["status"]
    return getattr(status, "value", status)  # in-memory state carries the enum


def _revoke(c, arb):
    result = c.revoke_arbitrator(arb, OWNER_ADDR, _revoke_sig(OWNER_KEY, arb))
    assert result["success"] is True, result


# ---------------------------------------------------------------- defect pins


def test_revoked_after_voting_resolves_on_the_two_valid_votes(contract):
    """Audit row 1: A votes, is revoked, B and C vote — the dispute resolves;
    pre-fix A's sealed vote poisoned the set comparison forever."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=False)["success"] is True
    _revoke(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value
    got = contract.get_dispute(dispute_id)
    assert got["dispute"]["winner"].lower() == INITIATOR.lower(), "the two valid votes decide, not the revoked one"


def test_revoked_before_voting_resolves_on_the_two_valid_votes(contract):
    """Audit row 2: A revoked before voting; B and C vote — resolves without
    any further action. Pre-fix it stayed open until the deadline."""
    dispute_id = _file(contract)
    _revoke(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value


def test_recount_fires_at_the_revoke_itself(contract):
    """B and C vote while the panel is {A,B,C} — no resolution, A is
    outstanding. Revoking A must recount immediately: the dispute resolves
    at the revoke, not whenever some later vote happens to arrive."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) != DisputeStatus.RESOLVED.value
    _revoke(contract, ARB_A)
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value


def test_added_arbitrator_must_vote_before_resolution(contract):
    """Audit row 3 + the written-down rule: adding D before the last vote
    means the panel is now {B,C,D}-plus — resolution waits for D, then
    resolves once D has voted."""
    dispute_id = _file(contract)
    _revoke(contract, ARB_A)  # panel {B, C} — isolate the addition effect
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    result = contract.authorize_arbitrator(ARB_D, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, ARB_D))
    assert result["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) != DisputeStatus.RESOLVED.value, "D is on the panel now — their vote is required"
    assert _vote(contract, dispute_id, ARB_D, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value


def test_revoked_arbitrators_vote_does_not_count(contract):
    """The exclusion fact: A's sealed vote is dropped the moment A leaves
    the panel — a revoked arbitrator must not rule from the grave either."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=False)["success"] is True
    _revoke(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    got = contract.get_dispute(dispute_id)
    assert got["dispute"]["winner"].lower() == INITIATOR.lower()
    assert "2-0" in got["dispute"]["resolution_reason"]


# ---------------------------------------------------------------- control pins


def test_unchanged_panel_resolves_exactly_as_before(contract):
    """Control: no set change — all three vote, plurality decides, same as
    the pre-fix happy path."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) != DisputeStatus.RESOLVED.value
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=False)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value
    got = contract.get_dispute(dispute_id)
    assert got["dispute"]["winner"].lower() == INITIATOR.lower()
