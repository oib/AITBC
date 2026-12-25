"""#5315 (AUDIT-CONS-REMOVAL-PROOF-ACCEPTS-ONE-HONEST-SIGNATURE-1): strict
attestation-pair shape at the on-chain evidence gate.

Pre-fix `_verify_attestation_equivocation` checked only signature genuineness
plus set equality over attacker-controlled payload fields. Three independent
holes let honest attestations stand as double-sign proof:

1. naming the SAME hash in ``block_hash_a``/``block_hash_b`` collapses the
   expected set — one honest signature listed twice satisfies it;
2. nothing binds the pair to one height or to the record's height — two
   honest attestations from different heights pair;
3. the message reconstruction trusts each record's own ``chain_id`` — a
   signature genuinely made for another chain verifies here.

The local record gate (``_pair_shape_ok``) already checked all three; the
on-chain apply path never applied it. The fix arms strict shape checks via
the height-scoped chain parameter
``validator_deactivation_attestation_pair_shape_height`` — distinct named
hashes, per-attestation height coherence with the record, this-chain-only —
mirroring ``_pair_shape_ok`` exactly so the gates cannot diverge. Gap 2 (the
TTL reading the attacker-written record height) closes as a consequence:
the record height becomes the signed height.

Pins reproduce the audit's 7-row matrix verbatim at post-activation height,
plus pre-activation replay preservation and the TTL-evasion consequence pin.
"""

from __future__ import annotations

from sqlmodel import Session

from aitbc_chain.base_models import ChainParameter
from aitbc_chain.consensus.slashing import SlashingManager
from aitbc_chain.state.deactivation_evidence import verify_deactivation_evidence

from .test_deactivation_evidence_1263 import (
    ADDR,
    ADDR_KEY,
    HA,
    HB,
    V2,
    _attestation_record,
    _v2_payload,
)
from .test_validator_deactivation_1198 import _engine

CHAIN_ID = "test-chain"
ACTIVATION = 50
APPLY_POST = 100  # >= activation → strict
APPLY_PRE = 49  # < activation → legacy verdicts

OTHER_KEY = "0x" + "77" * 32

PARAM = "validator_deactivation_attestation_pair_shape_height"


def _session(tmp_path, *, armed: bool = True) -> Session:
    session = Session(_engine(tmp_path))
    if armed:
        session.add(ChainParameter(chain_id=CHAIN_ID, parameter=PARAM, value=str(ACTIVATION), applied_height=0))
    session.commit()
    return session


def _record_event(
    mgr: SlashingManager,
    attestations: list[dict],
    *,
    hash_a: str,
    hash_b: str,
    height: int = 11,
) -> None:
    """Record one attestation-equivocation event with attacker-controlled
    naming — exactly the freedom the evidence submitter has on-chain."""
    mgr.record_attestation_equivocation(
        validator_address=ADDR,
        height=height,
        round_number=None,
        block_hash_a=hash_a,
        block_hash_b=hash_b,
        proposer=V2,
        attestations=attestations,
    )


def _att(height: int = 11, block_hash: str = HA, key: str = ADDR_KEY, chain_id: str = CHAIN_ID) -> dict:
    return _attestation_record(key, block_hash, height=height, round_in_payload=False, request_round=None, chain_id=chain_id)


def _verify(payload, session, block_height):
    return verify_deactivation_evidence(
        payload,
        chain_id=CHAIN_ID,
        validator_addr=payload["validator_address"],
        evidence_hash=payload["evidence_hash"],
        session=session,
        block_height=block_height,
    )


def _payload_for(attestations: list[dict], *, hash_a: str, hash_b: str, height: int = 11) -> dict:
    mgr = SlashingManager()
    _record_event(mgr, attestations, hash_a=hash_a, hash_b=hash_b, height=height)
    return _v2_payload(mgr, ADDR)


# --------------------------------------------------------------------------
# The audit's matrix at post-activation height — rows 1-4 must now REJECT
# --------------------------------------------------------------------------


def test_row1_one_honest_signature_listed_twice_rejected(tmp_path):
    """The collapse: same hash named twice, one genuine signature enough."""
    payload = _payload_for([_att(block_hash=HA), _att(block_hash=HA)], hash_a=HA, hash_b=HA)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is not None


def test_row2_two_honest_signatures_two_heights_rejected(tmp_path):
    payload = _payload_for([_att(height=11, block_hash=HA), _att(height=12, block_hash=HB)], hash_a=HA, hash_b=HB, height=11)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is not None


def test_row3_one_signature_this_chain_one_other_chain_rejected(tmp_path):
    payload = _payload_for(
        [_att(block_hash=HA, chain_id=CHAIN_ID), _att(block_hash=HB, chain_id="other-chain")],
        hash_a=HA,
        hash_b=HB,
    )
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is not None


def test_row4_both_signatures_other_chain_rejected(tmp_path):
    payload = _payload_for(
        [_att(block_hash=HA, chain_id="other-chain"), _att(block_hash=HB, chain_id="other-chain")],
        hash_a=HA,
        hash_b=HB,
    )
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is not None


# --------------------------------------------------------------------------
# Controls — verdicts must NOT flip
# --------------------------------------------------------------------------


def test_control_real_pair_still_accepted(tmp_path):
    """A genuine equivocation — same height, two hashes, this chain — is the
    slashable offense and must keep writing markers."""
    payload = _payload_for([_att(block_hash=HA), _att(block_hash=HB)], hash_a=HA, hash_b=HB)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is None


def test_control_wrong_signer_still_rejected(tmp_path):
    payload = _payload_for([_att(block_hash=HA), _att(block_hash=HB, key=OTHER_KEY)], hash_a=HA, hash_b=HB)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_POST) is not None


# --------------------------------------------------------------------------
# Pre-activation replay preservation — rows 1-4 keep historical verdicts
# --------------------------------------------------------------------------


def test_pre_activation_row1_still_accepted(tmp_path):
    """Below the activation height the lax verdict is consensus truth — a
    chain already carrying such markers replays byte-identically."""
    payload = _payload_for([_att(block_hash=HA), _att(block_hash=HA)], hash_a=HA, hash_b=HA)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_PRE) is None


def test_pre_activation_row2_still_accepted(tmp_path):
    payload = _payload_for([_att(height=11, block_hash=HA), _att(height=12, block_hash=HB)], hash_a=HA, hash_b=HB, height=11)
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_PRE) is None


def test_pre_activation_row4_still_accepted(tmp_path):
    payload = _payload_for(
        [_att(block_hash=HA, chain_id="other-chain"), _att(block_hash=HB, chain_id="other-chain")],
        hash_a=HA,
        hash_b=HB,
    )
    with _session(tmp_path) as session:
        assert _verify(payload, session, APPLY_PRE) is None


def test_param_absent_is_legacy(tmp_path):
    """Parameter never armed: strict checks stay dormant at any height."""
    payload = _payload_for([_att(block_hash=HA), _att(block_hash=HA)], hash_a=HA, hash_b=HA)
    with _session(tmp_path, armed=False) as session:
        assert _verify(payload, session, APPLY_POST) is None


# --------------------------------------------------------------------------
# Gap 2 consequence pin — TTL evasion by record-height rewrite dies
# --------------------------------------------------------------------------


def test_ttl_evasion_by_height_rewrite_closed(tmp_path):
    """Pre-fix the TTL read the attacker-written record height: genuinely
    stale evidence (signed height 11, TTL-expired at apply 100 under a
    50-block TTL) was re-freshened by rewriting the record's height field.
    Post-fix the record height must equal the signed height, so the rewrite
    itself rejects the evidence — the evasion shape and the honest-expiry
    shape are the same rejection."""
    session = Session(_engine(tmp_path))
    session.add(ChainParameter(chain_id=CHAIN_ID, parameter=PARAM, value=str(ACTIVATION), applied_height=0))
    session.add(
        ChainParameter(chain_id=CHAIN_ID, parameter="validator_deactivation_evidence_ttl_blocks", value="50", applied_height=0)
    )
    session.commit()
    # attestations genuinely signed at height 11, record claims fresh height 90
    payload = _payload_for([_att(height=11, block_hash=HA), _att(height=11, block_hash=HB)], hash_a=HA, hash_b=HB, height=90)
    assert _verify(payload, session, APPLY_POST) is not None
    session.close()


def test_honest_pair_record_height_matches_signed_accepted(tmp_path):
    """The positive half of the height binding: signed height == record
    height == within-TTL verifies cleanly post-activation."""
    session = Session(_engine(tmp_path))
    session.add(ChainParameter(chain_id=CHAIN_ID, parameter=PARAM, value=str(ACTIVATION), applied_height=0))
    session.add(
        ChainParameter(chain_id=CHAIN_ID, parameter="validator_deactivation_evidence_ttl_blocks", value="50", applied_height=0)
    )
    session.commit()
    payload = _payload_for([_att(height=90, block_hash=HA), _att(height=90, block_hash=HB)], hash_a=HA, hash_b=HB, height=90)
    assert _verify(payload, session, APPLY_POST) is None
    session.close()
