"""#5312 — making and checking blocks use one and the same turn list.

The audited halt: production's rotation filtered the local evidence-driven
``is_active`` flip, while import validation builds a fresh settings-only
instance that never sees it — so even when every node agreed who was off,
the maker of a block refused its own block on import and the chain stopped.
A turn list that decides which blocks are accepted must depend only on
shared state: settings (deployment-uniform) and chain-carried deactivation
markers. Local evidence state never enters it.

Pins:
- p1 the core invariant: a local flip does not change the rotation at any
  height — making-list is uniform pre/post flip (pre-fix red: the rotation
  shrank the moment the flip landed);
- p2 making == checking: the production rotation equals the fresh
  settings-only instance's rotation at every height — literally the two
  lists the audit showed diverging (pre-fix red);
- p3 a correctly-scheduled block from a locally-off validator validates —
  the vote layer, not the rotation, carries the penalty (pre-fix red);
- p4 control: chain-carried deactivation markers still exclude when armed —
  the consensus exclusion path is intact (green both ways);
- p5 control: non-validator roles never rotate (green both ways);
- p6 anti-halt: even with every validator locally flipped off, the rotation
  still answers — local evidence can no longer stop the chain (pre-fix red:
  the empty active set returned None).
"""

from __future__ import annotations

import pytest
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole

A = "0x1111111111111111111111111111111111111111"
B = "0x2222222222222222222222222222222222222222"
C = "0x3333333333333333333333333333333333333333"
D = "0x4444444444444444444444444444444444444444"


@pytest.fixture(autouse=True)
def _unarmed(monkeypatch):
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)


def _poa(members=(A, B, C, D), chain="chain-5312") -> MultiValidatorPoA:
    poa = MultiValidatorPoA(chain)
    for addr in members:
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _rotation(poa: MultiValidatorPoA) -> list[str | None]:
    return [poa.select_proposer(h) for h in range(100, 112)]


def test_p1_local_flip_does_not_change_the_rotation():
    poa = _poa()
    before = _rotation(poa)
    poa.validators[B].is_active = False  # the evidence flip, directly
    after = _rotation(poa)
    assert after == before, "the making-list must not depend on local evidence state"
    assert B in after, "the flipped validator keeps its slots — round-advance covers genuine death"


def test_p2_making_list_equals_checking_list():
    live = _poa()
    live.validators[B].is_active = False
    checking = _poa(chain="chain-5312-fresh")  # the import side: settings-only, all active
    assert _rotation(live) == _rotation(checking), (
        "production and import validation must rotate over the same set — the divergence was the halt"
    )


def test_p3_scheduled_block_from_locally_off_validator_validates():
    poa = _poa()
    poa.validators[B].is_active = False
    # find a height whose slot belongs to B under the uniform rotation
    height = next(h for h in range(100, 120) if poa.select_proposer(h) == B)

    class _B:  # minimal block shape validate_block reads
        def __init__(self):
            self.height = height
            self.proposer = B
            self.signature = None
            self.timestamp = None

    poa._require_block_signatures = False
    # membership/role/schedule path only: no parent timestamp -> no round check,
    # the is_active refusal was the only thing standing between B and acceptance.
    assert poa.validate_block(_B(), B) is True


def test_p4_chain_markers_still_exclude_when_armed(monkeypatch):
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", True)
    poa = _poa()
    assert B in _rotation(poa)
    # seed a marker row the reader can find: patch the reader itself — the
    # marker machinery has its own pins elsewhere; this pin's subject is that
    # select_proposer still honors its output.
    monkeypatch.setattr(poa, "_chain_deactivated_addresses", lambda upto: frozenset({B.lower()}))
    assert B not in _rotation(poa), "chain-carried exclusion must survive — it is the sound penalty channel"


def test_p5_non_validator_roles_never_rotate():
    poa = _poa()
    poa.validators[B].role = ValidatorRole.STANDBY
    assert B not in _rotation(poa)


def test_p6_all_flipped_off_the_rotation_still_answers():
    poa = _poa()
    for addr in (A, B, C, D):
        poa.validators[addr].is_active = False
    assert all(poa.select_proposer(h) is not None for h in range(100, 108)), (
        "local evidence must never be able to stop the chain — the drill-1 halt class is dead"
    )
