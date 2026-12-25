"""#5322 pins — strict-era vote intake weighs the canonical list, not node-local rows.

The audit: with the strict vote rule on, whose PREPARE/COMMIT is accepted at
intake still depends on each node's own accumulated validator rows — which
never shrink when a validator leaves VALIDATOR_SET — not on the common
validator list. Two nodes with different accumulation histories accept
different votes for the same height; a configured validator missing from a
node's rows (late join, partial state) has its honest votes dropped at intake
while the certificate side expects them.

The fix: in the strict era ``_vote_membership_set`` delegates to the #5318
strict-certificate derivation — the same list the vote finalization,
certificate, and (post-#5321) view-change sides count. Legacy era unchanged.

Pins:
  p1  ghost-row direction: sender in the node's rows but NOT in the configured
      strict set — dropped post-fix (pre-fix accepted)
  p2  missing-row direction: sender configured but absent from the node's rows —
      accepted post-fix (pre-fix dropped): the honest-vote-loss direction
  p3  chain-removed configured validator: dropped at the vote height — pre-fix
      the marker window rode the node's LOCAL HEAD height, a second node-local
      input beyond the rows themselves
  p4  legacy era byte-identical: strict disarmed — the ghost row still admits
      its sender (control)
  p5  derivation identity: strict-era intake membership IS the strict
      certificate validator set
  p6  the audit's wedge: the same PREPARE at two nodes with divergent row
      histories — pre-fix the verdicts differ, post-fix they are uniform
"""

from __future__ import annotations

import uuid

from aitbc_chain.config import settings
from aitbc_chain.consensus.pbft import PBFTMessage, PBFTMessageType

from .test_pbft_view_change_2005 import MEMBERS, _chain_db, _make_consensus, _pbft
from .test_vc_quorum_unification_5321 import _chain_remove, _strict_env

CHAIN = "vc-5322"


def _fresh() -> str:
    cid = f"{CHAIN}-{uuid.uuid4().hex[:8]}"
    _chain_db(cid)
    return cid


def _prepare(sender: str, seq: int = 10) -> PBFTMessage:
    return PBFTMessage(
        message_type=PBFTMessageType.PREPARE,
        sender=sender,
        view_number=0,
        sequence_number=seq,
        digest="0xd",
        signature="",
        timestamp=0.0,
        block_hash="0xblock",
    )


def _node(monkeypatch, tmp_path, configured: list[str], rows: int):
    """A strict-era node: ``configured`` in VALIDATOR_SET, first ``rows`` of V in local rows."""
    cid = _fresh()
    _strict_env(monkeypatch, configured)
    consensus = _make_consensus(rows, chain_id=cid)
    pbft = _pbft(consensus, MEMBERS[0], "", chain_id=cid)
    return cid, consensus, pbft


class TestIntakeMembershipUniform:
    def test_p1_ghost_row_sender_dropped(self, monkeypatch, tmp_path):
        # configured strict set = first 3; rows carry a 4th (the ghost).
        _, _, pbft = _node(monkeypatch, tmp_path, MEMBERS[:3], rows=4)
        assert pbft._consensus_membership_ok(_prepare(MEMBERS[3])) is False

    def test_p2_configured_but_missing_row_accepted(self, monkeypatch, tmp_path):
        # configured strict set = all 4; the node's rows genuinely lack MEMBERS[3]
        # (construction seeds rows from the configured set — delete it post-init,
        # the shape of a node whose local records lost or never gained the entry).
        _, consensus, pbft = _node(monkeypatch, tmp_path, MEMBERS[:4], rows=2)
        del consensus.validators[MEMBERS[3]]
        assert MEMBERS[3] not in consensus.get_consensus_participants()
        assert pbft._consensus_membership_ok(_prepare(MEMBERS[3])) is True

    def test_p3_chain_removed_configured_dropped(self, monkeypatch, tmp_path):
        # strict-era markers are evaluated at the VOTE height (parent state),
        # deterministically. Pre-fix the gate subtracted markers at the node's
        # LOCAL HEAD height — a second node-local input: two nodes at different
        # sync positions accepted different votes even with identical rows.
        cid, _, pbft = _node(monkeypatch, tmp_path, MEMBERS[:4], rows=4)
        _chain_remove(cid, MEMBERS[2], height=1)
        assert pbft._consensus_membership_ok(_prepare(MEMBERS[2])) is False

    def test_p4_legacy_era_byte_identical(self, monkeypatch, tmp_path):
        # strict disarmed: the ghost row still admits its sender, exactly as pre-fix.
        cid = _fresh()
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
        consensus = _make_consensus(4, chain_id=cid)
        pbft = _pbft(consensus, MEMBERS[0], "", chain_id=cid)
        assert pbft._consensus_membership_ok(_prepare(MEMBERS[3])) is True

    def test_p5_intake_set_is_the_strict_certificate_set(self, monkeypatch, tmp_path):
        cid, consensus, pbft = _node(monkeypatch, tmp_path, MEMBERS[:4], rows=2)
        _chain_remove(cid, MEMBERS[1], height=1)
        seq = 10
        assert pbft._vote_membership_set(seq) == consensus.strict_certificate_validator_set(seq)

    def test_p6_two_nodes_divergent_rows_uniform_verdict(self, monkeypatch, tmp_path):
        """The audit's wedge: configured = first 3; node A's rows carry the ghost,
        node B's do not. Pre-fix A accepted the ghost's vote while B dropped it —
        the verdict depended on node-local records. Post-fix both drop it."""
        _, _, pbft_a = _node(monkeypatch, tmp_path, MEMBERS[:3], rows=4)
        _, _, pbft_b = _node(monkeypatch, tmp_path, MEMBERS[:3], rows=2)
        verdict_a = pbft_a._consensus_membership_ok(_prepare(MEMBERS[3]))
        verdict_b = pbft_b._consensus_membership_ok(_prepare(MEMBERS[3]))
        # the exact uniform verdict: both nodes drop the ghost's vote
        assert verdict_a == verdict_b == False  # noqa: E712
