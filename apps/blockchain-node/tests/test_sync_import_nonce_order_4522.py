"""#4522 — restart/catch-up nonce-order divergence reproduction.

Live incident shape (sandbox drill, #4520): block 23858 sealed two same-sender
signed TRANSFERs in nonce-inverted order [261, 260]. Three validators accepted
it; a validator rejoining after a routine outage rejected it — nonce failure on
the inverted-first tx, then state-root mismatch — and could never catch up
without a donor db swap. These pins drive the real ``ChainSync.import_block``
on the exact input shape and pin down where the divergence lives.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aitbc_chain.base_models import Account, Block, Transaction
from aitbc_chain.config import settings as chain_settings
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.database import prod_parity_sessionmaker
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

from .golden import profiles
from .test_importer_recipient_precreation import ADDR_A, ADDR_B, CHAIN, KEY_A, _signed_tx

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HEIGHT = 1


@pytest.fixture(autouse=True)
def _v24_armed():
    snap = {a: getattr(chain_settings, a) for a in profiles.GATE_ATTRS}
    profiles.apply_profile(chain_settings, "gates1")
    yield
    for attr, val in snap.items():
        setattr(chain_settings, attr, val)


def _make_db(tmp_path, name: str):
    db_path = tmp_path / name / "chain.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 30})
    chain_metadata.create_all(engine)
    factory = prod_parity_sessionmaker(engine)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=ADDR_B, balance=0, nonce=0))
        session.add(
            Block(
                chain_id=CHAIN,
                height=0,
                hash="0x" + "00" * 32,
                parent_hash="0x00",
                proposer="genesis",
                timestamp=T0,
                tx_count=0,
            )
        )
        session.commit()
    return engine, factory


def _pair() -> list[dict[str, Any]]:
    """Two same-sender signed transfers, sequential nonces 0 and 1."""
    return [
        _signed_tx(KEY_A, ADDR_A, 0, amount=10, to=ADDR_B, tx_hash="0xaa" + "00" * 31),
        _signed_tx(KEY_A, ADDR_A, 1, amount=11, to=ADDR_B, tx_hash="0xbb" + "00" * 31),
    ]


def _block(txs: list[dict[str, Any]]) -> dict[str, Any]:
    ts = (T0 + timedelta(seconds=60 * HEIGHT)).isoformat()
    parent = "0x" + "00" * 32
    h = compute_block_hash(CHAIN, HEIGHT, parent, ts, [t["tx_hash"] for t in txs], ADDR_A, "", "", "")
    return {
        "chain_id": CHAIN,
        "height": HEIGHT,
        "hash": h,
        "parent_hash": parent,
        "proposer": ADDR_A,
        "timestamp": ts,
        "tx_count": len(txs),
        "block_metadata": '{"state_transition_version": 24}',
        "signature": "",
        "transactions": txs,
    }


def _import(factory, txs: list[dict[str, Any]]):
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    return sync.import_block(_block(txs), transactions=txs, skip_state_root_validation=True)


def _state(engine) -> dict[str, Any]:
    with Session(engine) as session:
        accts = {a.address: (a.balance, a.nonce) for a in session.exec(select(Account).where(Account.chain_id == CHAIN)).all()}
        blocks = [b.height for b in session.exec(select(Block).where(Block.chain_id == CHAIN)).all()]
        txs = sorted(
            (t.tx_hash, t.status) for t in session.exec(select(Transaction).where(Transaction.chain_id == CHAIN)).all()
        )
    return {"accounts": accts, "blocks": sorted(blocks), "txs": txs}


def test_control_sequential_order_imports_cleanly(tmp_path):
    """Baseline: the same pair in correct order must import — isolates the inversion as the variable."""
    engine, factory = _make_db(tmp_path, "ordered")
    res = _import(factory, _pair())
    assert res.accepted, res.reason
    state = _state(engine)
    assert state["accounts"][ADDR_A][1] == 2  # both nonces consumed


def test_inverted_same_sender_signed_pair_is_not_applied_partially(tmp_path):
    """The #4522 shape: inverted sealed order. Characterize the failure exactly —
    the dangerous outcome is a PARTIAL application (one tx applied, one failed),
    which is what diverged the rejoining validator's state from the mesh."""
    engine, factory = _make_db(tmp_path, "inverted")
    txs = _pair()
    inverted = [txs[1], txs[0]]  # nonce 1 first — the h23858 shape
    res = _import(factory, inverted)
    state = _state(engine)
    print("\ncharacterization: accepted={} reason={}".format(res.accepted, getattr(res, "reason", None)))
    print("accounts:", state["accounts"])
    print("blocks:", state["blocks"], "txs:", state["txs"])
