"""#3410 pins: a WS coin claim that fails after the claim marker lands is
marked status 'FAILED' by raw SQL — that row must still load through the
SQLAlchemy ORM instead of raising LookupError on every reader (/execute,
/register, AI-mode history, CLI coin-requests list).
"""

from __future__ import annotations

from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus

from agent_app.websocket import agent_stream

from .conftest import record_claiming_coin_request


def test_failed_claim_row_loads_via_orm(coin_request_env):
    rid, _dup = record_claiming_coin_request("agent-1", 5, "0x" + "aa" * 20)
    assert rid
    agent_stream._finish_claimed_coin_request(rid, "", failed=True)

    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == rid).one()
        assert row.status == CoinRequestStatus.FAILED
        assert row.status.value == "failed"


def test_failed_status_survives_execute_gate_lookup(coin_request_env):
    """The /execute path loads the row before gating — FAILED must reach the
    'not approved' 409, not an unhandled LookupError."""
    rid, _dup = record_claiming_coin_request("agent-1", 5, "0x" + "aa" * 20)
    agent_stream._finish_claimed_coin_request(rid, "", failed=True)

    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == rid).one()
        # Same comparison _gate_request_status performs.
        assert row.status is not CoinRequestStatus.APPROVED
        assert row.status.value == "failed"
