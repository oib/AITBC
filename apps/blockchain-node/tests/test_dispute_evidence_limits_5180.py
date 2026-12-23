"""#5180 pins: dispute evidence is bounded and party-only
(AUDIT-BN-DISPUTE-EVIDENCE-NO-LIMIT-1).

Pre-fix any wallet — no funds, no part in the agreement — could attach
evidence of any size to any open dispute, 20 entries of 1 MB per minute per
caller, all kept in one state file rewritten in full on every change.
Done-when: a stranger is refused, and a text over the limit is refused with
a clear message. Arbitrators keep submission rights — a closed authorized
set, attributable, and legitimately attaching material they requested;
their judgment channel stays ``verify_evidence``.
"""

from __future__ import annotations

import pytest

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

PARTY_A = "0xF1C83cd90e4d33F35BE73Dd57CaBa21Ea52D4584"
PARTY_B = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
STRANGER = "0x9999999999999999999999999999999999999999"
ARB = "0x1111111111111111111111111111111111111111"  # placeholder arbitrator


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


# ---------------------------------------------------------------- defect pins


def test_stranger_is_refused(contract):
    """Done-when 1: a wallet that is neither party nor arbitrator is refused."""
    dispute_id = _filed(contract)
    result = _submit(contract, dispute_id, STRANGER)
    assert result["success"] is False
    assert "party" in result["error"].lower() or "arbitrator" in result["error"].lower()


def test_oversized_evidence_refused_with_clear_message(contract):
    """Done-when 2: over-limit text refuses — with the limit named in the
    message so the caller learns the contract, not just the refusal."""
    dispute_id = _filed(contract)
    result = _submit(contract, dispute_id, PARTY_A, data="x" * 9000)
    assert result["success"] is False
    assert "8192" in result["error"] or "limit" in result["error"].lower()


def test_per_dispute_entry_count_bounded(contract):
    """The count dimension: even a party cannot grow the state file without
    bound — entries per dispute are capped."""
    dispute_id = _filed(contract)
    last = None
    for _ in range(60):
        last = _submit(contract, dispute_id, PARTY_A)
        if not last["success"]:
            break
    assert last is not None and last["success"] is False, "60 uncapped entries accepted"
    assert "entries" in last["error"].lower() or "limit" in last["error"].lower()


# ---------------------------------------------------------------- control pins


def test_initiator_can_submit(contract):
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, PARTY_A)["success"] is True


def test_respondent_can_submit(contract):
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, PARTY_B)["success"] is True


def test_arbitrator_can_submit(contract):
    """Design decision: arbitrators keep submission rights — a closed
    authorized set whose submissions are attributable."""
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, ARB)["success"] is True


def test_party_check_is_case_insensitive(contract):
    """Addresses compare canonically — a lowercased party is still the party."""
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, PARTY_A.lower())["success"] is True


def test_at_limit_accepted(contract):
    """Boundary: exactly 8192 chars passes — the limit bites above, not at."""
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, PARTY_A, data="x" * 8192)["success"] is True


def test_over_limit_by_one_refused(contract):
    dispute_id = _filed(contract)
    assert _submit(contract, dispute_id, PARTY_A, data="x" * 8193)["success"] is False
