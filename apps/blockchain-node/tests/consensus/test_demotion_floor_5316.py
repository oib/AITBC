"""#5316 (AUDIT-CONS-STAKE-DEMOTION-BYPASSES-QUORUM-FLOOR-1): the stake
demotion goes through the #2158 quorum floor, and the floor counts honestly.

Pre-fix two compounding defects:

1. ``apply_slashing`` halves stake per recorded double vote and demotes to
   STANDBY below ``MIN_ACTIVE_STAKE`` — a seat loss with no floor guard,
   while the #2158 floor covers only the ``is_active`` flip. From stake 1000
   the fourth double vote demotes; all four seats could go and the chain
   halts with nobody eligible to propose.
2. ``quorum_health`` counted ``configured`` by the very role the penalty
   mutates — each demotion lowered the floor itself, and the zero-seat end
   state read configured=0/required=0/below=False: the one state that must
   always alarm read healthy.

The fix: the demotion evaluates ``quorum_health`` post-slash and the
membership flip is withheld when it breaches the floor (event and stake
penalty stand — the #2158 semantics exactly); ``configured`` counts the
static ``VALIDATOR_SET`` with the role count as the no-config fallback.

Harness note: ``consensus_byzantine_threshold`` is pinned high so the
``is_active`` path stays out of the way — these pins isolate the demotion
mechanism the audit row is about.
"""

from __future__ import annotations

import json

import pytest

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.metrics import metrics_registry

A = "0x1111111111111111111111111111111111111111"
B = "0x2222222222222222222222222222222222222222"
C = "0x3333333333333333333333333333333333333333"
D = "0x4444444444444444444444444444444444444444"
ALL = (A, B, C, D)


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    # high threshold: the is_active deactivation path stays out of the way —
    # these pins isolate the demotion mechanism.
    monkeypatch.setattr(settings, "consensus_byzantine_threshold", 99)
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
    monkeypatch.setattr(
        settings,
        "validator_set",
        json.dumps([{"address": a} for a in ALL]),
    )


def _poa() -> MultiValidatorPoA:
    poa = MultiValidatorPoA("chain-5316")
    for addr in ALL:
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _double_vote(poa: MultiValidatorPoA, who: str, height: int) -> None:
    event = poa._slashing_manager.detect_double_sign(who, f"0xaa{height}", f"0xbb{height}", height)
    poa._apply_equivocation_slash(who, event)


def _four_votes_each(poa: MultiValidatorPoA) -> None:
    for round_no in range(4):
        for i, who in enumerate(ALL):
            _double_vote(poa, who, 1000 + round_no * 10 + i)


# --------------------------------------------------------------------------
# p1/p2: the audit's catastrophic row is impossible — the floor holds
# --------------------------------------------------------------------------


def test_four_double_votes_each_cannot_empty_the_seats():
    poa = _poa()
    _four_votes_each(poa)
    participants = poa.get_consensus_participants()
    health = poa.quorum_health()
    # exactly one demotion may legitimately proceed (4→3 holds AT quorum);
    # every further one is refused — the chain keeps a proposing quorum.
    assert len(participants) >= health["required"] == 3
    assert len(participants) == 3
    assert poa.select_proposer(2000) is not None


def test_refused_demotion_fires_metric_and_keeps_penalty():
    poa = _poa()
    before = metrics_registry._counters.get("consensus_demotion_floor_refused_total", 0.0)
    _four_votes_each(poa)
    fired = metrics_registry._counters.get("consensus_demotion_floor_refused_total", 0.0) - before
    assert fired >= 2  # second, third and fourth demotion attempts refuse (same-episode dedup caps the count)
    # the penalty economics stand either way — only the membership flip is withheld:
    # every validator ate four slashes worth of stake, seated or not.
    for who in ALL:
        assert poa.validators[who].stake < 100.0
    # and the events are all recorded
    assert len(poa.get_slashing_history()) == 16


def test_first_demotion_proceeds_when_floor_holds():
    """4→3 is legitimate: the floor holds AT quorum, it does not freeze penalties."""
    poa = _poa()
    for round_no in range(4):
        _double_vote(poa, A, 3000 + round_no)
    assert poa.validators[A].role is ValidatorRole.STANDBY  # demoted — the floor was not yet at stake
    assert A not in poa.get_consensus_participants()
    # the next demotion is the one that must refuse
    for round_no in range(4):
        _double_vote(poa, B, 3100 + round_no)
    assert poa.validators[B].role is ValidatorRole.VALIDATOR  # seat kept despite sub-minimum stake
    assert B in poa.get_consensus_participants()


# --------------------------------------------------------------------------
# p3/p4: honest counting — VALIDATOR_SET, not the penalty-mutable role
# --------------------------------------------------------------------------


def test_configured_counts_validator_set_not_demoted_roles():
    poa = _poa()
    # force three validators below minimum stake by hand — roles demote
    for who in (A, B, C):
        poa.validators[who].stake = poa.validators[who].stake.__class__("50")
        poa.validators[who].role = ValidatorRole.STANDBY
    health = poa.quorum_health()
    assert health["configured"] == 4  # the static configuration, not the surviving roles
    assert health["required"] == 3
    assert health["active"] == 1
    assert health["below_quorum"] is True  # the alarm fires — pre-fix it read configured=1/required=1


def test_zero_seats_always_counts_below_quorum():
    poa = _poa()
    for who in ALL:
        poa.validators[who].role = ValidatorRole.STANDBY
    health = poa.quorum_health()
    assert health["active"] == 0
    assert health["below_quorum"] is True, "no validator left must always count as below quorum"
    assert metrics_registry._gauges.get("consensus_active_below_quorum") == 1.0


def test_no_validator_set_falls_back_to_role_count(monkeypatch):
    """Single-node/dev without VALIDATOR_SET: the legacy role count is the
    only configuration knowledge — behavior unchanged there."""
    monkeypatch.setattr(settings, "validator_set", "")
    poa = _poa()
    health = poa.quorum_health()
    assert health["configured"] == 4  # role-count fallback
    assert health["required"] == 3


def test_below_quorum_false_when_healthy():
    poa = _poa()
    health = poa.quorum_health()
    assert health == {"configured": 4, "active": 4, "required": 3, "below_quorum": False}
