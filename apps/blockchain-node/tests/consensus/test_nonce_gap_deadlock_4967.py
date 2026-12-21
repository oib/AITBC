"""DEFECT-NONCE-GAP-DEADLOCK-1 (#4967) — reproduction pins for the livelock.

Player evidence (prod bc-2, S99 leg 8): a ``LIQUIDITY_WITHDRAW`` at nonce
331 apply-rejected on the lock rule — terminal ``rejected``, nonce NOT
consumed. Two ``LIQUIDITY_CLAIM`` txs at nonces 332/333 then sat
``state: pending`` forever: every proposal drains them (contiguous within
the pool), apply refuses ``Invalid nonce ... expected 331, got 332/333``,
``_drop_deferrable_nonce_rejections`` withholds the refusal as premature
(#4810 — correct for *temporary* gaps), and ``_requeue_unsealed_after_seal``
returns them to the pool with a fresh ``received_at`` — so the 1h mempool
TTL never fires and the cycle repeats every block.

These pins reproduce the mechanism with plain TRANSFERs: a state-rule
rejection at nonce N (insufficient balance — post-``_vt_nonce``, pre-apply
write) followed by same-sender txs at N+1/N+2. Deferral is correct while
the gap can still fill; the defect is that a *provably dead* gap has no
bound — no TTL, no attempt cap, no terminal status.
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
from aitbc_chain.mempool import InMemoryMempool  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc.utils import sign_transaction_data  # noqa: E402
from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402
from sqlmodel import Session, create_engine  # noqa: E402

CHAIN = "nonce-gap-4967"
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


def _round(proposer, session, pending, rejected):
    return proposer._process_proposal_txs(
        session,
        pending,
        _account_map(session),
        {},
        next_height=1,
        timestamp=T0,
        rejected=rejected,
    )


def test_state_reject_at_nonce_n_defers_later_txs_indefinitely(tmp_path, monkeypatch, pin_heights_above):
    """The deadlock: nonce-0 tx dies on a state rule; nonce-1/2 txs defer
    every round — never rejected, never sealed, account nonce frozen."""
    pin_heights_above(7)
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)
    engine = _engine(tmp_path)

    doomed = _tx("0x" + "d0" * 32, nonce=0, amount=999_999)  # > balance: state reject
    follower1 = _tx("0x" + "f1" * 32, nonce=1, amount=5)
    follower2 = _tx("0x" + "f2" * 32, nonce=2, amount=5)

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=0))
        session.commit()

    proposer = _proposer()
    pending = [doomed, follower1, follower2]

    # Round 1: the doomed tx takes the nonce-0 slot, fails the balance
    # rule — terminal ``rejected``, nonce unconsumed. The followers hit
    # ``expected 0`` and are withheld as premature (deferred).
    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        processed, _changed, ok = _round(proposer, session, pending, rejected)
        assert ok is True
        assert processed == []
        assert [tx for tx, _ in rejected] == [doomed]
        assert "insufficient balance" in rejected[0][1].lower()
        session.commit()

    account_nonce = None
    with Session(engine) as session:
        account_nonce = session.get(Account, (CHAIN, SENDER_CANON)).nonce
    assert account_nonce == 0  # the dead tx did NOT consume its nonce

    # Rounds 2..4: the deferred pair is requeued each seal and drained
    # again — same deferral, forever. ``rejected`` stays empty for them:
    # the system deliberately keeps them alive with no bound.
    for _ in range(3):
        rejected = []
        with Session(engine) as session:
            processed, _changed, ok = _round(proposer, session, [follower1, follower2], rejected)
            assert ok is True
            assert processed == []
            assert rejected == []  # withheld — premature, not invalid
            session.commit()
        with Session(engine) as session:
            assert session.get(Account, (CHAIN, SENDER_CANON)).nonce == 0
    engine.dispose()


def test_gap_fill_with_fresh_nonce_recovers(tmp_path, monkeypatch, pin_heights_above):
    """The only recovery today: a NEW tx at the dead nonce seals, then the
    deferred run unblocks in order. Documents the manual path the wallet
    must perform (or automate) for the user."""
    pin_heights_above(7)
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)
    engine = _engine(tmp_path)

    doomed = _tx("0x" + "d0" * 32, nonce=0, amount=999_999)
    refill = _tx("0x" + "aa" * 32, nonce=0, amount=1)  # different hash, same slot
    follower1 = _tx("0x" + "f1" * 32, nonce=1, amount=5)
    follower2 = _tx("0x" + "f2" * 32, nonce=2, amount=5)

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=0))
        session.commit()

    proposer = _proposer()
    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        _round(proposer, session, [doomed, follower1, follower2], rejected)
        assert [tx for tx, _ in rejected] == [doomed]
        session.commit()

    # Recovery rounds: the refill seals at the free nonce-0 slot, then the
    # deferred followers unblock — how many land per round depends on the
    # block_version's intra-block nonce freshness (v23+ refreshes the
    # account row; older versions see one nonce advance per round). Feed
    # the still-pending followers back each round exactly as the requeue
    # path does, and assert they ALL seal within a bounded number of
    # rounds — the gap is dead, the run is not.
    sealed: list[Any] = []
    pending = [follower1, follower2]
    for _ in range(4):
        if not pending:
            break
        rejected2: list[tuple[Any, str]] = []
        with Session(engine) as session:
            batch = ([refill] if refill not in sealed else []) + pending
            processed, _changed, ok = _round(proposer, session, batch, rejected2)
            assert ok is True
            assert rejected2 == []
            sealed.extend(processed)
            pending = [tx for tx in pending if tx not in processed]
            session.commit()
    assert sealed == [refill, follower1, follower2]
    assert pending == []
    with Session(engine) as session:
        assert session.get(Account, (CHAIN, SENDER_CANON)).nonce == 3
    engine.dispose()


def test_requeue_refreshes_received_at_so_ttl_never_fires():
    """Mechanism pin for the persistence half: drain deletes the row and
    ``_requeue_tx_list`` re-adds via ``mempool.add`` — a fresh
    ``received_at`` each cycle, so ``mempool_entry_ttl`` (1h) can never
    evict a nonce-deferred tx."""
    mempool = InMemoryMempool(chain_id=CHAIN)
    content = {
        "from": SENDER,
        "to": RECIPIENT,
        "amount": 5,
        "fee": 1,
        "nonce": 7,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
        "signature": "0x" + "00" * 65,
    }
    tx_hash = mempool.add(dict(content), chain_id=CHAIN)
    first = mempool.list_transactions(chain_id=CHAIN)[0]
    assert first.tx_hash == tx_hash

    # Simulate one drain -> defer -> requeue cycle (the #4810 path calls
    # ``mempool.add(content, tx_hash=...)`` after ``_drop_entry``).
    mempool.drain(10, 1_000_000, chain_id=CHAIN)
    time.sleep(0.01)
    mempool.add(dict(content), chain_id=CHAIN, tx_hash=tx_hash)
    second = mempool.list_transactions(chain_id=CHAIN)[0]
    assert second.received_at > first.received_at
