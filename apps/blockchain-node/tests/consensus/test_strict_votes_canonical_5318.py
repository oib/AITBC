"""#5318 AUDIT-CONS-STRICT-VOTES-INACTIVE-VALIDATOR-1 — canonical strict-era quorum pins.

The audit: with the strict vote rule armed, one validator switched off
(node-local ``is_active=False``) stops the chain — the MAKER derives its
quorum from ``get_consensus_participants()`` (node-local records: n=3,
needs 2) while every RECEIVER derives it from the raw settings list
(n=4, needs 3). The maker saves a 2-vote block nobody else accepts; the
maker even continues alone past the height the others refuse.

Done-when: both sides derive the needed votes from the same list — the
one every node has: settings-configured validators minus removals
recorded ON THE CHAIN, never node-local records. With one of four
switched off locally, 3 votes are needed on both sides; after a
chain-recorded removal the list shrinks on both sides.

These pins cover:
  P1  control — all-active strict-era engine sizing needs 3 (green both ways)
  P2  maker engine sizing ignores node-local switch-off (RED pre-fix)
  P3  maker engine sizing shrinks on a chain-recorded removal (RED pre-fix)
  P4  control — legacy-era sizing unchanged by the fix (green both ways)
  P5  maker certificate assembly: 2 votes with one validator off yield NO
      certificate (RED pre-fix)
  P6  control — 3 votes all-active yield the certificate (green both ways)
  P7  control — receiver refuses a 2-vote certificate with nobody off
      (green both ways: the receiver was the correct side in scenario 1)
  P8  receiver shrinks on a chain-recorded removal: a 2-of-3 certificate
      passes post-removal (RED pre-fix — removal symmetry, done-when 2)
  P9  marker height boundary: a removal sealed AT the block's own height
      does not apply to it (parent-state semantics)
  P10 done-when-3 literal: the maker's pre-save gate refuses the block
      whose certificate carries only 2 votes with one validator off
      (RED pre-fix)
  P11 chain markers count in the strict era independent of the
      consensus_chain_slashing_enabled migration flag
  P12 done-when-3 at the real gate altitude: ``_collect_and_gate_attestations``
      refuses a block whose real engine could only assemble 2 votes with one
      validator switched off (RED pre-fix: the 2-vote certificate assembled
      AND passed the gate, so the maker saved the block)
"""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTConsensus
from aitbc_chain.metadata import chain_metadata

from .test_pbft_certificate_1940 import (
    ADDR1,
    ADDR2,
    ADDR3,
    ADDR4,
    CHAIN,
    HEIGHT,
    MEMBERS,
    VIEW,
    _arm_importer,
    _import_block,
    _import_block_hash,
    _quorum,
    _seed_commits,
)

pytestmark = pytest.mark.usefixtures


def _validator_set_json(members=MEMBERS) -> str:
    return json.dumps([{"address": a} for a in members])


@contextmanager
def _scratch_session(engine):
    with Session(engine) as session:
        yield session


def _marker_engine(tmp_path, name="c5318.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _write_marker(engine, address: str, block_height: int, chain_id: str = CHAIN) -> None:
    from aitbc_chain.base_models import ValidatorDeactivation

    with Session(engine) as session:
        session.add(
            ValidatorDeactivation(
                chain_id=chain_id,
                validator_address=address,
                evidence_hash="0x" + "cd" * 32,
                deactivation_tx_hash="0x" + "ef" * 32,
                block_height=block_height,
            )
        )
        session.commit()


def _make_canonical_pbft(
    monkeypatch,
    engine,
    *,
    strict_height=HEIGHT,
    members=MEMBERS,
    switched_off: str | None = None,
) -> PBFTConsensus:
    """A maker-side engine wired the production way: validator rows loaded,
    settings.validator_set carrying the configured list, strict armed."""
    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True)
    monkeypatch.setattr(settings, "validator_set", _validator_set_json(members))
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", strict_height)

    def factory():
        return _scratch_session(engine)

    consensus = MultiValidatorPoA(CHAIN, load_state=False, chain_state_session_factory=factory)
    for addr in members:
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    if switched_off is not None:
        consensus.validators[switched_off].is_active = False
    return PBFTConsensus(consensus, private_key="", chain_id=CHAIN, local_validator=members[0])


# ---------------------------------------------------------------------------
# P1-P4 — maker engine quorum sizing
# ---------------------------------------------------------------------------


class TestEngineSizingStrictEra:
    def test_p1_control_all_active_needs_three(self, monkeypatch, tmp_path):
        """All four active: canonical n=4 — the maker needs 3, exactly like
        pre-fix. Green both ways."""
        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine)
        pbft.state.current_sequence = HEIGHT - 1  # building HEIGHT
        pbft._recalculate_fault_tolerance()
        assert pbft.required_messages == 3

    def test_p2_switched_off_still_needs_three(self, monkeypatch, tmp_path):
        """The audit's scenario: one validator node-locally off. The canonical
        list is the settings four — the maker must still need 3 votes, never
        the 2-of-3 its local records imply. RED pre-fix (2)."""
        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine, switched_off=ADDR4)
        pbft.state.current_sequence = HEIGHT - 1
        pbft._recalculate_fault_tolerance()
        assert pbft.required_messages == 3, (
            "strict-era maker quorum must come from the canonical chain-agreeable list, not node-local is_active records"
        )

    def test_p3_chain_recorded_removal_shrinks_to_two(self, monkeypatch, tmp_path):
        """A removal recorded on the chain at <= HEIGHT-1 shrinks the
        canonical list to 3 on the maker side as well — 2 votes suffice.
        RED pre-fix (markers invisible to sizing, or flag-gated away)."""
        engine = _marker_engine(tmp_path)
        _write_marker(engine, ADDR4, HEIGHT - 1)
        pbft = _make_canonical_pbft(monkeypatch, engine)
        pbft.state.current_sequence = HEIGHT - 1
        pbft._recalculate_fault_tolerance()
        assert pbft.required_messages == 2, "a chain-recorded removal must shrink the maker's quorum exactly as the receiver's"

    def test_p4_legacy_era_sizing_unchanged(self, monkeypatch, tmp_path):
        """Strict disarmed: the engine keeps the legacy node-local sizing —
        byte-identical pre/post. Green both ways."""
        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine, strict_height=None, switched_off=ADDR4)
        pbft.state.current_sequence = HEIGHT - 1
        pbft._recalculate_fault_tolerance()
        assert pbft.required_messages == 2  # legacy: node-local n=3


# ---------------------------------------------------------------------------
# P5-P6 — maker certificate assembly
# ---------------------------------------------------------------------------


class TestMakerCertificateAssembly:
    def test_p5_two_votes_with_validator_off_yield_no_certificate(self, monkeypatch, tmp_path):
        """The heart of the audit: one validator off, only two coherent
        commits arrive. The maker must assemble NO certificate — a 2-vote
        group is not a quorum of the canonical four. RED pre-fix (the
        2-vote group validates against the node-local n=3 list)."""
        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine, switched_off=ADDR4)
        bh = _import_block_hash()
        _seed_commits(pbft, {(HEIGHT, VIEW): [ADDR1, ADDR2]}, block_hash=bh)
        cert = pbft._strict_commit_certificate(bh, VIEW)
        assert cert == [], "a 2-of-4 certificate must not assemble when one validator is merely switched off"

    def test_p6_control_three_votes_assemble(self, monkeypatch, tmp_path):
        """All four active, three coherent commits: the certificate assembles
        pre- and post-fix. Green both ways."""
        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine)
        bh = _import_block_hash()
        _seed_commits(pbft, {(HEIGHT, VIEW): [ADDR1, ADDR2, ADDR3]}, block_hash=bh)
        cert = pbft._strict_commit_certificate(bh, VIEW)
        assert len(cert) == 3


# ---------------------------------------------------------------------------
# P7-P9 — receiver-side canonical counting
# ---------------------------------------------------------------------------


def _receiver(marker_marks=()):
    """A ProposerSignatureValidator wired like ChainSync wires it in
    production: deactivation markers resolve through an injected callable.
    Feature-detected so the pre-fix split measures behavior, not TypeError —
    without the injection point the receiver simply never counts markers,
    which IS the pre-fix defect these pins discriminate."""
    import inspect

    from aitbc_chain.sync_validator import ProposerSignatureValidator

    def resolver(upto_height: int):
        return frozenset(a for (a, h) in marker_marks if h <= upto_height)

    kwargs = {}
    if "deactivation_marker_resolver" in inspect.signature(ProposerSignatureValidator.__init__).parameters:
        kwargs["deactivation_marker_resolver"] = resolver
    return ProposerSignatureValidator(**kwargs)


class TestReceiverCanonicalCounting:
    def test_p7_control_two_votes_refused_nobody_off(self, monkeypatch):
        """The receiver was always the correct side in scenario 1: with the
        full configured four, 2 votes never suffice. Green both ways."""
        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT, pbft_enabled=True)
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=_import_block_hash())
        ok, _reason = _receiver().validate_block_signature(_import_block(cert))
        assert not ok

    def test_p8_two_of_three_accepted_after_chain_removal(self, monkeypatch):
        """Done-when 2: with ADDR4 removed on-chain at HEIGHT-1, the canonical
        list is three — a coherent 2-of-3 certificate must pass the receiver
        exactly as it passes the maker. RED pre-fix (receiver still counts
        the settings four and demands 3)."""
        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT, pbft_enabled=True)
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=_import_block_hash())
        validator = _receiver(marker_marks=((ADDR4, HEIGHT - 1),))
        ok, reason = validator.validate_block_signature(_import_block(cert))
        assert ok, f"post-removal the receiver must size the quorum at the canonical three: {reason}"

    def test_p9_removal_at_the_blocks_own_height_does_not_apply(self, monkeypatch):
        """Parent-state semantics: a removal sealed AT height H is not part of
        the state a block at H builds on — it applies from H+1. A 2-vote
        certificate at H must still fail."""
        _arm_importer(monkeypatch, min_attestations=2, strict_height=HEIGHT, pbft_enabled=True)
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=_import_block_hash())
        validator = _receiver(marker_marks=((ADDR4, HEIGHT),))
        ok, _reason = validator.validate_block_signature(_import_block(cert))
        assert not ok


# ---------------------------------------------------------------------------
# P10 — done-when-3 literal: the maker's pre-save gate
# ---------------------------------------------------------------------------


class TestMakerPreSaveGate:
    def test_p10_two_vote_certificate_never_passes_the_gate(self, monkeypatch, tmp_path):
        """The audit's literal requirement: strict on, one validator off — a
        block whose certificate carries only 2 votes must not be saved by
        its own maker. Pinned at the certificate verdict the gate runs
        (poa_ops.validate_commit_certificate call) with the maker-side
        canonical list: the 2-vote certificate fails, so the gate returns
        before any save. RED pre-fix (the gate validated against the
        node-local n=3 list and the 2-vote certificate passed)."""
        from aitbc_chain.consensus.pbft_certificate import validate_commit_certificate

        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine, switched_off=ADDR4)
        bh = _import_block_hash()
        cert = _quorum(senders=(ADDR1, ADDR2), block_hash=bh)
        canonical = getattr(pbft.consensus, "strict_certificate_validator_set", None)
        if canonical is not None:
            validators = sorted(canonical(HEIGHT))
        else:
            # pre-fix production behavior: the gate validated against the
            # node-local participant list — the defect this pin discriminates
            validators = pbft.consensus.get_consensus_participants()
        ok, reason = validate_commit_certificate(cert, bh, validators, height=HEIGHT, view=VIEW, chain_id=CHAIN)
        assert not ok, "the maker-side gate must size the quorum canonically — 2 of 4 is not enough"
        assert "need 3" in reason


# ---------------------------------------------------------------------------
# P11 — slashing-flag independence
# ---------------------------------------------------------------------------


class TestSlashingFlagIndependence:
    @pytest.mark.parametrize("flag", [False, True])
    def test_p11_markers_count_regardless_of_slashing_flag(self, monkeypatch, tmp_path, flag):
        """The strict certificate contract IS the deliberate arming — chain
        markers count in strict-era sizing whether or not the
        chain-slashing migration flag is on (the chain's own apply reads
        the same table ungated)."""
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", flag)
        engine = _marker_engine(tmp_path)
        _write_marker(engine, ADDR4, HEIGHT - 1)
        pbft = _make_canonical_pbft(monkeypatch, engine)
        pbft.state.current_sequence = HEIGHT - 1
        pbft._recalculate_fault_tolerance()
        assert pbft.required_messages == 2


# ---------------------------------------------------------------------------
# P12 — done-when-3 at the real gate altitude
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRealGateAltitude:
    async def test_p12_real_gate_refuses_two_vote_block_with_validator_off(self, monkeypatch, tmp_path):
        """The audit's literal scenario through the production wiring: strict
        armed, one validator switched off on the maker, the real engine
        holding only two coherent commits. ``_collect_and_gate_attestations``
        — the last check before the maker saves its block — must refuse.
        RED pre-fix twice over: the engine assembled the 2-vote certificate
        against its node-local three, and the gate validated it against the
        same shrunken list."""
        from types import SimpleNamespace
        from typing import Any

        from .test_pbft_certificate_1940 import BH, _poa_proposer

        engine = _marker_engine(tmp_path)
        pbft = _make_canonical_pbft(monkeypatch, engine, switched_off=ADDR4)
        _seed_commits(pbft, {(HEIGHT, VIEW): [ADDR1, ADDR2]}, block_hash=BH)

        proposer = _poa_proposer()
        proposer._pbft_consensus = pbft  # type: ignore[assignment]
        proposer._multi_validator = pbft.consensus  # type: ignore[assignment]

        async def _fake_collect(block, transactions=None, round_number=None, **_kw):
            return [{"validator": ADDR2, "signature": "0x00"}] * 5

        proposer._collect_attestations = _fake_collect  # type: ignore[assignment]
        monkeypatch.setattr(settings, "multi_validator_min_attestations", 0)

        block = SimpleNamespace(height=HEIGHT, proposer=ADDR1)
        metadata: dict[str, Any] = {}
        ok = await proposer._collect_and_gate_attestations(block, BH, metadata, round_number=VIEW)  # type: ignore[arg-type]
        assert ok is False, "a block with only 2 votes must not be saved by its own maker when one validator is off"
        assert "pbft_certificate" not in metadata
