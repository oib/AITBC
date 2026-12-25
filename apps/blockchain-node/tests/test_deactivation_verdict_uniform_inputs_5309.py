"""#5309 leg-2 pins: the evidence verdict uses only consensus-uniform inputs.

The audit: the verdict on deactivation evidence depends on host-local settings
(``VALIDATOR_SET`` env parse in the uc/vc contexts; env
``consensus_domain_separation_height`` / legacy-window in signature
verification). Differently configured honest hosts would write or miss the same
removal — a consensus-splitting divergence exactly when chain slashing arms.
Leg 2 removes every host-local read from the verdict path: the validator set is
the chain parameter ``validator_deactivation_canonical_validator_set`` (the
exact preimage the digest parameters pin) and the domain-separation heights are
chain parameters read at the apply height. Unset parameters mean exactly what
unset env meant — applied uniformly.

Pins:
  p1  canonical-set helper: unset/malformed/unsorted/duplicated/non-canonical -> None
  p2  canonical-set helper: a strict sorted canonical set round-trips
  p3  uc context: divergent VALIDATOR_SET env — identical context (env has zero effect)
  p4  vc validator set: divergent VALIDATOR_SET env — identical set
  p5  digest cross-check preserved: match -> context builds; mismatch -> fail closed
  p6  KILLER: verdict on unlabeled evidence above an armed cutover — identical
      (failing) verdict across divergent env cutover values
  p7  complement: cutover unset — the same evidence verifies, again uniformly
  p8  ratchet: the verdict module carries no host-env reads
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import Session

from aitbc_chain.base_models import ChainParameter
from aitbc_chain.config import settings
from aitbc_chain.consensus.slashing import SlashingManager
from aitbc_chain.state.deactivation_evidence import verify_deactivation_evidence


def _helpers():
    """Lazy private-import — pre-fix these names do not exist, but the killer
    pins (p6/p7) must still collect and demonstrate the behavioral red."""
    from aitbc_chain.state.deactivation_evidence import _canonical_validator_set, _uc_context, _vc_validator_set

    return _canonical_validator_set, _uc_context, _vc_validator_set


from .test_apply_parity import CHAIN
from .consensus.test_deactivation_evidence_1263 import (
    _signed_equivocation_event,
    _v2_payload,
)
from .consensus.test_validator_deactivation_1198 import _engine

ADDR_KEY = "0x" + "55" * 32
from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402

ADDR = derive_ethereum_address(ADDR_KEY)
V1 = derive_ethereum_address("0x" + "11" * 32)
V2A = derive_ethereum_address("0x" + "22" * 32)
V3 = derive_ethereum_address("0x" + "33" * 32)
SORTED_SET = sorted([V1, V2A, V3])
CANONICAL_PARAM = "\n".join(SORTED_SET)

import hashlib  # noqa: E402


def _digest(entries) -> str:
    return hashlib.sha256("\n".join(sorted(entries)).encode()).hexdigest()


def _param(session: Session, name: str, value: str, height: int = 0) -> None:
    session.add(ChainParameter(chain_id=CHAIN, parameter=name, value=value, applied_height=height))
    session.commit()


def _seed_uc_params(session: Session) -> None:
    _param(session, "unlock_proof_uc_enabled", "true")
    _param(session, "unlock_proof_uc_min_responses", "1")
    _param(session, "unlock_proof_uc_max_age_seconds", "600")
    _param(session, "unlock_proof_uc_validator_set_digest", _digest(SORTED_SET))
    _param(session, "validator_deactivation_canonical_validator_set", CANONICAL_PARAM)


BLOCK_TIME = datetime(2026, 1, 1, tzinfo=UTC)


class TestCanonicalValidatorSet:
    def test_p1_unset_and_malformed_fail_closed(self, tmp_path):
        with Session(_engine(tmp_path)) as session:
            _canonical_validator_set, _, _ = _helpers()
            assert _canonical_validator_set(session, CHAIN, 10) is None
            for bad in (
                "not-an-address",
                CANONICAL_PARAM.upper().replace("0X", "0x"),  # non-canonical case
                "\n".join(reversed(SORTED_SET)),  # unsorted
                CANONICAL_PARAM + "\n" + SORTED_SET[0],  # duplicated
                "",
            ):
                _param(session, "validator_deactivation_canonical_validator_set", bad)
                assert _canonical_validator_set(session, CHAIN, 10) is None, bad
                session.query(ChainParameter).delete()
                session.commit()

    def test_p2_strict_set_round_trips(self, tmp_path):
        _canonical_validator_set, _, _ = _helpers()
        with Session(_engine(tmp_path)) as session:
            _param(session, "validator_deactivation_canonical_validator_set", CANONICAL_PARAM)
            assert _canonical_validator_set(session, CHAIN, 10) == frozenset(SORTED_SET)


class TestEnvHasZeroEffect:
    def test_p3_uc_context_identical_across_divergent_env(self, tmp_path, monkeypatch):
        _, _uc_context, _ = _helpers()
        with Session(_engine(tmp_path)) as session:
            _seed_uc_params(session)
            results = []
            for env_value in ('[{"address":"0xdeaddeaddeaddeaddeaddeaddeaddeaddeaddead","stake":"1"}]', "", "garbage"):
                monkeypatch.setattr(settings, "validator_set", env_value)
                ctx = _uc_context(session, CHAIN, 10, BLOCK_TIME)
                results.append(None if ctx is None else (frozenset(ctx.validator_set), ctx.min_responses, ctx.max_age))
            assert results[0] is not None
            assert results[0] == results[1] == results[2], "uc context must not depend on the host env"

    def test_p4_vc_validator_set_identical_across_divergent_env(self, tmp_path, monkeypatch):
        _, _, _vc_validator_set = _helpers()
        with Session(_engine(tmp_path)) as session:
            _param(session, "validator_deactivation_canonical_validator_set", CANONICAL_PARAM)
            _param(session, "validator_deactivation_pbft_view_change_validator_set_digest", _digest(SORTED_SET))
            results = []
            for env_value in ('[{"address":"0xdeaddeaddeaddeaddeaddeaddeaddeaddeaddead","stake":"1"}]', "", "garbage"):
                monkeypatch.setattr(settings, "validator_set", env_value)
                results.append(_vc_validator_set(session, CHAIN, 10))
            assert results[0] == frozenset(SORTED_SET)
            assert results[0] == results[1] == results[2], "vc validator set must not depend on the host env"

    def test_p5_digest_mismatch_still_fails_closed(self, tmp_path):
        _, _uc_context, _ = _helpers()
        with Session(_engine(tmp_path)) as session:
            _seed_uc_params(session)
            assert _uc_context(session, CHAIN, 10, BLOCK_TIME) is not None
        with Session(_engine(tmp_path)) as session:
            session.query(ChainParameter).delete()
            session.commit()
            _param(session, "unlock_proof_uc_enabled", "true")
            _param(session, "unlock_proof_uc_min_responses", "1")
            _param(session, "unlock_proof_uc_max_age_seconds", "600")
            _param(session, "unlock_proof_uc_validator_set_digest", "0" * 64)
            _param(session, "validator_deactivation_canonical_validator_set", CANONICAL_PARAM)
            assert _uc_context(session, CHAIN, 10, BLOCK_TIME) is None


def _uniformity_verdicts(tmp_path, monkeypatch, cutover_param: str | None) -> list:
    """Run the full verdict on the same unlabeled evidence under three divergent
    env cutover values; return the verdicts. Post-fix the env must have zero
    effect — the chain parameter alone decides."""
    verdicts = []
    for env_cutover in (None, 1, 99999):
        monkeypatch.setattr(settings, "consensus_domain_separation_height", env_cutover)
        mgr = SlashingManager()
        _signed_equivocation_event(mgr, ADDR, ADDR_KEY, round_in_payload=True, request_round=3)
        payload = _v2_payload(mgr, ADDR)
        dbdir = tmp_path / f"db{env_cutover}"
        dbdir.mkdir()
        with Session(_engine(dbdir)) as session:
            if cutover_param is not None:
                session.add(
                    ChainParameter(
                        chain_id="test-chain",
                        parameter="consensus_domain_separation_height",
                        value=cutover_param,
                        applied_height=0,
                    )
                )
                session.commit()
            verdicts.append(
                verify_deactivation_evidence(
                    payload,
                    chain_id="test-chain",
                    validator_addr=payload["validator_address"],
                    evidence_hash=payload["evidence_hash"],
                    session=session,
                    block_height=12,
                    block_time=BLOCK_TIME,
                )
            )
    return verdicts


class TestKillerUniformVerdict:
    def test_p6_armed_cutover_failing_verdict_is_uniform(self, tmp_path, monkeypatch):
        # cutover armed at 5, the evidence sits at height 11 — the unlabeled
        # legacy signatures must be rejected, on every host identically.
        verdicts = _uniformity_verdicts(tmp_path, monkeypatch, "5")
        assert all(v is not None for v in verdicts), verdicts
        assert len(set(verdicts)) == 1, f"divergent verdicts across env: {verdicts}"

    def test_p7_unset_cutover_verifying_verdict_is_uniform(self, tmp_path, monkeypatch):
        # no cutover pinned — legacy verification, on every host identically.
        verdicts = _uniformity_verdicts(tmp_path, monkeypatch, None)
        assert verdicts == [None, None, None], f"evidence must verify uniformly regardless of env: {verdicts}"


def test_p8_verdict_module_carries_no_host_env_reads():
    """Ratchet: the verdict module must not reintroduce host-local inputs."""
    import inspect

    import aitbc_chain.state.deactivation_evidence as module

    source = inspect.getsource(module)
    assert "validator_addresses()" not in source
    assert "legacy_attestation_dual_accept_open" not in source
    assert "getattr(settings" not in source
