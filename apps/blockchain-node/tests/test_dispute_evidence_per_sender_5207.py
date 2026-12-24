"""#5207 pins: dispute evidence places are per sender
(AUDIT-BN-DISPUTE-EVIDENCE-ONE-PARTY-FILLS-1).

Pre-fix the 50-entry cap counts every entry of the dispute regardless of
sender, so one party can use up all 50 places right after filing — the
other party and every arbitrator are shut out until the dispute ends, and
nothing can be removed. Done-when: a limit per sender, so each party always
keeps its own places; arbitrators get their own; a test in which one party
fills its places and the other can still add.

Design decision (written down per the audit's want): the cap is per sender
per dispute — 25 entries each, parties and arbitrators alike — and there is
no aggregate cap at all. Any shared cap reintroduces the shut-out at the
margin: two full parties would again exhaust it and lock the arbitrators
out. Only the two parties plus the panel may submit at all (#5180), so the
per-sender cap bounds the file absolutely: 2 parties + panel, times 25
entries, times the 8192-character text bound.
"""

from __future__ import annotations

import pytest

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

PARTY_A = "0xF1C83cd90e4d33F35BE73Dd57CaBa21Ea52D4584"
PARTY_B = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
ARB = "0x1111111111111111111111111111111111111111"  # placeholder arbitrator
ARB2 = "0x2222222222222222222222222222222222222222"


@pytest.fixture()
def contract(tmp_path):
    return DisputeResolutionContract(state_path=tmp_path / "disputes.json")


def _filed(contract) -> int:
    result = contract.file_dispute(
        agreement_id=0,
        respondent=PARTY_B,
        dispute_type="Payment",
        reason="test",
        evidence_hash="0xabc",
        sender_address=PARTY_A,
    )
    assert result["success"] is True
    return int(result["dispute_id"])


def _submit(contract, dispute_id, submitter, data="x" * 100):
    return contract.submit_evidence(
        dispute_id=dispute_id, evidence_type="transcript", evidence_data=data, submitter_address=submitter
    )


def _fill(contract, dispute_id, submitter, count):
    outcomes = []
    for _ in range(count):
        outcomes.append(_submit(contract, dispute_id, submitter))
    return outcomes


# ---------------------------------------------------------------- defect pins


def test_one_party_filling_places_does_not_shut_out_the_other(contract):
    """The audit's own test shape: one party fills its places entirely, the
    other party can still add."""
    dispute_id = _filed(contract)
    outcomes = _fill(contract, dispute_id, PARTY_A, 30)
    assert any(not o["success"] for o in outcomes), "party A never hit its own cap — the cap is not per sender"
    assert _submit(contract, dispute_id, PARTY_B)["success"] is True, "other party shut out"


def test_full_parties_do_not_shut_out_arbitrators(contract):
    """Arbitrators get their own places: both parties at their caps must not
    affect an arbitrator's capacity."""
    dispute_id = _filed(contract)
    _fill(contract, dispute_id, PARTY_A, 30)
    _fill(contract, dispute_id, PARTY_B, 30)
    assert _submit(contract, dispute_id, ARB)["success"] is True, "arbitrator shut out"


def test_sender_cannot_exceed_own_cap(contract):
    """The cap itself: one sender's entries are bounded — pre-fix a single
    party could carry 50 entries in one dispute."""
    dispute_id = _filed(contract)
    outcomes = _fill(contract, dispute_id, PARTY_A, 30)
    successes = [o for o in outcomes if o["success"]]
    refusals = [o for o in outcomes if not o["success"]]
    assert len(successes) < 30, "30 entries from one sender all accepted — no per-sender cap"
    assert refusals, "no refusal at all"


def test_per_sender_refusal_names_the_limit(contract):
    dispute_id = _filed(contract)
    last = None
    for _ in range(30):
        last = _submit(contract, dispute_id, PARTY_A)
        if not last["success"]:
            break
    assert last is not None and not last["success"]
    assert "25" in last["error"] or "per sender" in last["error"].lower() or "limit" in last["error"].lower()


def test_mixed_submissions_interleave_freely_under_caps(contract):
    """Defect-class pre-fix even though no sender is at fault: the shared
    50-entry cap blocks the 51st legitimate submission no matter who made
    the first 50 — three participants interleaving ordinary testimony run
    into a wall that has nothing to do with any of their own conduct."""
    dispute_id = _filed(contract)
    for _ in range(20):
        assert _submit(contract, dispute_id, PARTY_A)["success"] is True
        assert _submit(contract, dispute_id, PARTY_B)["success"] is True
        assert _submit(contract, dispute_id, ARB)["success"] is True


# ---------------------------------------------------------------- control pins


def test_each_party_can_use_its_own_places(contract):
    dispute_id = _filed(contract)
    for outcome in _fill(contract, dispute_id, PARTY_A, 25):
        assert outcome["success"] is True
    for outcome in _fill(contract, dispute_id, PARTY_B, 25):
        assert outcome["success"] is True


def test_arbitrators_each_have_their_own_places(contract):
    dispute_id = _filed(contract)
    for outcome in _fill(contract, dispute_id, ARB, 25):
        assert outcome["success"] is True
    assert _submit(contract, dispute_id, ARB2)["success"] is True
