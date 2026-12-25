"""#5290 — a rejected row's stored type must not win over the signed transaction.

The audit: `_tx_type` prefers the stored row's type whenever a row exists,
regardless of the row's status. Rejected rows are node-local artifacts —
`_persist_rejections_after_abort` writes them on the aborting author only,
and the import path types them from the block's unsigned `rejected_txs`
list. The row's type is the OUTER type (TRANSFER), not the payload-resolved
one. Since #2745 a refused transaction may be resent; when it seals, nodes
carrying the stale row resolve a different type than nodes without it and
apply a different state transition — the state-root mismatch halts them
for good (cases 1/2 need no attacker at all).

The fix: resolution ignores rejected rows — validation already treats them
as non-consensus for dedup (#2745's resend depends on exactly that), so
resolution now matches. Non-rejected rows keep the record preference that
pre-registered credit transactions (faucet/bridge legacy) rely on.

Empirical replay gate (read-only scan, node2 bc-2 chain.db, 1292 rows):
zero rows exist whose stored type disagrees with pure payload resolution —
no sealed block's application ever depended on the row preference, so the
fix replays history identically. 36 rejected rows sit in the live hazard
population right now.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Transaction
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_txmeta import _tx_type
from sqlmodel import Session, create_engine

CHAIN = "rrt-5290"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)
VERSION = 46


@pytest.fixture()
def fixture_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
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


def _signed_tx(tx_hash: str, payload: dict[str, Any] | None = None, nonce: int = 0) -> dict[str, Any]:
    """Outer type TRANSFER; the real type lives only in the payload — the
    audit's exact shape."""
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": ADDR_B,
        "amount": 0,
        "value": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": payload or {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _seed_row(engine, tx_hash: str, *, status: str, typ: str = "TRANSFER") -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                sender=ADDR_A,
                recipient=ADDR_B,
                value=0,
                fee=DEFAULT_TX_FEE_UNITS,
                nonce=0,
                type=typ,
                status=status,
                payload="{}",
                timestamp=T0,
            )
        )
        session.commit()


def _gpu_payload_missing_fields() -> dict[str, Any]:
    # names GPU_REGISTER but carries none of the mandatory fields — resolution
    # decides whether validation even looks at them.
    return {"type": "GPU_REGISTER"}


def test_p1_rejected_row_must_not_shield_typed_validation(fixture_db):
    """Behavioral: a payload-typed GPU_REGISTER missing its mandatory fields
    must be refused for the missing gpu_id even when a rejected row with the
    outer type exists. Pre-fix the row's TRANSFER wins, the GPU checks never
    run, and the malformed transaction validates."""
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "aa" * 32, _gpu_payload_missing_fields())
    _seed_row(engine, tx["tx_hash"], status="rejected", typ="TRANSFER")
    st = StateTransition()
    with factory() as session:
        ok, msg = st.validate_transaction(session, CHAIN, tx, tx["tx_hash"], block_version=VERSION, block_height=1)
    assert ok is False, f"malformed GPU_REGISTER must not validate behind a rejected TRANSFER row: {msg}"
    assert "gpu_id" in msg, f"refusal must come from the typed GPU checks, got: {msg}"


def test_p2_resolution_ignores_rejected_rows(fixture_db):
    """Mechanism pin on the exact consensus surface: `_tx_type` with a
    rejected row present resolves the signed content, not the row."""
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "bb" * 32, {"type": "GPU_REGISTER"})
    _seed_row(engine, tx["tx_hash"], status="rejected", typ="TRANSFER")
    with factory() as session:
        from sqlmodel import select as _select

        row = session.exec(
            _select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
        ).one()
        resolved = _tx_type(tx, row)
    assert resolved == "GPU_REGISTER", f"rejected row type must not win, resolved {resolved}"


def test_p3_confirmed_row_keeps_record_preference(fixture_db):
    """Control, green both ways: non-rejected rows keep the record preference
    the pre-registered credit legacy (faucet/bridge anchoring) relies on.
    This pin deliberately locks the boundary of the fix."""
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "cc" * 32, {"type": "GPU_REGISTER"})
    _seed_row(engine, tx["tx_hash"], status="confirmed", typ="TRANSFER")
    with factory() as session:
        from sqlmodel import select as _select

        row = session.exec(
            _select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
        ).one()
        resolved = _tx_type(tx, row)
    assert resolved == "TRANSFER", f"non-rejected record preference must survive, resolved {resolved}"


def test_p4_rowless_resolution_is_pure(fixture_db):
    """Control, green both ways: without any row the payload resolves —
    the path every node without the artifact always took."""
    tx = _signed_tx("0x" + "dd" * 32, {"type": "GPU_REGISTER"})
    assert _tx_type(tx, None) == "GPU_REGISTER"


def test_p5_nodes_with_and_without_the_row_agree(fixture_db):
    """The consensus pin: the same signed transaction validates identically
    on a node carrying the rejected artifact and on a node without it.
    Pre-fix the two diverge (TRANSFER acceptance vs typed refusal) — the
    exact seed of the audit's chain halt."""
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "ee" * 32, _gpu_payload_missing_fields())
    st = StateTransition()

    # node WITHOUT the artifact
    with factory() as session:
        ok_without, msg_without = st.validate_transaction(
            session, CHAIN, tx, tx["tx_hash"], block_version=VERSION, block_height=1
        )
        session.rollback()

    # node WITH the artifact — fresh chain copy, same tx, row seeded
    _seed_row(engine, tx["tx_hash"], status="rejected", typ="TRANSFER")
    with factory() as session:
        ok_with, msg_with = st.validate_transaction(session, CHAIN, tx, tx["tx_hash"], block_version=VERSION, block_height=1)

    assert (ok_without, msg_without) == (ok_with, msg_with), (
        f"validation must not depend on a node-local rejected row: "
        f"without=({ok_without}, {msg_without}) with=({ok_with}, {msg_with})"
    )
