"""#3843 MEM-BOUNTY-MEMPOOL-ALL-1 — bounty pending probe must not scan the pool.

``_bounty_flow_tx_pending`` used to ``select(MempoolEntry.content)`` for
every pending tx on the chain and JSON-parse each body in Python — a
transient spike proportional to mempool size on every bounty
lock/payout/refund idempotency check. The fix narrows the store read with a
``"bounty_id"`` key pre-filter (#4379 moved the probe off the chain.db
session onto the active mempool's ``pending_tx_contents(contains=…)``).

The filter is lossless by construction: a row can only match when its
parsed ``payload.bounty_id`` equals the requested id, and any serialized
JSON object carrying that key necessarily contains the literal
``"bounty_id"`` substring regardless of separators/escaping — rows
without the key can never match and are skipped before they reach Python.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import event

from aitbc_chain import mempool as mempool_mod
from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.rpc import bounty

CHAIN = "test"


@pytest.fixture
def active_mempool():
    """Point ``get_mempool()`` at a fresh in-memory pool for the test."""
    previous = mempool_mod._MEMPOOL
    mempool_mod.init_mempool(backend="memory")
    yield mempool_mod.get_mempool()
    mempool_mod._MEMPOOL = previous


def _add(pool, tx_hash: str, tx: dict[str, Any]) -> None:
    pool.add(dict(tx), chain_id=CHAIN, tx_hash=tx_hash)


def test_pending_probe_matches_despite_pool_noise(active_mempool):
    """Matching semantics are unchanged: bounty-keyed and non-bounty rows
    coexist; only the payload.bounty_id + type + envelope match counts."""
    pool = active_mempool
    # Pool noise: no bounty_id key anywhere — must be filtered before the
    # Python matcher ever sees it.
    _add(pool, "0xnoise1", {"type": "TRANSFER", "from": "a", "to": "b", "amount": 1})
    _add(pool, "0xnoise2", {"type": "BOUNTY_PAYOUT", "from": "x", "to": "y", "payload": {"other": "z"}})
    # Right key, wrong type — still a candidate row, Python rejects.
    _add(pool, "0xother-type", {"type": "BOUNTY_LOCK", "payload": {"bounty_id": "bid-1"}})
    # The actual pending payout.
    _add(
        pool,
        "0xpending",
        {
            "type": "BOUNTY_PAYOUT",
            "from": "escrow",
            "to": "winner",
            "payload": {"bounty_id": "bid-1", "submission_id": "sub-1"},
        },
    )

    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1") is True
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-absent") is False
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_REFUND", "bid-1") is False
    # Envelope narrowing still applies on top of the key filter.
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1", {"to": "someone-else"}) is False
    assert bounty._bounty_flow_tx_pending(CHAIN, "BOUNTY_PAYOUT", "bid-1", {"to": "winner"}) is True


def test_pending_probe_store_read_is_narrowed(tmp_path):
    """The mempool store read must carry the ``"bounty_id"`` LIKE pre-filter —
    pin the query shape so a refactor cannot silently restore the
    full-pool scan (#3843, re-pinned on the active store for #4379)."""
    pool = DatabaseMempool(f"sqlite:///{tmp_path}/mempool.db")
    try:
        from sqlmodel import Session

        from aitbc_chain.mempool_common import MempoolEntry

        with Session(pool._engine) as session:
            session.add(
                MempoolEntry(
                    chain_id=CHAIN,
                    tx_hash="0x1",
                    content=json.dumps({"type": "TRANSFER", "payload": {"bounty_id": "bid-9"}}),
                    fee=0,
                    size_bytes=1,
                    received_at=1.0,
                )
            )
            session.commit()

        captured: list[tuple[str, Any]] = []

        def _listener(conn, cursor, statement, parameters, context, executemany):
            if "from mempool" in statement.lower():
                captured.append((statement, parameters))

        event.listen(pool._engine, "before_cursor_execute", _listener)
        try:
            assert pool.pending_tx_contents(CHAIN, contains='"bounty_id"')
        finally:
            event.remove(pool._engine, "before_cursor_execute", _listener)

        assert captured, "expected at least one mempool content SELECT"
        statement, parameters = captured[0]
        assert "like" in statement.lower(), "mempool probe must pre-filter content with a LIKE clause; got: " + statement
        # The bound LIKE pattern must be the bounty_id key literal.
        flat = str(parameters)
        assert '"bounty_id"' in flat, f"LIKE pattern must target the bounty_id key; got params {parameters!r}"
    finally:
        pool._engine.dispose()
