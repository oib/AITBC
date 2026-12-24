"""#3848 pins — PBFT vote-evidence lists are a bounded detection window.

Pre-fix ``prepare_messages``/``commit_messages`` appended forever (~tens of
MB/day per validator) and every vote paid an O(n) conflict scan. Records for
sequences more than ``pbft_vote_evidence_window_blocks`` below the last
decided sequence are now pruned on record; ``sequence_number=None`` legacy
records are always kept (view-only matching can span heights, #2147).

#5214: the window counts from the stored chain head — ``_pbft_sequence``
is never advanced on a running node, so the pre-#5214 floor never moved and
nothing was ever pruned. These tests therefore drive real chain heads in a
scratch chain.db instead of setting the counter by hand (the hand-set shape
is exactly why the pre-#5214 suite passed while the limit never worked live).
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace


from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.config import settings

A = "0x1111111111111111111111111111111111111111"
B = "0x2222222222222222222222222222222222222222"


import itertools

_CHAIN_SEQ = itertools.count()


def _poa() -> MultiValidatorPoA:
    # unique chain id per test — the scratch chain.db persists across tests in
    # the session data dir, and equal hashes at equal heights collide (#5214).
    poa = MultiValidatorPoA(f"chain-3848-{next(_CHAIN_SEQ)}", load_state=False)
    for addr in (A, B):
        poa.add_validator(addr, 1000.0)
        poa.validators[addr].role = ValidatorRole.VALIDATOR
    return poa


def _stored_head(poa: MultiValidatorPoA, height: int) -> None:
    """Materialize the scratch chain.db with a sealed head at ``height`` —
    the shape a running node actually has when the window prunes (#5214)."""
    from datetime import UTC, datetime

    from aitbc_chain.database import session_scope
    from aitbc_chain.models import Block

    from tests.consensus.test_pbft_view_change_2005 import _chain_db

    _chain_db(poa.chain_id)
    now = datetime.now(UTC)
    with session_scope(poa.chain_id) as session:
        for h in range(max(0, height - 1), height + 1):
            session.add(
                Block(
                    chain_id=poa.chain_id,
                    height=h,
                    hash=f"0x{h:064x}",
                    parent_hash=f"0x{h - 1:064x}",
                    proposer="0x" + "00" * 20,
                    timestamp=now,
                    tx_count=0,
                )
            )
        session.commit()


def _msg(sender: str, block_hash: str, seq: int | None, view: int) -> SimpleNamespace:
    return SimpleNamespace(
        message_type=SimpleNamespace(value="prepare"),
        sender=sender,
        view_number=view,
        sequence_number=seq,
        digest=hashlib.sha256(f"{block_hash}:{seq}:{view}".encode()).hexdigest(),
        block_hash=block_hash,
        signature="0x" + "11" * 65,
    )


def _sequences(records: list[dict]) -> list[int | None]:
    return [r.get("sequence_number") for r in records]


def test_records_below_window_pruned_on_next_record():
    """Unfixed: the list grows forever; fixed: seq < _pbft_sequence - window drops."""
    poa = _poa()
    _stored_head(poa, 1000)  # window 64 -> floor 936
    assert poa.record_prepare(A, "0xaa", 1, message=_msg(A, "0xaa", 100, 1)) is True
    # Each subsequent record prunes the below-floor records ahead of it.
    assert poa.record_prepare(A, "0xbb", 1, message=_msg(A, "0xbb", 500, 1)) is True
    assert poa.record_prepare(A, "0xcc", 1, message=_msg(A, "0xcc", 999, 1)) is True
    seqs = _sequences(poa.prepare_messages[A])
    assert 100 not in seqs and 500 not in seqs
    assert 999 in seqs


def test_records_inside_window_survive():
    poa = _poa()
    _stored_head(poa, 1000)
    for seq in (936, 950, 999):
        assert poa.record_prepare(A, f"0x{seq:02x}", 1, message=_msg(A, f"0x{seq:02x}", seq, 1)) is True
    assert _sequences(poa.prepare_messages[A]) == [936, 950, 999]


def test_unknown_sequence_records_never_pruned():
    """message=None records carry no sequence_number — kept forever per #2147."""
    poa = _poa()
    _stored_head(poa, 1000)
    # Distinct rounds: a seq-None record conflicts view-only within its own
    # round (#2147), so same-round records would (correctly) flag equivocation.
    assert poa.record_prepare(A, "0xaa", 1) is True  # no message -> seq None
    assert poa.record_prepare(A, "0xbb", 2, message=_msg(A, "0xbb", 100, 2)) is True
    assert poa.record_prepare(A, "0xcc", 3, message=_msg(A, "0xcc", 999, 3)) is True
    seqs = _sequences(poa.prepare_messages[A])
    assert None in seqs and 999 in seqs and 100 not in seqs


def test_commit_store_pruned_too():
    poa = _poa()
    _stored_head(poa, 1000)
    m = _msg(A, "0xaa", 100, 1)
    m.message_type = SimpleNamespace(value="commit")
    assert poa.record_commit(A, "0xaa", 1, message=m) is True
    m2 = _msg(A, "0xbb", 999, 1)
    m2.message_type = SimpleNamespace(value="commit")
    assert poa.record_commit(A, "0xbb", 1, message=m2) is True
    m3 = _msg(A, "0xcc", 999, 2)
    m3.message_type = SimpleNamespace(value="commit")
    assert poa.record_commit(A, "0xcc", 2, message=m3) is True
    assert _sequences(poa.commit_messages[A]) == [999, 999]


def test_equivocation_inside_window_still_detected():
    """Pruning must not blunt same-slot conflict detection."""
    poa = _poa()
    _stored_head(poa, 1000)
    assert poa.record_prepare(A, "0xaa", 5, message=_msg(A, "0xaa", 990, 5)) is True
    # Same (seq, round) slot, different hash -> Byzantine evidence.
    assert poa.record_prepare(A, "0xbb", 5, message=_msg(A, "0xbb", 990, 5)) is False
    assert poa.get_slashing_history() != []


def test_window_disabled_keeps_unbounded_lists(monkeypatch):
    monkeypatch.setattr(settings, "pbft_vote_evidence_window_blocks", 0)
    poa = _poa()
    _stored_head(poa, 10_000)
    for seq in (1, 2, 3):
        assert poa.record_prepare(A, f"0x{seq:02x}", 1, message=_msg(A, f"0x{seq:02x}", seq, 1)) is True
    assert _sequences(poa.prepare_messages[A]) == [1, 2, 3]


def test_list_stays_bounded_over_many_sequences():
    """Memory bound: ~2 votes/sequence over 10x the window keeps ~window records."""
    poa = _poa()
    _stored_head(poa, 2000)
    window = int(settings.pbft_vote_evidence_window_blocks)
    for seq in range(2000 - 10 * window, 2000):
        assert (
            poa.record_prepare(A, f"0x{seq % 251:02x}", seq % 7 + 1, message=_msg(A, f"0x{seq % 251:02x}", seq, seq % 7 + 1))
            is True
        )
    kept = poa.prepare_messages[A]
    assert len(kept) <= 10 * window  # generous bound — real bound is ~window + in-flight
    assert all((s := r.get("sequence_number")) is None or s >= 2000 - window for r in kept)
