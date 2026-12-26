"""#5334 — VALIDATOR_SET spelling must not split the maker schedule.

The audit (comments 160764/160766): `select_proposer` sorts the validator
addresses the way they are written in the settings, the round change sorts
them in `canonical_address()` form — and upper- and lower-case letters sort
differently, so an all-lower-case `VALIDATOR_SET` makes the turn list and the
round change name different makers. The chain does not stop, but it loses
rounds after every broken-off vote (measured: done in round 3 instead of
round 1).

The fix: one normalization at the ingestion boundary — every validator
address enters the consensus records in `canonical_address()` form, and the
keys file and the env-sync comparisons follow the same rule, so raw spelling
can never again reach a sort or a comparison.

Pins (the key material is chosen so the canonical sort order and the
lower-case sort order DIFFER — the premise is asserted explicitly, so a key
rotation can never silently defuse the test):

- p1  lower-case `VALIDATOR_SET`: the turn list names exactly the makers the
      canonical schedule names, in the canonical form — pre-fix it named
      lower-case makers in lower-case order;
- p2  control: canonical spelling was never broken — same pin, canonical input;
- p3  `VALIDATOR_KEYS` is spelling-independent: a keys file written in lower
      case still resolves the signing key for a canonically-scheduled
      proposer (the auditor's "looked up by the same text" warning);
- p4  the env-sync is spelling-independent: a `VALIDATOR_SET` written in
      lower case does not mass-deactivate a canonically-keyed validator
      table, and the reverse.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from aitbc.crypto.crypto import derive_ethereum_address
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft_view_change import scheduled_proposer
from aitbc_chain.config import settings

# Key material whose canonical sort order differs from the lower-case sort
# order — found by enumeration, fixed forever: canonical has uppercase D
# (0x44) sorting before lowercase a (0x61) where lower-case spelling sorts
# a before d.
KEYS = ["0x" + f"{i:02x}" * 32 for i in (33, 34, 35, 36)]
ADDRS = [derive_ethereum_address(k) for k in KEYS]

CANON_ORDER = [a.lower() for a in sorted(ADDRS)]
LOWER_ORDER = sorted(a.lower() for a in ADDRS)


def _premise_orders_diverge():
    assert CANON_ORDER != LOWER_ORDER, (
        "the key material lost its divergence property — the test is vacuous; "
        "canonical order "
        + str([a[:10] for a in sorted(ADDRS)])
        + " vs lower "
        + str([a[:10] for a in sorted(a.lower() for a in ADDRS)])
    )


def _consensus_with_spelling(monkeypatch, spelling) -> MultiValidatorPoA:
    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    entries = [{"address": spelling(a), "stake": "1000"} for a in ADDRS]
    monkeypatch.setattr(settings, "validator_set", json.dumps(entries))
    mv = MultiValidatorPoA("spell5334", load_state=False)
    for v in entries:
        mv.add_validator(v["address"], Decimal("1000"))
        # promote through whatever key the table actually carries — the pin
        # must not assume the ingestion form it tests
        for stored in list(mv.validators):
            if stored.lower() == v["address"].lower():
                mv.validators[stored].role = ValidatorRole.VALIDATOR
    return mv


@pytest.mark.parametrize("view", range(4))
def test_p1_lowercase_turn_list_matches_canonical_schedule(monkeypatch, view):
    _premise_orders_diverge()
    mv = _consensus_with_spelling(monkeypatch, str.lower)
    height = 10
    expected = scheduled_proposer(ADDRS, height, view)
    maker = mv.select_proposer(height, view)
    assert maker == expected, (
        f"view {view}: the turn list names {maker[:12] if maker else maker}, "
        f"the canonical schedule names {expected[:12]} — the round change "
        "follows the canonical list, so every broken-off vote loses rounds"
    )


@pytest.mark.parametrize("view", range(4))
def test_p2_canonical_control(monkeypatch, view):
    mv = _consensus_with_spelling(monkeypatch, lambda a: a)
    height = 10
    expected = scheduled_proposer(ADDRS, height, view)
    assert mv.select_proposer(height, view) == expected


def test_p3_validator_keys_spelling_independent(monkeypatch):
    """A lower-case keys file must still sign for a canonically-named turn."""
    from aitbc_chain.consensus.poa import _PoaBaseMixin

    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    keys_json = json.dumps({a.lower(): KEYS[i] for i, a in enumerate(ADDRS)})
    monkeypatch.setattr(settings, "validator_keys", keys_json)

    host = object.__new__(_PoaBaseMixin)

    class _Log:
        def info(self, *a, **k):
            pass

        def warning(self, *a, **k):
            pass

    host._logger = _Log()
    host._validator_keys = {}

    class _Cfg:
        chain_id = "spell5334keys"

    host._config = _Cfg()
    host._load_validator_keys()
    canonical_proposer = scheduled_proposer(ADDRS, 10, 0)
    assert host._validator_keys.get(canonical_proposer) is not None, (
        "the canonically-scheduled proposer finds no signing key in a "
        "lower-case keys file — the node goes silent on exactly its own turns"
    )


def test_p4_env_sync_spelling_independent(monkeypatch):
    """Membership sync must compare canonical forms: a lower-case
    VALIDATOR_SET must not deactivate a canonically-keyed table."""
    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    mv = MultiValidatorPoA("spell5334sync", load_state=False)
    for a in ADDRS:
        mv.add_validator(a, Decimal("1000"))
    for stored in list(mv.validators):
        mv.validators[stored].role = ValidatorRole.VALIDATOR
        mv.validators[stored].is_active = True
    # the env list written in lower case — the operator's spelling must not
    # matter to a membership comparison
    env_addresses = {a.lower() for a in ADDRS}
    deactivated = mv.deactivate_absent_from(env_addresses)
    assert deactivated == [], (
        f"lower-case env spelling mass-deactivated {len(deactivated)} validators — "
        "the membership comparison is spelling-sensitive"
    )


def test_p5_settings_loader_keys_and_promotes_canonically(monkeypatch):
    """The settings path itself: a lower-case VALIDATOR_SET must land in the
    table canonical-keyed AND promoted — the promotion lookup keyed by raw
    text was exactly the coupling that silently benched the whole set."""
    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    entries = [{"address": a.lower(), "stake": "1000"} for a in ADDRS]
    monkeypatch.setattr(settings, "validator_set", json.dumps(entries))
    mv = MultiValidatorPoA("spell5334load", load_state=False)
    assert mv._load_validator_set_from_settings() is True
    for a in ADDRS:
        assert a in mv.validators, f"canonical key {a[:12]} missing — table holds {sorted(k[:10] for k in mv.validators)}"
        assert mv.validators[a].role == ValidatorRole.VALIDATOR, (
            f"{a[:12]} was not promoted — the raw-text follow-up lookup missed"
        )
        assert mv.validators[a].is_active is True


def test_p6_restore_rekeys_canonically(monkeypatch, tmp_path):
    """A row persisted in the pre-fix world carries the raw operator spelling
    in its keys. Restoring it must re-key canonically — otherwise the
    divergence survives every restart forever."""
    import uuid as _uuid

    from aitbc_chain.base_models import ConsensusState
    from aitbc_chain.metadata import chain_metadata
    from sqlmodel import create_engine

    chain_id = f"spell5334rst{_uuid.uuid4().hex[:8]}"
    db_path = tmp_path / f"{chain_id}.db"
    engine = create_engine(f"sqlite:///{db_path}")
    chain_metadata.create_all(engine)

    entries = {a.lower(): {"stake": "1000", "role": "validator", "is_active": True} for a in ADDRS}
    import json as _json

    from sqlmodel import Session as _Session

    with _Session(engine) as s:
        s.add(
            ConsensusState(
                chain_id=chain_id,
                current_view=0,
                current_sequence=0,
                current_epoch=0,
                validator_set_json=_json.dumps(entries),
            )
        )
        s.commit()

    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    monkeypatch.setattr(settings, "validator_set", "")

    import aitbc_chain.database as database

    monkeypatch.setattr(database, "session_scope", lambda cid, *a, **k: _session_scope_for(engine))
    mv = MultiValidatorPoA(chain_id, load_state=True)
    for a in ADDRS:
        assert a in mv.validators, (
            f"canonical key {a[:12]} missing after restore — the pre-fix spelling survived: "
            f"{sorted(k[:10] for k in mv.validators)}"
        )


def _session_scope_for(engine):
    from contextlib import contextmanager
    from sqlmodel import Session as _Session

    @contextmanager
    def scope():
        with _Session(engine) as s:
            yield s

    return scope()
