"""#5208 pins: every stored dispute field is length-bounded, and open
filings per wallet are capped (AUDIT-BN-DISPUTE-SIZE-OTHER-FIELDS-1).

Pre-fix the 8192-character limit applied to the evidence text only. The
evidence type, the evidence hash and the filing reason were stored in the
same state file without any limit — 1 MB accepted per field per request —
and any wallet could file without bound where the agreement gate is off.
Done-when: length limits for type, hash and reason; a limit on open
disputes per wallet (the agreement check itself is an operator config, not
code); tests for each field.

Bounds (written down): type 128 chars (a category label), hash 256 (hex
digests and content identifiers — a sha512 hex digest with the 0x prefix is
130), filing reason 2048 (testimony summary; artifacts belong behind the
hash like evidence), open filings per initiator 10.
"""

from __future__ import annotations

import pytest

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

PARTY_A = "0xF1C83cd90e4d33F35BE73Dd57CaBa21Ea52D4584"
PARTY_B = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"


@pytest.fixture()
def contract(tmp_path):
    return DisputeResolutionContract(state_path=tmp_path / "disputes.json")


def _file(contract, sender=PARTY_A, reason="test", evidence_hash="0xabc", agreement_id=0):
    return contract.file_dispute(
        agreement_id=agreement_id,
        respondent=PARTY_B,
        dispute_type="Payment",
        reason=reason,
        evidence_hash=evidence_hash,
        sender_address=sender,
    )


def _filed(contract) -> int:
    result = _file(contract)
    assert result["success"] is True
    return int(result["dispute_id"])


# ---------------------------------------------------------------- defect pins


def test_oversized_evidence_type_refused(contract):
    dispute_id = _filed(contract)
    result = contract.submit_evidence(
        dispute_id=dispute_id, evidence_type="t" * 200, evidence_data="x", submitter_address=PARTY_A
    )
    assert result["success"] is False, "1-MB-class evidence type accepted"
    assert "type" in result["error"].lower() or "limit" in result["error"].lower()


def test_oversized_evidence_hash_refused_on_submission(contract):
    dispute_id = _filed(contract)
    result = contract.submit_evidence(
        dispute_id=dispute_id,
        evidence_type="transcript",
        evidence_data="x",
        submitter_address=PARTY_A,
        evidence_hash="h" * 1000,
    )
    assert result["success"] is False, "oversized evidence hash accepted"
    assert "hash" in result["error"].lower() or "limit" in result["error"].lower()


def test_oversized_filing_reason_refused(contract):
    result = _file(contract, reason="r" * 3000)
    assert result["success"] is False, "oversized filing reason accepted"
    assert "reason" in result["error"].lower() or "limit" in result["error"].lower()


def test_oversized_filing_evidence_hash_refused(contract):
    result = _file(contract, evidence_hash="h" * 1000)
    assert result["success"] is False, "oversized filing evidence hash accepted"
    assert "hash" in result["error"].lower() or "limit" in result["error"].lower()


def test_open_disputes_per_wallet_capped(contract):
    """Any-wallet filing is the fleet reality where the agreement gate is
    off — the cap bounds what one wallet can pile up regardless."""
    last = None
    for i in range(15):
        last = _file(contract, agreement_id=i)
        if not last["success"]:
            break
    assert last is not None and last["success"] is False, "15 open filings by one wallet all accepted"
    assert "open" in last["error"].lower() or "limit" in last["error"].lower() or "maximum" in last["error"].lower()


# ---------------------------------------------------------------- control pins


def test_normal_fields_accepted(contract):
    dispute_id = _filed(contract)
    result = contract.submit_evidence(
        dispute_id=dispute_id,
        evidence_type="transcript",
        evidence_data="x",
        submitter_address=PARTY_A,
        evidence_hash="0x" + "ab" * 32,
    )
    assert result["success"] is True


def test_reasonable_reason_accepted(contract):
    assert (
        _file(contract, reason="The delivered output does not match the agreed specification in several ways.")["success"]
        is True
    )


def test_different_wallets_each_have_their_own_filing_places(contract):
    other = "0x9999999999999999999999999999999999999999"
    for i in range(10):
        assert _file(contract, agreement_id=i)["success"] is True, f"filing {i} refused"
    # the cap is per initiator — a different wallet still files fine
    assert _file(contract, sender=other, agreement_id=100)["success"] is True


def test_closed_disputes_do_not_count_against_the_cap(contract):
    """A wallet with a history of resolved disputes is not a spammer — only
    open filings count. Resolution is driven through the real arbitration
    path (the placeholder panel votes) so no test-private state shortcut
    decides what 'closed' means."""
    arbs = [
        "0x1111111111111111111111111111111111111111",
        "0x2222222222222222222222222222222222222222",
        "0x3333333333333333333333333333333333333333",
    ]
    for i in range(9):
        result = _file(contract, agreement_id=i)
        assert result["success"] is True
        dispute_id = int(result["dispute_id"])
        for arb in arbs:
            vote = contract.submit_arbitration_vote(
                dispute_id=dispute_id,
                vote_in_favor_of_initiator=True,
                confidence=100,
                reasoning=f"ruling {i}",
                arbitrator_address=arb,
            )
            assert vote["success"] is True, vote
        assert contract.disputes[dispute_id].status.value == "resolved"
    for i in range(9):
        assert _file(contract, agreement_id=100 + i)["success"] is True, f"filing {i} after closure refused"
