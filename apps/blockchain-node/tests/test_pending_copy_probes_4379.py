"""#4379 AUDIT-VAR-BN-PENDING-PROBES-READ-CHAIN-DB-MEMPOOL-1 — pending-copy
probes must read the *active* mempool, not the chain.db session.

The #2485/#2628/#2629/#2637 double-submit guards
(``protocol_auth_identity_pending``, ``protocol_transfer_pending``,
``_bounty_flow_tx_pending``) used to ``select(MempoolEntry.content)`` on
the caller's chain session. ``MempoolEntry`` is a ``ChainBase`` table, so
chain.db always has an (empty on Postgres-backed hosts) ``mempool`` table
while the live pool is ``get_mempool()`` — Postgres on hub/hub1/node0/
node2, a separate sqlite file on node1. The probes therefore answered
"not pending" on 4 of 5 hosts and every guard was inert.

These pins hold the probes to the active store: rows that exist only in a
chain.db ``mempool`` table are *not* pending copies, rows in the active
store (memory or a separate database engine) *are*, and an unreadable
store fails closed (True) rather than silently answering False.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlmodel import Session, create_engine
from sqlmodel.pool import StaticPool

from aitbc_chain import mempool as mempool_mod
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.mempool_common import MempoolEntry
from aitbc_chain.protocol_escrow import (
    protocol_auth_identity_pending,
    protocol_transfer_pending,
)
from aitbc_chain.rpc import bounty

CHAIN = "test"


@pytest.fixture
def active_mempool():
    """Point ``get_mempool()`` at a fresh in-memory pool for the test."""
    previous = mempool_mod._MEMPOOL
    mempool_mod.init_mempool(backend="memory")
    yield mempool_mod.get_mempool()
    mempool_mod._MEMPOOL = previous


@pytest.fixture
def chain_engine():
    """A chain.db-shaped engine — its ``mempool`` table is NOT the live pool."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


def _chain_mempool_row(engine, tx_hash: str, tx: dict[str, Any]) -> None:
    with Session(engine) as session:
        session.add(
            MempoolEntry(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                content=json.dumps(tx),
                fee=0,
                size_bytes=1,
                received_at=1.0,
            )
        )
        session.commit()


_STAKE_LOCK = {
    "type": "STAKE_LOCK",
    "from": "0xstaker",
    "to": "0xescrow",
    "amount": 1,
    "payload": {"agent_stake_id": "s-1"},
}
_AUTH_TX = {
    "type": "TRANSFER",
    "payload": {"auth": {"signer": "0xOperator", "message": {"auth_nonce": "nonce-1"}}},
}
_BOUNTY_PAYOUT = {
    "type": "BOUNTY_PAYOUT",
    "from": "escrow",
    "to": "winner",
    "payload": {"bounty_id": "bid-1"},
}


def test_chain_db_mempool_rows_are_not_pending(active_mempool, chain_engine):
    """Regression pin for #4379: a MempoolEntry visible only through the
    chain session must NOT satisfy the probes — that table is empty on
    Postgres-backed hosts and stale everywhere else."""
    _chain_mempool_row(chain_engine, "0xchain-only-1", _STAKE_LOCK)
    _chain_mempool_row(chain_engine, "0xchain-only-2", _AUTH_TX)
    _chain_mempool_row(chain_engine, "0xchain-only-3", _BOUNTY_PAYOUT)

    assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}) is False
    assert protocol_auth_identity_pending(CHAIN, "0xoperator:nonce-1") is False
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1") is False


def test_active_mempool_rows_are_pending(active_mempool):
    """The same txs admitted to the active store must be seen."""
    pool = active_mempool
    pool.add(dict(_STAKE_LOCK), chain_id=CHAIN, tx_hash="0xmem-1")
    pool.add(dict(_AUTH_TX), chain_id=CHAIN, tx_hash="0xmem-2")
    pool.add(dict(_BOUNTY_PAYOUT), chain_id=CHAIN, tx_hash="0xmem-3")

    assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}) is True
    assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}, tx_match={"from": "0xstaker"}) is True
    assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}, tx_match={"from": "0xother"}) is False
    assert protocol_auth_identity_pending(CHAIN, "0xoperator:nonce-1") is True
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1") is True
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1", {"to": "other"}) is False


def test_database_backend_probe(tmp_path):
    """The probe must work when the active store is a *separate* database —
    the Postgres/sqlite-file deployment shape, not chain.db."""
    pool = mempool_mod.DatabaseMempool(f"sqlite:///{tmp_path}/mempool.db")
    previous = mempool_mod._MEMPOOL
    mempool_mod._MEMPOOL = pool
    try:
        from sqlmodel import Session as _Session

        with _Session(pool._engine) as session:
            session.add(
                MempoolEntry(
                    chain_id=CHAIN,
                    tx_hash="0xdb-1",
                    content=json.dumps(_STAKE_LOCK),
                    fee=0,
                    size_bytes=1,
                    received_at=1.0,
                )
            )
            session.commit()

        assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}) is True
        # A row on a different chain must not leak across.
        assert protocol_transfer_pending("other-chain", "STAKE_LOCK", {"agent_stake_id": "s-1"}) is False
    finally:
        mempool_mod._MEMPOOL = previous
        pool._engine.dispose()


def test_unreadable_mempool_fails_closed(active_mempool, monkeypatch):
    """A store that cannot be read must answer 'pending' (refuse), never
    silently 'not pending' — the fail-open direction is what made the
    guards inert (#4379)."""

    class _BrokenPool:
        def pending_tx_contents(self, chain_id: str, *, contains: str | None = None):
            raise RuntimeError("mempool store unreachable")

    monkeypatch.setattr(mempool_mod, "_MEMPOOL", _BrokenPool())

    assert protocol_transfer_pending(CHAIN, "STAKE_LOCK", {"agent_stake_id": "s-1"}) is True
    assert protocol_auth_identity_pending(CHAIN, "0xoperator:nonce-1") is True
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1") is True
