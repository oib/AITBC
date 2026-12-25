"""#5321 pins — vote quorum and round-change quorum count the same list (strict era).

The audit: with one of four validators out, finishing a vote needs 2 (the
strict-certificate list — configured minus chain removals) while a change of
round needs 3 (the accumulated rows — never shrinking on VALIDATOR_SET removal,
chain markers gated behind the slashing flag). A round breaking off between the
votes stores lock proofs of 2 that the next round demands 3 of — the height
never gets a block again, and re-enabling the validator does not free it.

The fix: in the strict era ``pbft_vc_validator_set`` uses the #5318
strict-certificate derivation, so vote side, stored proof, proof check, round
change and who-may-vote all count one list. Legacy-era derivation unchanged —
done-when 4's path is arming the strict height.

Pins:
  p1  quorum-equality matrix: strict era, one of four out each of the three
      ways — VC quorum equals the vote-side quorum in every cell
  p2  the deadlock mechanism, env-removal: a 2-vote lock proof (the vote-side
      quorum) passes the round-change proof check post-fix
  p3  legacy era byte-identical: strict disarmed — the ghost still counts
  p4  recovery (done-when 3): a height stuck pre-fix — 2-vote proofs demanded
      at 3 — frees itself when strict arms at/below the stuck height with the
      absent validator out of VALIDATOR_SET: the quorum drops to what the
      proofs hold, no operator action on the stored data
  p5  derivation identity: strict-era VC set IS the strict certificate set
"""

from __future__ import annotations

import json
import uuid

from sqlmodel import Session

from aitbc_chain.base_models import ValidatorDeactivation
from aitbc_chain.config import settings
from aitbc_chain.consensus.pbft_view_change import verify_vc_lock_proof

from .test_pbft_view_change_2005 import (
    HA,
    KEYS,
    MEMBERS,
    SEQ,
    VIEW,
    _chain_db,
    _commit_rec,
    _make_consensus,
    _pbft,
)

CHAIN = "vc-5321"


def _strict_env(monkeypatch, members: list[str]) -> None:
    """Arm the strict era from genesis with ``members`` as the configured set."""
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 0)
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in members]))


def _fresh(chain_id: str) -> str:
    cid = f"{chain_id}-{uuid.uuid4().hex[:8]}"
    _chain_db(cid)
    return cid


def _chain_remove(chain_id: str, address: str, height: int = 1) -> None:
    from aitbc_chain.database import get_engine

    with Session(get_engine(chain_id, create_ok=True)) as session:
        session.add(ValidatorDeactivation(chain_id=chain_id, validator_address=address, block_height=height))
        session.commit()


def _quorums(consensus, pbft, seq: int) -> tuple[int, int]:
    """(vote-side quorum, round-change quorum) at ``seq``."""
    pbft.state.current_sequence = seq - 1
    pbft._recalculate_fault_tolerance()
    return pbft.required_messages, pbft._vc_quorum(seq)


class TestQuorumEqualityMatrix:
    """p1 — one of four out, strict era: both sides size from the same list."""

    def test_locally_off_validator(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _strict_env(monkeypatch, MEMBERS)
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        consensus.validators[MEMBERS[3]].is_active = False  # locally off, still configured
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        vote_q, vc_q = _quorums(consensus, pbft, SEQ)
        assert vote_q == vc_q == 3, "a configured-but-off validator still counts — uniformly, both sides"

    def test_env_removed_validator(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _strict_env(monkeypatch, MEMBERS[:3])  # fourth removed from VALIDATOR_SET
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)  # rows still carry the ghost — as accumulated state does
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        vote_q, vc_q = _quorums(consensus, pbft, SEQ)
        assert vote_q == vc_q == 2, "ghost rows must not inflate the round-change quorum"

    def test_chain_removed_validator_slashing_flag_off(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
        _strict_env(monkeypatch, MEMBERS)
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        _chain_remove(cid, MEMBERS[3])
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        vote_q, vc_q = _quorums(consensus, pbft, SEQ)
        assert vote_q == vc_q == 2, "chain removals count in the strict era regardless of the migration flag"


def _two_vote_lock(seq: int, view: int, chain_id: str) -> dict:
    """The lock a round stores when the vote side needed 2 of 3: a quorum
    certificate of exactly 2 signed votes."""
    msgs = [
        _commit_rec(MEMBERS[0], HA, seq, view, chain_id=chain_id),
        _commit_rec(MEMBERS[1], HA, seq, view, chain_id=chain_id),
    ]
    return {"view": view, "block_hash": HA, "kind": "commit", "msgs": msgs}


class TestDeadlockMechanism:
    def test_p2_two_vote_proof_passes_the_round_change_check(self, monkeypatch, tmp_path):
        """The audit's exact wedge, inverted: post-fix the proof a round stores
        (2 votes — the vote-side quorum with one env-removed) satisfies what the
        next round demands. Pre-fix the check demanded 3 and dropped it with
        'too few distinct voters'."""
        monkeypatch.chdir(tmp_path)
        _strict_env(monkeypatch, MEMBERS[:3])
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        vc = {"sequence_number": SEQ, "view_number": VIEW + 1, "lock": _two_vote_lock(SEQ, VIEW, cid)}
        participants = set(pbft._vc_participants(SEQ))
        ok, reason = verify_vc_lock_proof(vc, participants, pbft._vc_quorum(SEQ), chain_id=cid)
        assert ok, f"the stored proof must satisfy the round-change check post-fix: {reason}"
        assert pbft._vc_quorum(SEQ) == 2

    def test_p3_legacy_era_byte_identical(self, monkeypatch, tmp_path):
        """Strict disarmed: the #2133 derivation stands — the accumulated ghost
        still counts and chain markers stay behind the migration flag."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
        monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in MEMBERS[:3]]))
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        assert len(set(pbft._vc_participants(SEQ))) == 4, "legacy era keeps counting the ghost"
        assert pbft._vc_quorum(SEQ) == 3

    def test_p4_stuck_height_frees_itself(self, monkeypatch, tmp_path):
        """done-when 3: the pre-fix stuck state — a stored 2-vote proof and a
        quorum-3 demand — needs no surgery on the stored data. Arming the strict
        height at or below the stuck height with the absent validator out of
        VALIDATOR_SET drops the quorum to what the proofs hold: the same proof
        verifies and the round completes. This test IS the recovery procedure."""
        monkeypatch.chdir(tmp_path)
        # pre-fix world: legacy era, ghost counted, quorum 3, proof stuck at 2
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
        monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in MEMBERS]))
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        pbft = _pbft(consensus, MEMBERS[0], KEYS[MEMBERS[0]], cid)
        vc = {"sequence_number": SEQ, "view_number": VIEW + 1, "lock": _two_vote_lock(SEQ, VIEW, cid)}
        ok, reason = verify_vc_lock_proof(vc, set(pbft._vc_participants(SEQ)), pbft._vc_quorum(SEQ), chain_id=cid)
        assert not ok and "too few" in reason, "the stuck state reproduces: proof dropped"
        # the recovery: strict armed at/below the stuck height + the absent
        # validator out of the configured set, fleet-uniform — then restart
        _strict_env(monkeypatch, MEMBERS[:3])
        ok, reason = verify_vc_lock_proof(vc, set(pbft._vc_participants(SEQ)), pbft._vc_quorum(SEQ), chain_id=cid)
        assert ok, f"the same stored proof must free the height: {reason}"

    def test_p5_vc_set_is_the_strict_certificate_set(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _strict_env(monkeypatch, MEMBERS[:3])
        cid = _fresh(CHAIN)
        consensus = _make_consensus(4, cid)
        assert consensus.pbft_vc_validator_set(SEQ) == consensus.strict_certificate_validator_set(SEQ)
