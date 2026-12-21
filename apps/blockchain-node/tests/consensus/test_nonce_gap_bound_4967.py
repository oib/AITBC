"""DEFECT-NONCE-GAP-DEADLOCK-1 arm A (#4967) — the v34 deferral bound.

C's reproduction pins (``test_nonce_gap_deadlock_4967.py``) prove the
unbounded-deferral mechanism pre-rung: a state-rule rejection at nonce N
leaves same-sender txs at N+1… deferred forever — ``received_at`` refreshes
every requeue so ``mempool_entry_ttl`` never fires. Arm A (operator ruling
A+D, comment 148976; #4551 not a dev blocker per 149124) bounds the
deferral: at ``state_transition_v34_height``+ a nonce-ahead refusal may
defer only ``mempool_nonce_gap_deferral_ttl_seconds`` since first observed
deferral, then goes terminal as ``nonce_gap_unfilled`` — evicted, stamped
into ``rejected_txs`` block metadata, honest status instead of limbo.

The bound clock is proposer-local wall time (``proposer._nonce_gap_deferrals``,
tx_hash -> first-deferral timestamp): never committed, never in block
metadata — only the outcome propagates. ``setdefault`` semantics mean the
requeue cycle cannot refresh the clock (the ``received_at`` bug analogue).
"""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aitbc_chain.base_models import Account, _to_ait_address  # noqa: E402
from aitbc_chain.config import settings  # noqa: E402
from aitbc_chain.consensus.poa import PoAProposer  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc.utils import sign_transaction_data  # noqa: E402
from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402
from sqlmodel import Session, create_engine  # noqa: E402

CHAIN = "nonce-gap-bound-4967"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_S = "0x" + "11" * 32
SENDER = derive_ethereum_address(KEY_S)
SENDER_CANON = _to_ait_address(SENDER)
RECIPIENT = "0x" + "bb" * 20


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(engine)
    return engine


def _proposer() -> PoAProposer:
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(chain_id=CHAIN)
    proposer._logger = MagicMock()
    return proposer


def _tx(tx_hash: str, *, nonce: int, amount: int, fee: int = 1) -> SimpleNamespace:
    content: dict[str, Any] = {
        "from": SENDER,
        "to": RECIPIENT,
        "amount": amount,
        "fee": fee,
        "nonce": nonce,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
    }
    content["signature"] = sign_transaction_data(content, KEY_S)
    return SimpleNamespace(tx_hash=tx_hash, content=content, received_at=0.0, fee=fee, size_bytes=1)


def _account_map(session: Session) -> dict[str, Account]:
    account = session.get(Account, (CHAIN, SENDER_CANON))
    assert account is not None
    return {SENDER_CANON: account}


def _round(proposer, session, pending, rejected, next_height: int = 1):
    return proposer._process_proposal_txs(
        session,
        pending,
        _account_map(session),
        {},
        next_height=next_height,
        timestamp=T0,
        rejected=rejected,
    )


def _arm_v34(monkeypatch, pin_heights_above, ttl: float = 3600.0) -> None:
    """Arm the v34 rung at height 1 with a known deferral TTL."""
    pin_heights_above(34)  # future rungs (v35+) stay pinned off
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)  # nonce enforcement
    monkeypatch.setattr(settings, "state_transition_v34_height", 1)
    monkeypatch.setattr(settings, "mempool_nonce_gap_deferral_ttl_seconds", ttl)


def _dead_gap_setup(engine) -> tuple[Any, Any, Any]:
    """Seed sender balance; return (doomed nonce-0, follower nonce-1, follower nonce-2)."""
    doomed = _tx("0x" + "d0" * 32, nonce=0, amount=999_999)  # > balance: state reject
    follower1 = _tx("0x" + "f1" * 32, nonce=1, amount=5)
    follower2 = _tx("0x" + "f2" * 32, nonce=2, amount=5)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=0))
        session.commit()
    return doomed, follower1, follower2


def test_unarmed_height_defers_without_bound(tmp_path, monkeypatch, pin_heights_above):
    """Pre-v34 the bound does not exist: even a tracker entry older than any
    TTL cannot fire — the gate is what arms the bound, not the clock."""
    pin_heights_above(7)  # version resolves to 7 — v34 unset stays unarmed
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)
    monkeypatch.setattr(settings, "mempool_nonce_gap_deferral_ttl_seconds", 1.0)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        assert [tx for tx, _ in rejected] == [doomed]
        session.commit()

    # Simulate "first deferral" far in the past — unarmed path never
    # consults a tracker, so the tx still defers.
    proposer._nonce_gap_deferrals = {follower1.tx_hash: time.time() - 10_000}
    for _ in range(2):
        rejected = []
        with Session(engine) as session:
            _round(proposer, session, [follower1], rejected, next_height=2)
            assert rejected == []  # still withheld — no bound below v34
            session.commit()
    engine.dispose()


def test_armed_first_deferral_records_clock_and_withholds(tmp_path, monkeypatch, pin_heights_above):
    """v34 armed: first nonce-ahead refusal opens the deferral clock and is
    withheld exactly like pre-rung — the bound only bites with age."""
    _arm_v34(monkeypatch, pin_heights_above)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        assert [tx for tx, _ in rejected] == [doomed]
        session.commit()

    before = time.time()
    rejected = []
    with Session(engine) as session:
        _round(proposer, session, [follower1], rejected, next_height=2)
        assert rejected == []  # within TTL — deferred
        session.commit()
    tracker = proposer._nonce_gap_deferrals
    assert follower1.tx_hash in tracker
    assert before - 5 <= tracker[follower1.tx_hash] <= time.time() + 5
    engine.dispose()


def test_armed_expired_deferral_goes_terminal_nonce_gap_unfilled(tmp_path, monkeypatch, pin_heights_above):
    """The done_when: a deferral older than the TTL stops being withheld —
    the tx lands in ``rejected`` as ``nonce_gap_unfilled`` with the original
    refusal preserved, its clock is dropped, and the account nonce stays
    frozen (the gap itself is untouched — refill still works)."""
    _arm_v34(monkeypatch, pin_heights_above, ttl=60.0)
    engine = _engine(tmp_path)
    doomed, follower1, follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1, follower2], rejected)
        assert [tx for tx, _ in rejected] == [doomed]
        session.commit()

    # Age follower1's clock past the TTL; follower2 stays fresh.
    proposer._nonce_gap_deferrals[follower1.tx_hash] = time.time() - 120

    rejected = []
    with Session(engine) as session:
        processed, _changed, ok = _round(proposer, session, [follower1, follower2], rejected, next_height=2)
        assert ok is True
        assert processed == []
        assert len(rejected) == 1
        tx, reason = rejected[0]
        assert tx is follower1
        assert reason.startswith("nonce_gap_unfilled: ")
        assert "expected 0, got 1" in reason
        session.commit()

    # Expired tx's clock is consumed; the fresh one keeps deferring.
    tracker = proposer._nonce_gap_deferrals
    assert follower1.tx_hash not in tracker
    assert follower2.tx_hash in tracker
    with Session(engine) as session:
        assert session.get(Account, (CHAIN, SENDER_CANON)).nonce == 0
    engine.dispose()


def test_requeue_cannot_refresh_the_clock(tmp_path, monkeypatch, pin_heights_above):
    """The received_at bug analogue: repeated drain->defer->requeue rounds
    must NOT restart the bound — ``setdefault`` keeps the first-seen time,
    so a dead gap expires after TTL of *first* deferral, not of last."""
    _arm_v34(monkeypatch, pin_heights_above, ttl=60.0)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        session.commit()
    first_seen = proposer._nonce_gap_deferrals[follower1.tx_hash]

    # Several more deferral rounds — the clock must not move.
    for height in range(2, 5):
        rejected = []
        with Session(engine) as session:
            _round(proposer, session, [follower1], rejected, next_height=height)
            assert rejected == []
            session.commit()
    assert proposer._nonce_gap_deferrals[follower1.tx_hash] == first_seen

    # Age past TTL -> terminal on the next drain.
    proposer._nonce_gap_deferrals[follower1.tx_hash] = time.time() - 120
    rejected = []
    with Session(engine) as session:
        _round(proposer, session, [follower1], rejected, next_height=5)
        assert len(rejected) == 1
        assert rejected[0][1].startswith("nonce_gap_unfilled: ")
        session.commit()
    engine.dispose()


def test_reapply_sees_identical_decision(tmp_path, monkeypatch, pin_heights_above):
    """``_gate_reapply_matches`` re-runs ``_process_proposal_txs`` on the
    same inputs seconds later — the wall-clock bound must give the same
    filtered ``rejected`` list both times or the round aborts."""
    _arm_v34(monkeypatch, pin_heights_above, ttl=3600.0)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        first_pass = list(rejected)
        # Immediate re-apply on fresh maps, as the gate-release path does.
        rejected2: list[tuple[Any, str]] = []
        _round(proposer, session, [doomed, follower1], rejected2, next_height=1)
        assert [t.tx_hash for t, _ in rejected2] == [t.tx_hash for t, _ in first_pass]
        assert all(not r.startswith("nonce_gap_unfilled") for _, r in rejected2)
        session.commit()
    engine.dispose()


def test_ttl_zero_disables_the_bound(tmp_path, monkeypatch, pin_heights_above):
    """``mempool_nonce_gap_deferral_ttl_seconds <= 0`` is the operator escape
    hatch — armed rung but unbounded deferral, pre-rung semantics."""
    _arm_v34(monkeypatch, pin_heights_above, ttl=0.0)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        session.commit()
    # Even a pre-seeded ancient clock cannot expire: bounded=False.
    proposer._nonce_gap_deferrals = {follower1.tx_hash: time.time() - 10_000}
    rejected = []
    with Session(engine) as session:
        _round(proposer, session, [follower1], rejected, next_height=2)
        assert rejected == []
        session.commit()
    engine.dispose()


def test_nonce_below_stays_terminal_when_armed(tmp_path, monkeypatch, pin_heights_above):
    """Regression under the rung: nonce-BELOW refusals were always terminal
    — the bound must not defer them or touch their clocks."""
    _arm_v34(monkeypatch, pin_heights_above)
    engine = _engine(tmp_path)
    stale_tx = _tx("0x" + "77" * 32, nonce=0, amount=5)

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=1))
        session.commit()

    proposer = _proposer()
    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [stale_tx], rejected)
        assert len(rejected) == 1
        assert "expected 1, got 0" in rejected[0][1]
        assert not rejected[0][1].startswith("nonce_gap_unfilled")
        session.commit()
    assert not getattr(proposer, "_nonce_gap_deferrals", {})
    engine.dispose()


def test_stale_clocks_pruned_for_txs_no_longer_deferred(tmp_path, monkeypatch, pin_heights_above):
    """A clock whose tx stopped hitting the nonce-ahead refusal (sealed,
    evicted, gone) is dropped once older than the TTL — a long-absent tx
    restarts with a fresh bound if it ever returns."""
    _arm_v34(monkeypatch, pin_heights_above, ttl=60.0)
    engine = _engine(tmp_path)
    doomed, follower1, _follower2 = _dead_gap_setup(engine)
    proposer = _proposer()

    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1], rejected)
        session.commit()
    # follower1 leaves the pool (never drained again); an unrelated
    # nonce-ahead tx keeps the filter busy so pruning runs.
    other = _tx("0x" + "0e" * 32, nonce=9, amount=5)
    proposer._nonce_gap_deferrals["0x" + "ee" * 32] = time.time() - 120  # stale, unseen
    rejected = []
    with Session(engine) as session:
        # 'other' defers fresh (expected 0, got 9); stale entry must prune.
        _round(proposer, session, [other], rejected, next_height=2)
        assert rejected == []
        session.commit()
    tracker = proposer._nonce_gap_deferrals
    assert "0x" + "ee" * 32 not in tracker
    assert other.tx_hash in tracker
    assert follower1.tx_hash in tracker  # still fresh — not yet past TTL
    engine.dispose()
