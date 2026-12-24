"""#5209 pins: two of the three small dispute leftovers
(AUDIT-BN-DISPUTE-SMALL-LEFTOVERS-1).

Point 2 (no CLI command for the owner ruling) lives in #5210. What remains
here: point 1 (the evidence refusals answer HTTP 500 — rpc pins live in
test_rpc_dispute_leftovers_5209.py) and point 3: an arbitrator removed
after voting and later authorized again finds the old vote counting at
once, without a new vote.

The decision the audit asks for, written down: **a vote whose arbitrator
leaves the effective panel is extinguished permanently — it never counts
again, and re-authorization does not revive it; the arbitrator votes
fresh.** Anything weaker lets the owner shop for panels: re-add arbitrators
whose historical votes favour the outcome wanted and remove the rest, or
have a stale vote cast before late evidence decide a dispute the voter
never saw the end of. Extinction covers every leave path — an owner
revocation and an env rotation alike — because both end the same way: the
address is no longer on the panel. The written rule of #5181 already says
the vote "stops counting at the removal"; this row decides what removal
means: final, for that vote.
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
    return getattr(status, "value", status)


def _revoke(c, arb):
    result = c.revoke_arbitrator(arb, OWNER_ADDR, _revoke_sig(OWNER_KEY, arb))
    assert result["success"] is True, result


def _authorize(c, arb):
    result = c.authorize_arbitrator(arb, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, arb))
    assert result["success"] is True, result


# ---------------------------------------------------------------- defect pins


def test_extinction_is_visible_in_the_resolution_outcome(contract):
    """The decisive extinction test. Sequence: A votes for the initiator and
    is revoked; B votes against; A is re-authorized; C votes against.

    Pre-fix the panel at C's vote is {A,B,C} with counting votes A-yes
    (resurrected), B-no, C-no — full panel, resolved for the respondent
    without A ever voting fresh. With extinction the same point carries
    only B-no and C-no — the dispute must still be waiting for A."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True)["success"] is True
    _revoke(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=False)["success"] is True
    _authorize(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=False)["success"] is True
    assert _status(contract, dispute_id) not in (
        DisputeStatus.RESOLVED.value,
        DisputeStatus.ESCALATED.value,
    ), "the old vote counted toward the ruling without a fresh vote"


def test_reauthorized_arbitrator_can_revote_same_verdict(contract):
    """Extinction must not trap the arbitrator: the re-vote after
    re-authorization is a fresh act even when the verdict is unchanged —
    refusing it as a duplicate would deadlock the panel."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True, reasoning="same verdict")["success"] is True
    _revoke(contract, ARB_A)
    _authorize(contract, ARB_A)
    revote = _vote(contract, dispute_id, ARB_A, favor_initiator=True, reasoning="same verdict")
    assert revote["success"] is True, revote
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value


def test_panel_shopping_shape_neutralized(contract):
    """The audit's exact attack: A votes; the owner removes A, shuffles the
    rest of the panel off, and re-adds A last — pre-fix the recount at the
    final revocation finds panel {A} 'fully voted' on the strength of the
    stale vote: one re-authorized arbitrator decides the dispute alone
    without ever being asked again. With extinction the dispute waits for
    A's fresh vote. The panel never empties mid-sequence, so no unrelated
    sweep behaviour participates."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True)["success"] is True
    _revoke(contract, ARB_A)  # panel {B,C}
    _authorize(contract, ARB_A)  # panel {A,B,C}
    _revoke(contract, ARB_B)  # panel {A,C}
    _revoke(contract, ARB_C)  # panel {A} — pre-fix: recount resolves on the stale vote here
    assert _status(contract, dispute_id) not in (
        DisputeStatus.RESOLVED.value,
        DisputeStatus.ESCALATED.value,
    ), "one re-authorized arbitrator's stale vote decided the dispute alone"


def test_extinction_survives_restarts_and_env_rotation(tmp_path, monkeypatch):
    """The durable-extinction pin: no revocation transaction ever runs.
    A votes as an env-seeded arbitrator; the node 'restarts' (a fresh
    contract instance on the same state file) with a rotated env that
    drops A — extinction must fire on load alone, because a fresh process
    cannot detect a transition it never saw. Rotating A back in must not
    revive the vote."""
    arb_x = to_checksum_address("0x" + "ff" * 20)
    # the panel starts with three members so arb_x's single vote cannot
    # resolve the dispute before the rotation even begins.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{arb_x}:90,{ARB_B}:90,{ARB_C}:90")
    state_file = tmp_path / "rotating.json"
    instance1 = DisputeResolutionContract(state_path=state_file)
    instance1.set_owner(OWNER_ADDR)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, arb_x, favor_initiator=True)["success"] is True

    # restart with A rotated out — no revocation, just an env change. Any
    # transaction during the absence (a plain read, as a serving node
    # constantly performs) carries the extinction to disk.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{ARB_B}:90,{ARB_C}:90")
    instance2 = DisputeResolutionContract(state_path=state_file)
    assert arb_x not in instance2.arbitrators
    instance2.get_dispute(dispute_id)

    # rotate A back in — the vote must stay dead.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{arb_x}:90,{ARB_B}:90,{ARB_C}:90")
    instance3 = DisputeResolutionContract(state_path=state_file)
    assert arb_x in instance3.arbitrators
    assert _vote(instance3, dispute_id, ARB_B, favor_initiator=False)["success"] is True
    assert _vote(instance3, dispute_id, ARB_C, favor_initiator=False)["success"] is True
    assert _status(instance3, dispute_id) not in (
        DisputeStatus.RESOLVED.value,
        DisputeStatus.ESCALATED.value,
    ), "the env-rotated arbitrator's vote resurrected across restarts"


# ---------------------------------------------------------------- control pins


def test_never_revoked_arbitrators_vote_counts_normally(contract):
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value


def test_contiguous_duplicate_revote_still_refused(contract):
    """The #2387 duplicate guard is untouched for a continuous panel member:
    an identical re-cast without any revocation in between is a retry, not
    a fresh act."""
    dispute_id = _file(contract)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True, reasoning="same")["success"] is True
    duplicate = _vote(contract, dispute_id, ARB_A, favor_initiator=True, reasoning="same")
    assert duplicate["success"] is False
    assert "uplicate" in duplicate["error"]


def test_revocation_without_votes_is_inert(contract):
    """Revoking an arbitrator who never voted must not corrupt anything —
    extinction is a no-op over an empty history."""
    dispute_id = _file(contract)
    _revoke(contract, ARB_A)
    _authorize(contract, ARB_A)
    assert _vote(contract, dispute_id, ARB_A, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_B, favor_initiator=True)["success"] is True
    assert _vote(contract, dispute_id, ARB_C, favor_initiator=True)["success"] is True
    assert _status(contract, dispute_id) == DisputeStatus.RESOLVED.value
