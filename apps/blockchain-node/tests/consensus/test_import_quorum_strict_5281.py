"""#5281 AUDIT-BN-IMPORT-QUORUM-2OF4-1 — importer acceptance quorum pins.

The audit: importers accept a block with 2 of 4 signatures (the author's own
commit counts), so one dishonest validator plus one honest signature gets a
block accepted — replacing fully-voted blocks, splitting hosts at one
height, feeding cut-off hosts false chains. The strict contract
(#1940 F3) already implements the correct rule — one coherent
``(sequence, view)`` quorum of ``pbft_required_messages(n)`` distinct
validators — but it is switched off fleet-wide, and arming it as-is would
halt imports at the first legitimate late-round finish: the real
view-change protocol (#2005/#2171) finishes locked values in a LATER view
than the proposal round, and the strict importer's equality view-pin
(``_bound_certificate_view``) refuses exactly that shape.

This suite pins, with real keys and real signatures throughout:

- the audit's acceptance table pre/post arming — the author-plus-one hole
  open pre-arming, closed post-arming; bare attestation lists refused
  post-arming;
- the late-finish resolution: a coherent certificate at a view LATER than
  the timestamp-derived proposer round is accepted (the protocol's own
  recovery path), while a certificate at an EARLIER view — a decision that
  could not honestly exist — stays refused;
- the certificate must still be coherent: mixed-round unions never pass;
- underivable rounds stay fail-closed;
- case 2: a two-signature block never replaces a fully-certified one.

Harness reuses ``test_pbft_certificate_1940`` — same keys, commit and block
builders — so the pins measure the identical machinery the audit drove.
"""

from __future__ import annotations

import json


from aitbc_chain.config import settings

from .test_pbft_certificate_1940 import (
    ADDR1,
    ADDR2,
    ADDR3,
    ADDR4,
    HEIGHT,
    KEY1,
    SIGNS,
    VIEW,
    _arm_importer,
    _commit,
    _import_block,
    _import_block_hash,
    _parent_ts_for_round,
    _quorum,
)


def _validator(monkeypatch, *, round_number=VIEW, strict_height=HEIGHT, pbft_enabled=True, binding_height=None):
    """An import validator armed exactly as the fleet will run post-fix:
    strict era on, PBFT on, view-change pin channel live, deterministic round."""
    from aitbc_chain.sync_validator import ProposerSignatureValidator

    _arm_importer(monkeypatch, min_attestations=2, strict_height=strict_height, pbft_enabled=pbft_enabled)
    monkeypatch.setattr(settings, "pbft_certificate_view_binding_height", binding_height)
    monkeypatch.setattr(settings, "pbft_view_change_height", 1)
    monkeypatch.setattr(settings, "consensus_proposer_round_seconds", 60)
    parent_ts = _parent_ts_for_round(round_number)
    return ProposerSignatureValidator(parent_timestamp_resolver=lambda parent_hash: parent_ts)


def _validate(monkeypatch, block, **kw):
    return _validator(monkeypatch, **kw).validate_block_signature(block)


# ---------------------------------------------------------------------------
# The audit's acceptance table, post-arming
# ---------------------------------------------------------------------------


class TestAuditTablePostArming:
    def test_author_plus_one_commit_refused(self, monkeypatch):
        """The hole itself: author (ADDR1, the block proposer) + ONE other
        commit — the legacy counter accepts at min=2, the armed strict rule
        refuses: 2 distinct commits < pbft_required_messages(4) = 3."""
        bh = _import_block_hash()
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert not ok
        assert "commits" in reason

    def test_author_plus_two_commits_accepted(self, monkeypatch):
        """The honest quorum: author + two others, one coherent round."""
        bh = _import_block_hash()
        cert = _quorum(senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason

    def test_full_four_commit_certificate_accepted(self, monkeypatch):
        bh = _import_block_hash()
        cert = _quorum(senders=(ADDR1, ADDR2, ADDR3, ADDR4), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason

    def test_bare_attestation_list_refused_post_arm(self, monkeypatch):
        """A block_metadata with only an ``attestations`` list — no
        pbft_certificate at all — must not pass in the strict era, no matter
        how many valid attestations it carries."""
        from aitbc.crypto.consensus_signing import sign_block_hash
        from datetime import UTC, datetime

        bh = _import_block_hash()
        ts = datetime(2026, 11, 15, 12, 0, 0, tzinfo=UTC)
        header = {
            "chain_id": "pbft-cert-1940",
            "height": HEIGHT,
            "hash": bh,
            "parent_hash": "0x00",
            "proposer": ADDR1,
            "state_root": "0x" + "11" * 32,
            "bridge_state_root": "0x" + "22" * 32,
        }
        attestations = [{"validator": a, "signature": sign_block_hash(header, SIGNS[a])} for a in (ADDR1, ADDR2, ADDR3)]
        block = {
            **header,
            "timestamp": ts.isoformat(),
            "signature": sign_block_hash(header, KEY1),
            "block_metadata": json.dumps({"attestations": attestations}),
        }
        ok, reason = _validate(monkeypatch, block)
        assert not ok
        assert "pbft_certificate" in reason

    def test_mixed_round_union_still_refused(self, monkeypatch):
        """The historical poison shape: 2 commits in round 0 plus 3 in
        round 1 stored as a first-commit-per-sender union — incoherent,
        refused even though 3 distinct validators appear."""
        bh = _import_block_hash()
        mixed = _quorum(view=0, senders=(ADDR1, ADDR2), block_hash=bh) + _quorum(view=1, senders=(ADDR3,), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(mixed))
        assert not ok

    def test_one_commit_repeated_three_times_refused(self, monkeypatch):
        """The audit's control: the same validator's commit duplicated —
        duplicated senders never inflate the count."""
        bh = _import_block_hash()
        one = _quorum(senders=(ADDR2,), block_hash=bh)
        cert = one + one + one
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert not ok


# ---------------------------------------------------------------------------
# The late-finish resolution — the row's core design question
# ---------------------------------------------------------------------------


class TestLateRoundFinish:
    def test_late_finish_accepted(self, monkeypatch):
        """A block proposed in round ``VIEW`` whose commit quorum completed
        in a LATER view — the designed locked-reproposal recovery path of the
        real view-change protocol — carries a coherent certificate at
        view > derived round and must be accepted. Pre-fix this fails with
        'expected view': the equality pin cannot tell a late finish from a
        substitution."""
        bh = _import_block_hash()
        cert = _quorum(view=VIEW + 2, senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason

    def test_in_round_certificate_accepted(self, monkeypatch):
        """The normal case stays exact: certificate at the derived round."""
        bh = _import_block_hash()
        cert = _quorum(view=VIEW, senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason

    def test_earlier_view_certificate_refused(self, monkeypatch):
        """A certificate at a view EARLIER than the block's derived round:
        validators cannot commit to a hash before its proposal round exists
        in honest operation — this shape has no legitimate explanation."""
        bh = _import_block_hash()
        cert = _quorum(view=VIEW - 1, senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert not ok

    def test_underivable_round_still_fail_closed(self, monkeypatch):
        """No parent resolver — the round cannot be derived — the strict
        gate stays fail-closed exactly as before."""
        from aitbc_chain.sync_validator import ProposerSignatureValidator

        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT, pbft_enabled=True)
        monkeypatch.setattr(settings, "pbft_view_change_height", 1)
        bh = _import_block_hash()
        cert = _quorum(view=VIEW + 2, senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = ProposerSignatureValidator().validate_block_signature(_import_block(cert))
        assert not ok
        assert "underivable" in reason

    def test_far_future_view_accepted_when_coherent(self, monkeypatch):
        """Monotonic admission has no upper bound: a certificate many views
        later is still unforgeable evidence of a 2f+1 decision — view-change
        chains can span several rounds in a degraded network."""
        bh = _import_block_hash()
        cert = _quorum(view=VIEW + 9, senders=(ADDR1, ADDR2, ADDR3), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason


# ---------------------------------------------------------------------------
# Case 2 — a two-signature block never replaces a certified one
# ---------------------------------------------------------------------------


class TestCaseTwoReplacementResistance:
    def test_two_signature_challenger_fails_validation(self, monkeypatch):
        """The audit's case 2 mechanism: the held-back block A arrives with
        two signatures after block B (four commits) is already saved. The
        replacement only ever happens because A passes import validation —
        post-arming it does not, so the reorg path never even sees it."""
        bh = _import_block_hash()
        challenger = _quorum(senders=(ADDR1, ADDR2), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(challenger))
        assert not ok

    def test_certified_incumbent_still_validates(self, monkeypatch):
        """The other half of case 2: the fully-voted block B keeps passing —
        normal operation is untouched by the arming."""
        bh = _import_block_hash()
        incumbent = _quorum(senders=(ADDR1, ADDR2, ADDR3, ADDR4), block_hash=bh)
        ok, reason = _validate(monkeypatch, _import_block(incumbent))
        assert ok, reason


# ---------------------------------------------------------------------------
# Pre-arming compatibility — historical blocks keep importing on first sync
# ---------------------------------------------------------------------------


class TestPreArmingCompatibility:
    def test_below_activation_height_legacy_path_admits_historical_shapes(self, monkeypatch):
        """A block BELOW the strict activation height keeps the legacy
        verifier — this is what makes first-sync of the existing chain
        possible: the 6-in-10692 historical proofs the audit measured all
        sit below any future activation height."""
        from aitbc_chain.sync_validator import ProposerSignatureValidator

        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT + 1, pbft_enabled=True)
        monkeypatch.setattr(settings, "consensus_proposer_round_seconds", 60)
        parent_ts = _parent_ts_for_round(VIEW)
        validator = ProposerSignatureValidator(parent_timestamp_resolver=lambda parent_hash: parent_ts)
        bh = _import_block_hash()
        # the legacy union shape: two validators only — passes legacy min=2
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=bh)
        ok, reason = validator.validate_block_signature(_import_block(cert))
        assert ok, reason

    def test_mixed_round_historical_certificate_imports_below_activation(self, monkeypatch):
        """The exact 66671/68003/70617 shape — mixed-round union proof —
        imports under the legacy verifier below the activation height."""
        from aitbc_chain.sync_validator import ProposerSignatureValidator

        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT + 1, pbft_enabled=True)
        monkeypatch.setattr(settings, "consensus_proposer_round_seconds", 60)
        parent_ts = _parent_ts_for_round(VIEW)
        validator = ProposerSignatureValidator(parent_timestamp_resolver=lambda parent_hash: parent_ts)
        bh = _import_block_hash()
        mixed = _quorum(view=0, senders=(ADDR1, ADDR2), block_hash=bh) + _quorum(view=1, senders=(ADDR3,), block_hash=bh)
        ok, reason = validator.validate_block_signature(_import_block(mixed))
        assert ok, reason


# ---------------------------------------------------------------------------
# Producer-importer coherence — the late-finish contract end to end
# ---------------------------------------------------------------------------


class TestProducerImporterCoherence:
    """The certificate the REAL producer assembly selects for a late finish
    must pass the REAL importer. Drives ``PBFTConsensus.get_certificate``
    (the strict-era selection the reseal path publishes) with the audit's
    66671 shape — commits split across two rounds — then validates the
    resulting block through ``validate_block_signature``. Pre-fix the
    importer's equality pin refuses the honest producer output: the two
    sides of the contract disagree, which is exactly why arming strict
    as-is would halt the chain."""

    def _engine_certificate(self, monkeypatch, block_hash: str) -> list[dict]:
        from aitbc_chain.consensus.pbft import PBFTMessage, PBFTMessageType
        from aitbc_chain.consensus.pbft_view_change import view_change_active  # noqa: F401

        from .test_pbft_view_change_2005 import _make_consensus, _pbft

        monkeypatch.setattr(settings, "pbft_certificate_strict_height", 0)
        monkeypatch.setattr(settings, "pbft_view_change_height", 0)
        consensus = _make_consensus()
        pbft = _pbft(consensus, ADDR1, SIGNS[ADDR1])

        def signed_commit(sender: str, view: int) -> PBFTMessage:
            rec = _commit(sender, SIGNS[sender], block_hash=block_hash, seq=HEIGHT, view=view)
            return PBFTMessage(
                message_type=PBFTMessageType.COMMIT,
                sender=sender,
                view_number=view,
                sequence_number=HEIGHT,
                digest=rec["digest"],
                signature=rec["signature"],
                timestamp=0.0,
                block_hash=block_hash,
            )

        # the 66671 shape: A,B commit in the proposal round; the round
        # advances and A,B,C commit in the completing round
        pbft.state.committed_messages[f"{HEIGHT}:{VIEW}"] = [
            signed_commit(ADDR1, VIEW),
            signed_commit(ADDR2, VIEW),
        ]
        pbft.state.committed_messages[f"{HEIGHT}:{VIEW + 2}"] = [
            signed_commit(ADDR1, VIEW + 2),
            signed_commit(ADDR2, VIEW + 2),
            signed_commit(ADDR3, VIEW + 2),
        ]
        certificate = pbft.get_certificate(block_hash, view=VIEW + 2)
        assert certificate, "strict-era producer must select the coherent completing group"
        return certificate

    def test_producer_selects_coherent_completing_view(self, monkeypatch):
        """Producer side of the contract: never a mixed-round union once
        strict is armed — one coherent (seq, view) group only."""
        bh = _import_block_hash()
        cert = self._engine_certificate(monkeypatch, bh)
        views = {(c["sequence_number"], c["view_number"]) for c in cert}
        assert len(views) == 1
        assert next(iter(views)) == (HEIGHT, VIEW + 2)
        assert len(cert) == 3

    def test_producer_late_finish_certificate_passes_importer(self, monkeypatch):
        """The discriminating integration pin: the certificate the real
        producer publishes for a late finish must pass the real importer.
        Pre-fix fails — 'expected view' — the equality pin cannot admit the
        protocol's own output."""
        bh = _import_block_hash()
        cert = self._engine_certificate(monkeypatch, bh)
        ok, reason = _validate(monkeypatch, _import_block(cert))
        assert ok, reason
