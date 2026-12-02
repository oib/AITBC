"""#3843 MEM-BOUNTY-MEMPOOL-ALL-1 — bounty pending probe must not scan the pool.

``_bounty_flow_tx_pending`` used to ``select(MempoolEntry.content)`` for
every pending tx on the chain and JSON-parse each body in Python — a
transient spike proportional to mempool size on every bounty
lock/payout/refund idempotency check. The fix narrows the SELECT with a
SQL-side ``content LIKE '%"bounty_id"%'`` pre-filter.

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
from sqlmodel import Session, create_engine
from sqlmodel.pool import StaticPool

from aitbc_chain.metadata import chain_metadata
from aitbc_chain.mempool_common import MempoolEntry
from aitbc_chain.rpc import bounty

CHAIN = "test"


def _entry(tx_hash: str, tx: dict[str, Any]) -> MempoolEntry:
    return MempoolEntry(
        chain_id=CHAIN,
        tx_hash=tx_hash,
        content=json.dumps(tx),
        fee=0,
        size_bytes=1,
        received_at=1.0,
    )


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_pending_probe_matches_despite_pool_noise(engine):
    """Matching semantics are unchanged: bounty-keyed and non-bounty rows
    coexist; only the payload.bounty_id + type + envelope match counts."""
    with Session(engine) as session:
        session.add_all(
            [
                # Pool noise: no bounty_id key anywhere — must be filtered
                # by the SQL pre-filter, never reach the Python matcher.
                _entry("0xnoise1", {"type": "TRANSFER", "from": "a", "to": "b", "amount": 1}),
                _entry("0xnoise2", {"type": "BOUNTY_PAYOUT", "from": "x", "to": "y", "payload": {"other": "z"}}),
                # Right key, wrong type — still a candidate row, Python rejects.
                _entry("0xother-type", {"type": "BOUNTY_LOCK", "payload": {"bounty_id": "bid-1"}}),
                # The actual pending payout (default json.dumps separators).
                _entry(
                    "0xpending",
                    {
                        "type": "BOUNTY_PAYOUT",
                        "from": "escrow",
                        "to": "winner",
                        "payload": {"bounty_id": "bid-1", "submission_id": "sub-1"},
                    },
                ),
            ]
        )
        session.commit()

        assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_PAYOUT", "bid-1") is True
        assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_PAYOUT", "bid-absent") is False
        assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_REFUND", "bid-1") is False
        # Envelope narrowing still applies on top of the key filter.
        assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_PAYOUT", "bid-1", {"to": "someone-else"}) is False
        assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_PAYOUT", "bid-1", {"to": "winner"}) is True


def test_pending_probe_sql_is_narrowed(engine):
    """The mempool SELECT must carry the ``"bounty_id"`` LIKE pre-filter —
    pin the query shape so a refactor cannot silently restore the
    full-pool scan (#3843)."""
    captured: list[tuple[str, Any]] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        if "from mempool" in statement.lower():
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        with Session(engine) as session:
            session.add(_entry("0x1", {"type": "TRANSFER", "payload": {"bounty_id": "bid-9"}}))
            session.commit()
            captured.clear()
            assert bounty._bounty_flow_tx_pending(session, CHAIN, "BOUNTY_LOCK", "bid-9") is False
    finally:
        event.remove(engine, "before_cursor_execute", _listener)

    assert captured, "expected at least one mempool content SELECT"
    statement, parameters = captured[0]
    assert "like" in statement.lower(), "mempool probe must pre-filter content with a LIKE clause; got: " + statement
    # The bound LIKE pattern must be the bounty_id key literal.
    flat = str(parameters)
    assert '"bounty_id"' in flat, f"LIKE pattern must target the bounty_id key; got params {parameters!r}"
