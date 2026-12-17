"""MEMPOOL-STAKE-NONCE-ORDER-1 (#4810) — a gapped nonce defers, never rejects.

Repro on the drill2 mesh: ``aitbc wallet stake`` queues an unsigned
protocol write (STAKE_LOCK — nonce-exempt at apply, stamped with the
admission-time account nonce), then ``aitbc wallet send`` signs nonce 1 six
seconds later. Drain emits the sender's contiguous slotted run before
unsigned writes (#2944), so the send applied first, failed ``Invalid
nonce ... expected 0, got 1``, and was persisted ``rejected`` — terminal —
while the STAKE_LOCK that would have consumed nonce 0 sealed right behind
it. The send was premature, not invalid.

``_process_proposal_txs`` now withholds nonce-AHEAD refusals from
``rejected`` so the caller requeues the tx once the block is durable; the
next proposal seals it when the gap fills. Nonce-BELOW refusals stay
terminal — the nonce already moved past and can never seal.
"""

from __future__ import annotations

import sys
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
from aitbc_chain.consensus.poa_proposal_gates import _drop_deferrable_nonce_rejections  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc.utils import sign_transaction_data  # noqa: E402
from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402
from sqlmodel import Session, create_engine  # noqa: E402

CHAIN = "nonce-ahead-4810"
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


def _tx(tx_hash: str, *, nonce: int, signed: bool = True, amount: int = 5) -> SimpleNamespace:
    """A drained mempool tx. ``signed=False`` mimics a protocol-internal
    write: no envelope signature, nonce stamped but non-authoritative —
    apply rewrites it to the live account nonce (``use_account_nonce_override``).
    """
    content: dict[str, Any] = {
        "from": SENDER,
        "to": RECIPIENT,
        "amount": amount,
        "fee": 1,
        "nonce": nonce,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
    }
    if signed:
        content["signature"] = sign_transaction_data(content, KEY_S)
    return SimpleNamespace(tx_hash=tx_hash, content=content, received_at=0.0, fee=1, size_bytes=1)


def _account_map(session: Session) -> dict[str, Account]:
    account = session.get(Account, (CHAIN, SENDER_CANON))
    assert account is not None
    return {SENDER_CANON: account}


def test_filter_drops_only_nonce_ahead(tmp_path):
    """Unit pin: ``expected < got`` is deferrable; ``got < expected`` and
    every non-nonce reason stay terminal."""
    tx_ahead = SimpleNamespace(tx_hash="0x" + "a" * 64)
    tx_below = SimpleNamespace(tx_hash="0x" + "b" * 64)
    tx_other = SimpleNamespace(tx_hash="0x" + "c" * 64)
    rejected: list[tuple[Any, str]] = [
        (tx_ahead, f"Invalid nonce for {SENDER_CANON}: expected 0, got 1"),
        (tx_below, f"Invalid nonce for {SENDER_CANON}: expected 5, got 3"),
        (tx_other, "insufficient balance (has 0, needs 6)"),
    ]
    _drop_deferrable_nonce_rejections(rejected)
    assert [tx for tx, _ in rejected] == [tx_below, tx_other]
    _drop_deferrable_nonce_rejections(None)  # no-op on empty input
    _drop_deferrable_nonce_rejections([])


def test_stake_then_send_seals_both_across_blocks(tmp_path, monkeypatch, pin_heights_above):
    """The #4810 done_when: an unsigned protocol write followed at once by
    a same-sender signed tx seals BOTH — the signed tx defers one block
    instead of dying ``rejected``."""
    pin_heights_above(7)  # nonce enforcement exists at v7+
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)
    engine = _engine(tmp_path)
    send_tx = _tx("0x" + "5e" * 32, nonce=1, signed=True)
    stake_like_tx = _tx("0x" + "9f" * 32, nonce=0, signed=False)

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=0))
        session.commit()

    proposer = _proposer()
    # Drain order per #2944: the sender's slotted (signed) run first, the
    # unsigned protocol write behind it — exactly the incident ordering.
    pending = [send_tx, stake_like_tx]
    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        processed, _changed, ok = proposer._process_proposal_txs(
            session,
            pending,
            _account_map(session),
            {},
            next_height=1,
            timestamp=T0,
            rejected=rejected,
        )
        assert ok is True
        # The unsigned write takes the live nonce 0 and seals; the signed
        # send's "expected 0, got 1" refusal is withheld — deferred, not
        # terminal.
        assert processed == [stake_like_tx]
        assert rejected == []
        session.commit()

    # Next proposal: the gap filled, the deferred send seals.
    rejected2: list[tuple[Any, str]] = []
    with Session(engine) as session:
        processed2, _changed2, ok2 = proposer._process_proposal_txs(
            session,
            [send_tx],
            _account_map(session),
            {},
            next_height=2,
            timestamp=T0,
            rejected=rejected2,
        )
        assert ok2 is True
        assert processed2 == [send_tx]
        assert rejected2 == []
    engine.dispose()


def test_nonce_below_stays_terminal(tmp_path, monkeypatch, pin_heights_above):
    """Regression: a nonce the account already moved past can never seal —
    it must keep its terminal ``rejected`` outcome."""
    pin_heights_above(7)
    monkeypatch.setattr(settings, "state_transition_v7_height", 1)
    engine = _engine(tmp_path)
    stale_tx = _tx("0x" + "77" * 32, nonce=0, signed=True)

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=SENDER_CANON, balance=1000, nonce=1))
        session.commit()

    proposer = _proposer()
    rejected: list[tuple[Any, str]] = []
    with Session(engine) as session:
        processed, _changed, ok = proposer._process_proposal_txs(
            session,
            [stale_tx],
            _account_map(session),
            {},
            next_height=1,
            timestamp=T0,
            rejected=rejected,
        )
        assert ok is True
        assert processed == []
        assert len(rejected) == 1 and rejected[0][0] is stale_tx
        assert "expected 1, got 0" in rejected[0][1]
    engine.dispose()
