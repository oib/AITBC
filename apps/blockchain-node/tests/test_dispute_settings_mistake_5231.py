"""AUDIT-BN-VOTES-LOST-BY-SETTING-MISTAKE-1 (#5231): a settings mistake is not a panel removal.

#5209 written-down rule: a vote whose arbitrator leaves the effective panel
is extinguished permanently — owner revocation and env rotation alike.
But the absence machinery cannot tell a deliberate leave from a settings
mistake: one start with a missing or broken AITBC_DISPUTE_ARBITRATORS plus
one read extinguishes votes permanently, and correcting the setting does
not bring them back.

The decision this row writes down: **extinction is a deliberate-act
consequence, not a configuration-absence consequence.**

- an owner revocation extinguishes in the revoke write itself — the
  deliberate act is right there, so no env shape can delay or shield it;
- env rotation extinguishes at load exactly when the env configuration is
  well-formed (set, and every entry parses) — a positive, readable act;
- a missing env var or one with malformed entries suspends env-driven
  extinction entirely: the operator's intent is unreadable, nothing is
  destroyed, and an error is logged while valid votes are at stake.
  Suspension is delay, never escape — extinction is absence-based, so a
  configuration corrected to *actually* drop the arbitrator extinguishes
  at that load.

The unavoidable residue, disclosed: a mistyped-but-parseable address is
indistinguishable from a deliberate rotation — the chain cannot read the
operator's mind. Only the detectable shapes (missing / malformed) are
protected.

Done when (verbatim): a test with a wrong setting, a read and a corrected
setting still counts all votes. A real removal still ends the votes.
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

ENV_ALL = f"{ARB_A}:90,{ARB_B}:90,{ARB_C}:90"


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


def _instance(state_file):
    c = DisputeResolutionContract(state_path=state_file)
    c.set_owner(OWNER_ADDR)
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


def _vote(c, dispute_id, arb, favor_initiator=True):
    return c.submit_arbitration_vote(
        dispute_id=dispute_id,
        vote_in_favor_of_initiator=favor_initiator,
        confidence=90,
        reasoning="r",
        arbitrator_address=arb,
    )


def _status(c, dispute_id) -> str:
    got = c.get_dispute(dispute_id)
    assert got["success"] is True
    status = got["dispute"]["status"]
    return getattr(status, "value", status)


def _valid_votes(c, dispute_id) -> dict[str, bool]:
    """arbitrator -> is_valid for every vote on the dispute."""
    return {v.arbitrator: v.is_valid for v in c.votes.get(dispute_id, [])}


def test_p1_missing_env_then_corrected_counts_all_votes(tmp_path, monkeypatch):
    """The done-when, first half: env panel, two votes in; one restart with
    the setting missing plus a read; corrected restart; the third vote.
    Every vote must still count — the dispute resolves on all three."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True
    assert _vote(instance1, dispute_id, ARB_B)["success"] is True

    # the mistaken start: the setting is gone; a plain read happens.
    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS")
    instance2 = _instance(state_file)
    instance2.get_dispute(dispute_id)

    # corrected — the setting is back exactly as it was.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    instance3 = _instance(state_file)
    validity = _valid_votes(instance3, dispute_id)
    assert validity.get(ARB_A) is True, f"A's vote must survive the settings mistake: {validity}"
    assert validity.get(ARB_B) is True, f"B's vote must survive the settings mistake: {validity}"
    assert _vote(instance3, dispute_id, ARB_C)["success"] is True
    assert _status(instance3, dispute_id) == DisputeStatus.RESOLVED.value, "all three votes must count"


def test_p2_malformed_entry_then_corrected_counts_all_votes(tmp_path, monkeypatch):
    """The done-when, broken-entry half: one entry replaced by garbage —
    that arbitrator's vote is at stake and must survive the correction."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True
    assert _vote(instance1, dispute_id, ARB_B)["success"] is True

    # B's entry mistyped into garbage — unparseable, not a rotation.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{ARB_A}:90,not-an-address,{ARB_C}:90")
    instance2 = _instance(state_file)
    instance2.get_dispute(dispute_id)

    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    instance3 = _instance(state_file)
    validity = _valid_votes(instance3, dispute_id)
    assert validity.get(ARB_B) is True, f"B's vote must survive the malformed entry: {validity}"
    assert _vote(instance3, dispute_id, ARB_C)["success"] is True
    assert _status(instance3, dispute_id) == DisputeStatus.RESOLVED.value


def test_p3_revocation_extinguishes_even_without_any_env(tmp_path, monkeypatch):
    """The done-when, second half — a real removal still ends the votes,
    hardest shape: a granted-only deployment where the env was never set,
    so no load-time extinction can ever fire. The revoke write itself must
    extinguish — the deliberate act is right there."""
    state_file = tmp_path / "disputes.json"
    instance = _instance(state_file)
    for arb in (ARB_A, ARB_B, ARB_C):
        result = instance.authorize_arbitrator(arb, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, arb))
        assert result["success"] is True, result
    dispute_id = _file(instance)
    assert _vote(instance, dispute_id, ARB_A, favor_initiator=True)["success"] is True

    result = instance.revoke_arbitrator(ARB_A, OWNER_ADDR, _revoke_sig(OWNER_KEY, ARB_A))
    assert result["success"] is True, result
    validity = _valid_votes(instance, dispute_id)
    assert validity.get(ARB_A) is False, f"the revoked arbitrator's vote must be dead at once: {validity}"

    # and it stays dead across a restart — the write carried it to disk.
    instance2 = _instance(state_file)
    validity = _valid_votes(instance2, dispute_id)
    assert validity.get(ARB_A) is False, f"the extinction must be durable: {validity}"


def test_p4_wellformed_rotation_still_extinguishes(tmp_path, monkeypatch):
    """The #5209 semantics survive the gate: a rotation with a well-formed
    env is a positive readable act — extinction fires at load exactly as
    written down. The gate protects mistakes, not rotations."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True

    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{ARB_B}:90,{ARB_C}:90")
    instance2 = _instance(state_file)
    instance2.get_dispute(dispute_id)

    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    instance3 = _instance(state_file)
    validity = _valid_votes(instance3, dispute_id)
    assert validity.get(ARB_A) is False, f"a well-formed rotation must still extinguish: {validity}"


def test_p5_broken_env_with_votes_at_stake_logs_error(tmp_path, monkeypatch, caplog):
    """The audit's direction verbatim: while the file holds valid votes the
    broken/missing setting must log an error — the operator must find out."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True

    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS")
    import logging

    with caplog.at_level(logging.ERROR):
        _instance(state_file)
    assert any("AITBC_DISPUTE_ARBITRATORS" in rec.message for rec in caplog.records if rec.levelno >= logging.ERROR), (
        f"an error must name the setting while votes are at stake: {[r.message for r in caplog.records]}"
    )


def test_p6_missing_env_without_votes_at_stake_logs_no_error(tmp_path, monkeypatch, caplog):
    """Control: nothing at stake, nothing to scream about — a fresh or
    idle deployment may run without the setting without error noise."""
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)  # a dispute but no votes — nothing to destroy
    del dispute_id
    import logging

    with caplog.at_level(logging.ERROR):
        _instance(state_file)
    assert not any("AITBC_DISPUTE_ARBITRATORS" in rec.message for rec in caplog.records if rec.levelno >= logging.ERROR), (
        f"no votes at stake means no error: {[r.message for r in caplog.records]}"
    )


def test_p7_suspension_is_delay_never_escape(tmp_path, monkeypatch):
    """The anti-shield pin: extinction is absence-based, so the suspension
    window protects only what the correction restores. A correction that
    genuinely drops the arbitrator — a rotation landing in the same start —
    extinguishes at that load, mistake window or not."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True

    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS")
    instance2 = _instance(state_file)
    instance2.get_dispute(dispute_id)

    # the correction deliberately drops A — the mistake window does not shield.
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", f"{ARB_B}:90,{ARB_C}:90")
    instance3 = _instance(state_file)
    instance3.get_dispute(dispute_id)  # carry the extinction to disk
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    instance4 = _instance(state_file)
    validity = _valid_votes(instance4, dispute_id)
    assert validity.get(ARB_A) is False, f"a correction that actually drops the arbitrator must extinguish: {validity}"


def test_p8_placeholder_fallback_does_not_extinguish_env_votes(tmp_path, monkeypatch):
    """The exact collapse shape: env missing drops the panel to the
    placeholder trio — every real arbitrator is absent at once. Even this
    total absence is a settings shape, not three removals: the votes
    survive, and the placeholder interlude resolves nothing."""
    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    state_file = tmp_path / "disputes.json"
    instance1 = _instance(state_file)
    dispute_id = _file(instance1)
    assert _vote(instance1, dispute_id, ARB_A)["success"] is True
    assert _vote(instance1, dispute_id, ARB_B)["success"] is True

    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS")
    instance2 = _instance(state_file)
    instance2.get_dispute(dispute_id)
    # during the window nothing resolves — the placeholder panel never votes
    assert _status(instance2, dispute_id) not in (DisputeStatus.RESOLVED.value,), "the interlude must not resolve the dispute"

    monkeypatch.setenv("AITBC_DISPUTE_ARBITRATORS", ENV_ALL)
    instance3 = _instance(state_file)
    validity = _valid_votes(instance3, dispute_id)
    assert all(validity.get(a) is True for a in (ARB_A, ARB_B)), f"every vote survives the collapse: {validity}"
    assert _vote(instance3, dispute_id, ARB_C)["success"] is True
    assert _status(instance3, dispute_id) == DisputeStatus.RESOLVED.value
