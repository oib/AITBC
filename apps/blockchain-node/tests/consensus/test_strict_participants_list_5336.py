"""#5336 AUDIT-CONS-STATUS-GUARD-OLD-LIST-1 — strict-era participants list counts
chain removals everywhere the votes and turns do.

get_consensus_participants fed four consumers — status endpoint, quorum_health
and its below-quorum alarm, the deactivation floor guard, the maker's vote
counting — from the legacy switch-gated list, so a chain-removed validator
still counted with the strict vote rule on and the slashing switch off. The
done-when matrix: in the strict era these places use the same list as the
votes and turns; the test compares status, alarm and guard with the switch on
and off after a removal — the auditor's measured table is the pin.
"""

from __future__ import annotations

import json
from datetime import datetime, UTC

import pytest
from sqlmodel import Session

from aitbc_chain.base_models import Block, ValidatorDeactivation
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole

from .test_validator_deactivation_1198 import _engine

CHAIN = "chain-5336"
ADDRS = ["0x" + c * 40 for c in ("11", "22", "33", "44")]
HEAD = 20


def _poa() -> MultiValidatorPoA:
    poa = MultiValidatorPoA(CHAIN)
    for addr in ADDRS:
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _session(tmp_path, removals: int) -> Session:
    """Scratch chain state: head at HEAD, ``removals`` validators deactivated
    at height 10 (in the parent state of every strict height here)."""
    session = Session(_engine(tmp_path))
    session.add(
        Block(
            chain_id=CHAIN,
            height=HEAD,
            hash="0x" + "ab" * 32,
            parent_hash="0x" + "00" * 32,
            timestamp=datetime.now(UTC),
            proposer=ADDRS[0],
        )
    )
    for i in range(removals):
        session.add(
            ValidatorDeactivation(
                chain_id=CHAIN,
                validator_address=ADDRS[1 + i],
                evidence_hash="0x" + "ee" * 32,
                deactivation_tx_hash=f"tx-{i}",
                block_height=10,
            )
        )
    session.commit()
    return session


def _wire(poa: MultiValidatorPoA, session: Session) -> None:
    poa._chain_state_session_factory = lambda: session


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a} for a in ADDRS]))
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 1)  # strict era everywhere here
    yield


def _matrix(tmp_path, removals: int, switch: bool, monkeypatch) -> dict:
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", switch)
    poa = _poa()
    _wire(poa, _session(tmp_path, removals))
    participants = poa.get_consensus_participants()
    health = poa.quorum_health()
    # guard: would the floor refuse deactivating one more active validator?
    victim = next(a for a in ADDRS if a in participants)
    guard_refuses = poa._deactivation_floor_refuses(victim)
    strict_set = poa.strict_certificate_validator_set(HEAD + 1)
    return {
        "participants": participants,
        "active": health["active"],
        "required": health["required"],
        "below_quorum": health["below_quorum"],
        "guard_refuses": guard_refuses,
        "strict_set": strict_set,
    }


# ── the auditor's measured matrix, now as the post-fix target ─────────────


# 1 removal, switch OFF — the pre-fix failure row: participants must drop the
# removed validator exactly as the strict vote list does.
def test_one_removal_switch_off_counts_like_the_votes(tmp_path, monkeypatch):
    m = _matrix(tmp_path, 1, False, monkeypatch)
    assert ADDRS[1] not in m["participants"]
    assert len(m["participants"]) == 3
    assert m["active"] == 3
    # the participants list IS the strict vote list's membership here
    assert {a.lower() for a in m["participants"]} == {a.lower() for a in m["strict_set"]}
    # guard refuses switching off one more: 3 active, floor at required
    assert m["guard_refuses"] is True


# 1 removal, switch ON — the already-correct row must be unchanged.
def test_one_removal_switch_on_unchanged(tmp_path, monkeypatch):
    m = _matrix(tmp_path, 1, True, monkeypatch)
    assert len(m["participants"]) == 3
    assert m["guard_refuses"] is True
    assert m["below_quorum"] is False


# 2 removals, switch OFF — the alarm must fire: 2 active against the static
# configured quorum. Pre-fix the stale list showed 4 active and stayed silent.
def test_two_removals_switch_off_the_alarm_fires(tmp_path, monkeypatch):
    m = _matrix(tmp_path, 2, False, monkeypatch)
    assert m["active"] == 2
    assert m["below_quorum"] is True
    assert m["guard_refuses"] is True


# 2 removals, switch ON — unchanged correct behavior.
def test_two_removals_switch_on_unchanged(tmp_path, monkeypatch):
    m = _matrix(tmp_path, 2, True, monkeypatch)
    assert m["active"] == 2
    assert m["below_quorum"] is True


# legacy era — strict unarmed, switch off: byte-identical pre-fix behavior,
# the removal does NOT count in the participants list.
def test_legacy_era_strict_unarmed_byte_identical(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
    m = _matrix(tmp_path, 1, False, monkeypatch)
    assert ADDRS[1] in m["participants"]
    assert len(m["participants"]) == 4


# the status surface reads the same list — pin the transitive convergence at
# the level the endpoint consumes it (the endpoint itself is a thin pass-through).
def test_status_level_numbers_match_the_vote_reality(tmp_path, monkeypatch):
    m = _matrix(tmp_path, 1, False, monkeypatch)
    # what /consensus/status reports as active_validators is len(participants)
    assert len(m["participants"]) == len(m["strict_set"]) == 3
