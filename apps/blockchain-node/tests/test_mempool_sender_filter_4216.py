"""#4216 — ``/mempool?sender=`` scopes the listing before the limit slice.

The mempool lists fee-descending and caps at ``limit``; a low-fee pending
entry ranked past the window read as absent to the CLI dedup guards
(``mint-ait``, ``offer``), which then signed a second payment / published
a duplicate. The ``sender`` param filters to one sender's entries *before*
the slice so the dedup read sees that sender's whole pending set (bounded
by the same limit — truncation is now carried explicitly in the response's
pre-eviction completeness metadata, since sealed rows are evicted after the
slice).
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

import aitbc_chain.mempool as mempool_mod
import aitbc_chain.rpc.transactions as rpc_tx
from aitbc_chain.config import settings as aitbc_settings
from aitbc_chain.mempool import InMemoryMempool
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import Transaction
from aitbc_chain.rpc.routers.core import router as core_router

CHAIN = "ait-test.example"
TARGET = "0xTargetSender0000000000000000000000000001"
OTHER = "0xOtherSender000000000000000000000000000002"


def _tx(sender: str, fee: int, marker: str = "") -> dict:
    return {"from": sender, "to": "0xdef", "amount": 1, "fee": fee, "nonce": 0, "payload": {"marker": marker}}


@pytest.fixture
def client(monkeypatch):
    metrics_registry.reset()
    monkeypatch.setattr(aitbc_settings, "chain_id", CHAIN)

    pool = InMemoryMempool()
    # Three high-fee entries from OTHER fill the global top-3; TARGET's
    # low-fee entry ranks last — exactly the audited blind spot.
    for i in range(3):
        pool.add(_tx(OTHER, fee=100 - i), chain_id=CHAIN)
    pool.add(_tx(TARGET, fee=1, marker="mine"), chain_id=CHAIN)
    monkeypatch.setattr(mempool_mod, "_MEMPOOL", pool)

    app = FastAPI()
    app.include_router(core_router)
    yield TestClient(app)
    metrics_registry.reset()


def test_unscoped_listing_hides_the_low_fee_entry(client):
    """The bug shape: global top-3 is all OTHER — TARGET's entry is past
    the window and reads as absent."""
    body = client.get("/mempool?limit=3").json()
    assert body["count"] == 3
    assert all(tx["from"] == OTHER for tx in body["transactions"])


def test_sender_scope_surfaces_the_entry_past_the_window(client):
    body = client.get(f"/mempool?limit=3&sender={TARGET}").json()
    assert body["count"] == 1
    tx = body["transactions"][0]
    assert tx["from"] == TARGET
    assert tx["payload"]["marker"] == "mine"


def test_sender_scope_is_case_insensitive(client):
    body = client.get(f"/mempool?limit=3&sender={TARGET.lower()}").json()
    assert body["count"] == 1


def test_sender_scope_still_limits_per_sender(client, monkeypatch):
    """A sender with more pending entries than the limit gets its own
    fee-desc top-N and an explicit truncated marker."""
    metrics_registry.reset()
    pool = InMemoryMempool()
    for i in range(5):
        pool.add(_tx(TARGET, fee=50 - i), chain_id=CHAIN)
    monkeypatch.setattr(mempool_mod, "_MEMPOOL", pool)
    body = client.get(f"/mempool?limit=3&sender={TARGET}").json()
    assert body["count"] == 3
    assert body["raw_window_size"] == 3
    assert body["raw_window_truncated"] is True
    fees = [tx["fee"] for tx in body["transactions"]]
    assert fees == sorted(fees, reverse=True)


def test_sender_scope_ignores_other_senders(client):
    body = client.get(f"/mempool?limit=10&sender={OTHER}").json()
    assert body["count"] == 3
    assert all(tx["from"] == OTHER for tx in body["transactions"])


def _chain_scope(engine):
    @contextmanager
    def scope(_chain_id: str = ""):
        with Session(engine) as session:
            yield session

    return scope


def _seal_tx(engine, tx_hash: str) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                type="TRANSFER",
                status="confirmed",
                sender=TARGET,
                recipient="0xdef",
                value=1,
                fee=0,
                nonce=0,
                payload={},
                envelope={},
                block_height=7,
            )
        )
        session.commit()


def _fresh_chain_engine(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    monkeypatch.setattr(rpc_tx, "session_scope", _chain_scope(engine))
    return engine


def test_evicted_full_raw_window_is_explicitly_truncated(client, monkeypatch):
    """#4553 Validator reproduction: sealed eviction must not shrink a full
    raw window into a short response that money probes mistake for complete."""
    pool = InMemoryMempool()
    sealed_hash = pool.add(_tx(TARGET, fee=100, marker="sealed"), chain_id=CHAIN)
    pool.add({**_tx(TARGET, fee=1, marker="live-lock"), "nonce": 1}, chain_id=CHAIN)
    monkeypatch.setattr(mempool_mod, "_MEMPOOL", pool)
    engine = _fresh_chain_engine(monkeypatch)
    _seal_tx(engine, sealed_hash)

    body = client.get(f"/mempool?limit=1&sender={TARGET}").json()

    # The one-row raw slice held only the sealed entry; eviction hid it, so
    # the post-eviction response is empty even though the live lock was the
    # lookahead row beyond the slice. That window is truncated, never proof
    # of absence.
    assert body["transactions"] == []
    assert body["count"] == 0
    assert body["raw_window_size"] == 1
    assert body["raw_window_truncated"] is True


def test_complete_full_raw_window_may_shrink_after_eviction(client, monkeypatch):
    """A raw page exactly at the limit is complete when lookahead proves no
    additional row; eviction of its only sealed row may legitimately empty it."""
    pool = InMemoryMempool()
    sealed_hash = pool.add(_tx(TARGET, fee=100, marker="sealed"), chain_id=CHAIN)
    monkeypatch.setattr(mempool_mod, "_MEMPOOL", pool)
    engine = _fresh_chain_engine(monkeypatch)
    _seal_tx(engine, sealed_hash)

    body = client.get(f"/mempool?limit=1&sender={TARGET}").json()

    assert body["transactions"] == []
    assert body["count"] == 0
    assert body["raw_window_size"] == 1
    assert body["raw_window_truncated"] is False
