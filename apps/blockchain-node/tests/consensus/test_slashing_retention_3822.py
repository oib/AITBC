"""#3822 — slashing-history retention stays bounded without eating live evidence.

The count caps added by #2118/#2131 are bounded by default (#2169); these pins cover the
remaining retention rules: a missing settings attribute must never fall back to unbounded,
and age pruning may remove only unsigned advisory DOUBLE_SIGN records that are beyond the
on-chain evidence TTL *plus* the reorg finality margin. Signature-bearing and levied records
are never age-pruned.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest

from aitbc_chain.base_models import Block, ChainParameter
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA
from aitbc_chain.consensus.slashing import SlashingManager, _max_events_per_height, _persist_max_per_validator
from aitbc_chain.database import session_scope

from .test_validator_deactivation_1198 import _chain_db, _consensus

V1 = "0x" + "11" * 20
HEAD = 200
TTL = "100"
# Default finality depth is 10, so the retention floor is 200 - 100 - 10 = 90.
# Heights < 90 are outside the evidence horizon even after a finality-depth reorg.
RETENTION_FLOOR = 90


@pytest.fixture(autouse=True)
def _caps_uncapped(monkeypatch):
    """These tests exercise age retention, not the orthogonal count caps."""
    monkeypatch.setattr(settings, "slashing_max_events_per_height", 0)
    monkeypatch.setattr(settings, "slashing_history_persist_max_per_validator", 0)


def test_missing_settings_attributes_fall_back_to_bounded_defaults(monkeypatch):
    monkeypatch.delattr(settings, "slashing_max_events_per_height")
    monkeypatch.delattr(settings, "slashing_history_persist_max_per_validator")
    assert _max_events_per_height() == 8
    assert _persist_max_per_validator() == 1000


def _double_sign(mgr: SlashingManager, i: int, height: int):
    ev = mgr.detect_double_sign(V1, f"0x{i:064x}", f"0x{i + 10**6:064x}", height)
    assert ev is not None
    return ev


def _signed(ev) -> None:
    ev.evidence = json.dumps(
        {
            "kind": "attestation_equivocation",
            "height": ev.block_height,
            "block_hash_a": ev.hash_a,
            "block_hash_b": ev.hash_b,
            "attestations": [
                {"hash": ev.hash_a, "signature": "0x1"},
                {"hash": ev.hash_b, "signature": "0x2"},
            ],
        },
        sort_keys=True,
    )


def _retention_events() -> tuple[list, object, object, object, object, object]:
    mgr = SlashingManager()
    old_unsigned = _double_sign(mgr, 1, RETENTION_FLOOR - 1)
    margin_unsigned = _double_sign(mgr, 2, RETENTION_FLOOR)
    fresh_unsigned = _double_sign(mgr, 3, HEAD - 100)  # exactly at the TTL boundary: not expired
    old_signed = _double_sign(mgr, 4, RETENTION_FLOOR - 1)
    _signed(old_signed)
    old_levied = _double_sign(mgr, 5, RETENTION_FLOOR - 1)
    old_levied.stake_before = Decimal("1000")
    old_levied.slashed_amount = Decimal("500")
    old_unavailable = mgr.detect_unavailability(V1, 3, RETENTION_FLOOR - 1)
    assert old_unavailable is not None
    events = [old_unsigned, margin_unsigned, fresh_unsigned, old_signed, old_levied, old_unavailable]
    return events, old_unsigned, margin_unsigned, fresh_unsigned, old_signed, old_levied


def _persisted_chain(events: list, *, with_ttl: bool = True) -> str:
    chain_id = f"slash-ret-{uuid.uuid4().hex[:8]}"
    _chain_db(chain_id)
    with session_scope(chain_id) as session:
        session.add(
            Block(
                chain_id=chain_id,
                height=HEAD,
                hash="0x" + "aa" * 32,
                parent_hash="0x" + "00" * 32,
                proposer=V1,
            )
        )
        if with_ttl:
            session.add(
                ChainParameter(
                    chain_id=chain_id,
                    parameter="validator_deactivation_evidence_ttl_blocks",
                    value=TTL,
                    applied_height=0,
                )
            )
        session.commit()
    c = _consensus(chain_id, V1)
    c._slashing_manager.slashing_events.extend(events)
    assert c.save_state() is True
    return chain_id


def test_load_prunes_only_expired_unsigned_advisory_double_signs():
    events, old_unsigned, margin_unsigned, fresh_unsigned, old_signed, old_levied = _retention_events()
    chain_id = _persisted_chain(events, with_ttl=True)

    fresh = MultiValidatorPoA(chain_id)
    loaded = fresh._slashing_manager.slashing_events

    assert old_unsigned not in loaded
    assert margin_unsigned in loaded  # finality margin: == floor is retained
    assert fresh_unsigned in loaded  # inside the evidence TTL horizon: never age-pruned
    assert old_signed in loaded  # verifiable evidence is never age-pruned
    assert old_levied in loaded  # a levied penalty is the audit record of money deducted
    assert any(e.condition.value == "unavailable" and e.block_height == RETENTION_FLOOR - 1 for e in loaded)
    assert fresh._slashing_manager.pruned_summary[V1]["count"] == 1
    assert len(fresh._slashing_manager.pruned_summary[V1]["digest"]) == 64


def test_no_evidence_ttl_means_no_age_pruning():
    events, old_unsigned, *_ = _retention_events()
    chain_id = _persisted_chain(events, with_ttl=False)

    fresh = MultiValidatorPoA(chain_id)

    assert old_unsigned in fresh._slashing_manager.slashing_events
    assert len(fresh._slashing_manager.slashing_events) == len(events)
    assert fresh._slashing_manager.pruned_summary == {}


def test_cache_hit_still_applies_retention_as_the_head_advances():
    mgr = SlashingManager()
    aging = _double_sign(mgr, 20, 95)
    fresh_evidence = _double_sign(mgr, 21, 105)
    chain_id = _persisted_chain([aging, fresh_evidence], with_ttl=True)
    reader = MultiValidatorPoA(chain_id)
    assert aging in reader._slashing_manager.slashing_events  # floor 90: nothing pruned yet

    with session_scope(chain_id) as session:
        session.add(
            Block(
                chain_id=chain_id,
                height=206,
                hash="0x" + "bb" * 32,
                parent_hash="0x" + "aa" * 32,
                proposer=V1,
            )
        )
        session.commit()

    assert reader.load_state() is True  # unchanged consensus row: cache hit, not a reparse
    assert aging not in reader._slashing_manager.slashing_events  # floor is now 96
    assert fresh_evidence in reader._slashing_manager.slashing_events
    assert reader._slashing_manager.pruned_summary[V1]["count"] == 1
