"""#5313 — vote_equivocation events are height-scoped, not round-scoped.

Legacy records stored the PBFT vote-store round in ``block_height``, so
``slashing_max_events_per_height`` and the #2130 gate treated every round-0
double vote as one height forever. New events carry ``sequence_number`` as
``block_height`` and the vote round in ``round_number``; legacy mis-storage
is resolved at bucket/TTL time via ``_double_sign_bucket_height``.
"""

from __future__ import annotations

import hashlib
import json
import time

import pytest
from aitbc.crypto.consensus_signing import sign_consensus_message
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTMessage, PBFTMessageType
from aitbc_chain.consensus.pbft_vote_signature import pbft_vote_preimage
from aitbc_chain.consensus.slashing import SlashingManager, _double_sign_bucket_height

from .test_deactivation_evidence_1263 import ADDR, ADDR_KEY, HA, HB

CHAIN = "ve-height-5313"
H = 500
KEYS = {ADDR: ADDR_KEY}


def _signed_vote_dict(key: str, sender: str, block_hash: str, *, vote_round: int, seq: int) -> dict:
    digest = hashlib.sha256(f"{block_hash}:{seq}:{vote_round}".encode()).hexdigest()
    signed = {
        "message_type": "prepare",
        "sender": sender,
        "view_number": vote_round,
        "sequence_number": seq,
        "digest": digest,
    }
    return {
        **signed,
        "block_hash": block_hash,
        "signature": sign_consensus_message(pbft_vote_preimage(signed, CHAIN), key),
    }


def _signed_prepare(validator: str, block_hash: str, seq: int, view: int = 0) -> PBFTMessage:
    body = _signed_vote_dict(KEYS[validator], validator, block_hash, vote_round=view, seq=seq)
    return PBFTMessage(
        message_type=PBFTMessageType.PREPARE,
        sender=validator,
        view_number=view,
        sequence_number=seq,
        digest=body["digest"],
        signature=body["signature"],
        timestamp=time.time(),
        block_hash=block_hash,
    )


def _mv() -> MultiValidatorPoA:
    m = MultiValidatorPoA(CHAIN, load_state=False)
    m.add_validator(ADDR, 1000.0)
    m.validators[ADDR].role = ValidatorRole.VALIDATOR
    m.save_state = lambda *a, **k: True  # type: ignore[method-assign]
    return m


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "slashing_max_events_per_height", 8)
    monkeypatch.setattr(settings, "equivocation_verify_before_record", False)


def test_twelve_double_votes_at_twelve_heights_record_more_than_eight():
    """Auditor repro: 12 sequences should not collapse to the round-0 height bucket."""
    m = _mv()
    validator = ADDR
    view = 0
    for i in range(12):
        b_a = hashlib.sha256(f"a{i}".encode()).hexdigest()
        b_b = hashlib.sha256(f"b{i}".encode()).hexdigest()
        seq = H + 100 + i
        m.record_prepare(validator, b_a, view, message=_signed_prepare(validator, b_a, seq, view))
        m.record_prepare(validator, b_b, view, message=_signed_prepare(validator, b_b, seq, view))
    events = [e for e in m._slashing_manager.slashing_events if json.loads(e.evidence).get("kind") == "vote_equivocation"]
    heights = sorted({e.block_height for e in events})
    assert len(events) == 12
    assert len(heights) == 12
    assert all(h >= H + 100 for h in heights)


def test_vote_equivocation_event_sets_height_and_round():
    mgr = SlashingManager()
    m1 = _signed_vote_dict(ADDR_KEY, ADDR, HA, vote_round=2, seq=42)
    m2 = _signed_vote_dict(ADDR_KEY, ADDR, HB, vote_round=2, seq=42)
    event = mgr.vote_equivocation_event(ADDR, 2, "prepare", m1, m2)
    assert event.block_height == 42
    assert event.round_number == 2
    ep = json.loads(event.evidence)
    assert ep["sequence"] == 42
    assert ep["view"] == 2


def test_legacy_mis_storage_resolves_bucket_height():
    mgr = SlashingManager()
    m1 = _signed_vote_dict(ADDR_KEY, ADDR, HA, vote_round=0, seq=901)
    m2 = _signed_vote_dict(ADDR_KEY, ADDR, HB, vote_round=0, seq=901)
    event = mgr.vote_equivocation_event(ADDR, 0, "prepare", m1, m2)
    event.round_number = None
    event.block_height = 0
    assert _double_sign_bucket_height(event) == 901
