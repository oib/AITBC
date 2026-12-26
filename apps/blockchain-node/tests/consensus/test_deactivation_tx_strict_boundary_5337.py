"""#5337 verification pins — a chain removal written by the REAL transaction path
drives the strict-era consensus machinery with correct height-boundary semantics.

The auditor's disclosed gap (#5327 handoff): every strict-era stuck-height and
rotation harness seeds ValidatorDeactivation rows by direct insert. The real
path — authority-signed VALIDATOR_DEACTIVATE through apply_transaction_guarded
— was never connected to the strict-era consumers. These pins close that, and
verify the operational premises the rollout docs now rest on:

- p1  height boundary end-to-end: a marker applied at height H leaves the
      validator IN the strict set at H (markers at or below H-1 apply) and
      takes it OUT at H+1 — the off-by-one the direct-insert harnesses cannot
      measure, because they choose the write height by hand
- p2  the #5333 flag asymmetry, end-to-end: with CONSENSUS_CHAIN_SLASHING_ENABLED
      off, the strict derivation still excludes the tx-removed validator while
      the legacy read stays empty — "slashing disabled" never means inert
- p3  the ordering-rule premise: the same transaction signed by the wrong key
      writes NO marker — the do-not-sign discipline is enforceable in practice
      because the authority gate is real in the apply path, not just on paper
"""

from __future__ import annotations

import json

from sqlmodel import Session

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA
from aitbc_chain.state.state_transition import StateTransition

from ..test_apply_parity import CHAIN, PROVIDER
from .test_turn_list_strict_removals_5331 import ADDRS
from .test_validator_deactivation_1198 import (
    AUTH_KEY,
    BLOCK_TIME,
    _deactivation_tx,
    _engine,
    _markers,
    _seed_authority,
    _seed_bond,
)

WRITE_HEIGHT = 10
WRONG_KEY = "0x" + "77" * 32


def _strict_poa(monkeypatch, session: Session) -> MultiValidatorPoA:
    """Strict era armed from genesis; configured set = ADDRS + PROVIDER (the
    removal target is a configured validator, as in production)."""
    members = sorted(set(ADDRS) | {PROVIDER})
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 0)
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in members]))
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False, raising=False)
    poa = MultiValidatorPoA(CHAIN)
    poa._chain_state_session_factory = lambda: session
    return poa


def _apply_removal(engine, *, signer_key: str = AUTH_KEY) -> None:
    st = StateTransition()
    with Session(engine) as session:
        _seed_authority(session)
        _seed_bond(session)
        session.commit()
        tx = _deactivation_tx(signer_key=signer_key)
        st.apply_transaction_guarded(
            session, CHAIN, tx, "vd-5337", block_version=8, block_height=WRITE_HEIGHT, block_time=BLOCK_TIME
        )
        session.commit()


class TestRealTransactionStrictBoundary:
    def test_p1_height_boundary_end_to_end(self, tmp_path, monkeypatch):
        engine = _engine(tmp_path)
        _apply_removal(engine)
        with Session(engine) as session:
            markers = _markers(session, CHAIN)
            assert len(markers) == 1 and markers[0].block_height == WRITE_HEIGHT
            poa = _strict_poa(monkeypatch, session)
            assert PROVIDER in poa.strict_certificate_validator_set(WRITE_HEIGHT), (
                "marker applies at or below H-1 — not yet at H"
            )
            assert PROVIDER not in poa.strict_certificate_validator_set(WRITE_HEIGHT + 1), "removed from H+1 on"

    def test_p2_flag_off_strict_counts_legacy_blind(self, tmp_path, monkeypatch):
        engine = _engine(tmp_path)
        _apply_removal(engine)
        with Session(engine) as session:
            poa = _strict_poa(monkeypatch, session)
            strict_set = poa.strict_certificate_validator_set(WRITE_HEIGHT + 1)
            legacy_markers = poa._chain_deactivated_addresses(WRITE_HEIGHT + 1)
            assert PROVIDER not in strict_set, "strict derivation reads the tx-written marker ungated"
            assert PROVIDER not in legacy_markers, "legacy read stays empty with the flag off — the documented asymmetry"

    def test_p3_wrong_signer_writes_no_marker(self, tmp_path, monkeypatch):
        engine = _engine(tmp_path)
        _apply_removal(engine, signer_key=WRONG_KEY)
        with Session(engine) as session:
            assert _markers(session, CHAIN) == [], (
                "authority gate is real in the apply path — the do-not-sign discipline is enforceable"
            )
