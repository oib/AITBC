"""#5335 AUDIT-CONS-REMOVAL-READ-FAILS-SILENT-1 — a failed removal read must not
count as "nobody was removed" in the strict era.

read_validator_deactivation_markers never raises — correct for quorum sizing
(empty = larger quorum = fail-safe), wrong for the turn list and the pre-vote
probe, which fail closed on an unreadable marker table. Pre-fix the strict-era
read swallowed the failure either way; the probe then waved through what it
was built to refuse. Pins: injected sessions see read failures raise (p1 turn
list, p2 vote list, p3 probe-level refusal semantics), production degrades
visibly without raising (p4), and a healthy read is unaffected (p5).
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole

from .test_validator_deactivation_1198 import _engine

CHAIN = "chain-5335"
ADDRS = ["0x" + c * 40 for c in ("11", "22", "33", "44")]
REMOVED = ADDRS[1]


def _poa() -> MultiValidatorPoA:
    poa = MultiValidatorPoA(CHAIN)
    for addr in ADDRS:
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a} for a in ADDRS]))
    monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 1)
    yield


def _broken_session(tmp_path) -> Session:
    """A scratch session whose database LACKS the validator_deactivation
    table — the auditor's exact failure shape."""
    engine = create_engine(f"sqlite:///{tmp_path / 'bare.db'}", echo=False)
    return Session(engine)


# p1 — turn list: with an injected session the read failure RAISES out of
# select_proposer; it must never resolve to "no removals" and deal the
# removed validator in.
def test_turn_list_injected_read_failure_raises(tmp_path):
    poa = _poa()
    poa._chain_state_session_factory = lambda: _broken_session_ctx(tmp_path)
    with pytest.raises(OperationalError) as excinfo:
        poa.select_proposer(12, 0)
    # the failure is the marker-table read itself, not some incidental error
    assert "validator_deactivation" in str(excinfo.value)


def _broken_session_ctx(tmp_path):
    class _Ctx:
        def __enter__(self):
            return _broken_session(tmp_path)

        def __exit__(self, *a):
            return False

    return _Ctx()


# p2 — vote list: the shared helper raises for injected sessions too, so the
# certificate set derivation cannot mistake failure for absence.
def test_strict_certificate_set_injected_read_failure_raises(tmp_path):
    poa = _poa()
    poa._chain_state_session_factory = lambda: _broken_session_ctx(tmp_path)
    with pytest.raises(OperationalError):
        poa.strict_certificate_validator_set(12)


# p3 — the probe wiring: the fail-closed design says a verifier whose reads
# raise must refuse. The probe injects its scratch session through the same
# factory path — the raise is the refusal signal it relies on (#1940).
def test_probe_shape_scratch_session_read_failure_propagates(tmp_path):
    poa = _poa()
    scratch = _broken_session(tmp_path)
    from contextlib import nullcontext

    poa._chain_state_session_factory = lambda: nullcontext(scratch)
    with pytest.raises(OperationalError):
        poa.select_proposer(12, 0)


# p4 — production (no injected factory): degradation is deliberate and
# visible — no raise, empty removals, error logged. Availability over crash:
# a node whose chain db is unreadable has bigger problems than a wrong turn,
# and the divergence report surfaces the gap.
def test_production_read_failure_degrades_without_raising(tmp_path, monkeypatch, caplog):
    poa = _poa()
    # no injected factory — the production split. Simulate the audit's exact
    # failure (the read raising OperationalError on a missing table): the
    # degradation must absorb it — log, treat as no-removals, keep selecting.
    import logging

    def _boom():
        raise OperationalError("SELECT", {}, Exception("no such table: validator_deactivation"))

    monkeypatch.setattr(poa, "_chain_state_session", _boom)
    with caplog.at_level(logging.ERROR):
        result = poa.select_proposer(12, 0)
    assert result is not None  # no exception escaped; a proposer is still selected


# p5 — healthy reads unaffected: real table present, removal sealed — the
# strict-era exclusion still applies exactly as #5331 pinned.
def test_healthy_read_still_excludes_the_removed_validator(tmp_path):
    from aitbc_chain.base_models import ValidatorDeactivation

    session = Session(_engine(tmp_path))
    session.add(
        ValidatorDeactivation(
            chain_id=CHAIN,
            validator_address=REMOVED,
            evidence_hash="0x" + "ee" * 32,
            deactivation_tx_hash="tx",
            block_height=10,
        )
    )
    session.commit()
    poa = _poa()
    from contextlib import nullcontext

    poa._chain_state_session_factory = lambda: nullcontext(session)
    turns = {poa.select_proposer(12, r) for r in range(8)}
    assert REMOVED not in turns
