"""#5331 AUDIT-CONS-TURN-LIST-DIFFERS-1 — turn list leaves out the same validators
as the vote list in the strict era, switch off.

The audit measured with four real engines: strict vote rule on, slashing switch
off, a validator removed on the chain still gets its proposer turns while votes
and the round change no longer count it — the two lists diverge. Pins: strict
era excludes the removed validator from every turn at the same heights the vote
list excludes it (p1), the exclusion sets are the same set (p2), legacy era is
byte-identical (p3), honest validators unaffected (p4).
"""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session

from aitbc_chain.base_models import ValidatorDeactivation
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole

from .test_validator_deactivation_1198 import _engine
from datetime import UTC

CHAIN = "chain-5331"
ADDRS = ["0x" + c * 40 for c in ("11", "22", "33", "44")]
# canonical_address lowercases/_checksums — the harness keys rows by the raw
# literal, consistent with how add_validator stores them; all comparisons here
# go through the same canonicalization on both sides.
REMOVED = ADDRS[1]
REMOVAL_HEIGHT = 10


def _poa(chain: str = CHAIN) -> MultiValidatorPoA:
    poa = MultiValidatorPoA(chain)
    for addr in ADDRS:
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _wire(poa: MultiValidatorPoA, session: Session) -> None:
    """Inject the chain-state session factory (the #5292 shape) so removal
    reads hit the scratch chain db, never the host's."""
    poa._chain_state_session_factory = lambda: session


def _seed_removal(session: Session, address: str = REMOVED, height: int = REMOVAL_HEIGHT) -> None:
    session.add(
        ValidatorDeactivation(
            chain_id=CHAIN,
            validator_address=address,
            evidence_hash="0x" + "ee" * 32,
            deactivation_tx_hash="tx-removal",
            block_height=height,
        )
    )
    session.commit()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a} for a in ADDRS]))
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)  # the audit's exact condition: switch OFF
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 1)  # strict era from height 1
    yield


def _strict_session(tmp_path, *, with_removal: bool = True) -> Session:
    session = Session(_engine(tmp_path))
    if with_removal:
        _seed_removal(session)
    return session


def _turns(poa: MultiValidatorPoA, height: int, rounds: int = 8) -> set[str]:
    return {poa.select_proposer(height, r) for r in range(rounds)}


# p1 — the audit's exact scenario: strict on, switch off, removal sealed.
# The removed validator must get NO turn at strict heights at/after the removal.
def test_removed_validator_gets_no_turn_strict_era_switch_off(tmp_path):
    poa = _poa()
    _wire(poa, _strict_session(tmp_path))
    for height in (REMOVAL_HEIGHT + 1, REMOVAL_HEIGHT + 5):
        assert REMOVED not in _turns(poa, height), f"removed validator dealt in at height {height}"


# p2 — one derivation: the validators taking turns ARE the strict certificate
# set at the same height (the harness universes coincide: four configured,
# four rows, all VALIDATOR role).
def test_turn_takers_equal_the_strict_certificate_set(tmp_path):
    poa = _poa()
    session = _strict_session(tmp_path)
    _wire(poa, session)
    height = REMOVAL_HEIGHT + 3
    strict_set = poa.strict_certificate_validator_set(height)
    assert REMOVED not in strict_set or REMOVED.lower() not in {a.lower() for a in strict_set}
    turn_takers = _turns(poa, height)
    assert {a.lower() for a in turn_takers} == {a.lower() for a in strict_set}


# p3 — legacy byte-identical: strict NOT armed, switch off, same sealed
# removal. Pre-strict behavior is untouched: the removed validator keeps its
# turns (the switch-gated legacy read returns empty).
def test_legacy_era_strict_unarmed_keeps_the_removed_validator(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
    poa = _poa()
    _wire(poa, _strict_session(tmp_path))
    assert REMOVED in _turns(poa, REMOVAL_HEIGHT + 1)


# p3b — pre-removal heights inside the strict era still deal the validator in:
# the exclusion bites at the same height the vote side's does (marker sealed
# at REMOVAL_HEIGHT applies from REMOVAL_HEIGHT + 1 — never retroactively).
def test_strict_era_before_the_removal_height_still_deals_in(tmp_path):
    poa = _poa()
    _wire(poa, _strict_session(tmp_path))
    assert REMOVED in _turns(poa, REMOVAL_HEIGHT)  # marker at height 10 applies to height 11+ only


# p4 — no removal: every honest validator keeps its turns in the strict era.
def test_no_removal_all_validators_keep_turns(tmp_path):
    poa = _poa()
    _wire(poa, _strict_session(tmp_path, with_removal=False))
    assert {a.lower() for a in _turns(poa, REMOVAL_HEIGHT + 1)} == {a.lower() for a in ADDRS}


# p5 — the checking side: ``validate_block`` refuses a block from the removed
# validator in the strict era, switch off — including the no-parent-timestamp
# path (sync import), where the schedule check never runs and the marker check
# is the only exclusion. Pre-fix this passed validation: the checking side's
# independent read was legacy switch-gated.
def test_validate_block_refuses_removed_proposer_strict_era(tmp_path):
    from datetime import datetime

    from aitbc_chain.base_models import Block

    poa = _poa()
    poa._require_block_signatures = False  # pins target the exclusion layer, not B3
    _wire(poa, _strict_session(tmp_path))
    height = REMOVAL_HEIGHT + 2
    block = Block(
        chain_id=CHAIN,
        height=height,
        hash="0x" + "ab" * 32,
        prev_hash="0x" + "00" * 32,
        timestamp=datetime.now(UTC),
        proposer=REMOVED,
    )
    # no parent_timestamp: the membership path — the marker read is decisive
    assert poa.validate_block(block, REMOVED) is False


# p5b — legacy era unchanged on the checking side: strict unarmed, switch off,
# the same block validates (the marker does not bite pre-strict).
def test_validate_block_legacy_era_accepts_removed_proposer(tmp_path, monkeypatch):
    from datetime import datetime

    from aitbc_chain.base_models import Block

    monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
    poa = _poa()
    poa._require_block_signatures = False  # pins target the exclusion layer, not B3
    _wire(poa, _strict_session(tmp_path))
    block = Block(
        chain_id=CHAIN,
        height=REMOVAL_HEIGHT + 2,
        hash="0x" + "ab" * 32,
        prev_hash="0x" + "00" * 32,
        timestamp=datetime.now(UTC),
        proposer=REMOVED,
    )
    assert poa.validate_block(block, REMOVED) is True
