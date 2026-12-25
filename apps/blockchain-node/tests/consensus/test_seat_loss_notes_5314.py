"""#5314: advisory-only DOUBLE_SIGN notes must not count toward seat loss."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.slashing import SlashingCondition

A = "0x1111111111111111111111111111111111111111"
B = "0x2222222222222222222222222222222222222222"
C = "0x3333333333333333333333333333333333333333"
D = "0x4444444444444444444444444444444444444444"


def _hx(label: str) -> str:
    return "0x" + hashlib.sha256(label.encode()).hexdigest()


def _poa() -> MultiValidatorPoA:
    poa = MultiValidatorPoA("chain-5314-seat-notes")
    for addr in (A, B, C, D):
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _msg(sender: str, block_hash: str, seq: int, view: int) -> SimpleNamespace:
    return SimpleNamespace(
        message_type=SimpleNamespace(value="prepare"),
        sender=sender,
        view_number=view,
        sequence_number=seq,
        digest=hashlib.sha256(f"{block_hash}:{seq}:{view}".encode()).hexdigest(),
        block_hash=block_hash,
        signature="0x" + "11" * 65,
    )


def test_advisory_notes_do_not_count_toward_deactivation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin audit repro e5: two proof-less notes + one levied double-sign keeps the seat."""
    monkeypatch.setattr(settings, "consensus_byzantine_threshold", 3)
    monkeypatch.setattr(settings, "slashing_max_events_per_height", 8)
    poa = _poa()
    for i in range(2):
        poa.record_attestation_equivocation(A, 30_000 + i, 1, _hx(f"x{i}"), _hx(f"y{i}"), A, persist=False)

    assert poa._slashing_manager.get_validator_slash_count(A, SlashingCondition.DOUBLE_SIGN) == 0

    seq = 10_001
    view = 0
    poa.record_prepare(A, _hx("a"), view, message=_msg(A, _hx("a"), seq, view))
    poa.record_prepare(A, _hx("b"), view, message=_msg(A, _hx("b"), seq, view))

    assert poa._slashing_manager.get_validator_slash_count(A, SlashingCondition.DOUBLE_SIGN) == 1
    assert poa.validators[A].is_active is True
    assert len(poa.get_consensus_participants()) == 4


def test_many_advisory_notes_alone_never_deactivate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "consensus_byzantine_threshold", 3)
    poa = _poa()
    for i in range(65):
        poa.record_attestation_equivocation(A, 30_000 + i, 1, _hx(f"x{i}"), _hx(f"y{i}"), A, persist=False)

    assert poa._slashing_manager.get_validator_slash_count(A, SlashingCondition.DOUBLE_SIGN) == 0
    assert poa.validators[A].is_active is True
