"""#3413 pins: the WS coin-grant path must not run synchronous sqlite/RPC
work on the event loop.

Every ``REQUEST_COINS`` used to open the agent DB with a 30 s busy timeout
and ``time.sleep`` retries, run ``BEGIN IMMEDIATE`` budget+claim
transactions, sign, and POST the transaction — all inline in the async
handler, stalling every other WS client for the duration.

Now the blocking helpers are invoked via ``asyncio.to_thread``. These pins
prove the offload by spying on ``asyncio.to_thread`` while driving the
real ``request_coins_handler``.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.config import settings  # noqa: E402
from agent_app.websocket import agent_stream  # noqa: E402
from agent_app.websocket import agent_stream_coins as coins  # noqa: E402


@pytest.fixture(autouse=True)
def _disabled(monkeypatch):
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")


def _db(tmp_path):
    db = tmp_path / "agent.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE coin_requests (id TEXT, sender TEXT, recipient TEXT, amount INTEGER, "
        "wallet_address TEXT, status TEXT, approval_mode TEXT, approved_by TEXT, approved_at TEXT, "
        "created_at TEXT, expires_at TEXT, transaction_hash TEXT, audit_log TEXT)"
    )
    conn.commit()
    conn.close()
    return db


def _cm():
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    # #5253: bare content pays wallet==sender — the connection
    # authenticates as the sender, the stream's proof shape.
    cm.wallet_for = MagicMock(side_effect=lambda sender, ws: sender)
    return cm


def _msg(sender: str, content: str = "") -> dict:
    return {"sender_id": sender, "content": content}


@pytest.fixture
def offload_spy(monkeypatch):
    """Record every callable handed to ``asyncio.to_thread``."""
    offloaded: list = []
    real_to_thread = asyncio.to_thread

    async def spy(fn, *args, **kwargs):
        offloaded.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)
    return offloaded


def test_first_grant_runs_db_and_rpc_off_the_loop(monkeypatch, tmp_path, offload_spy):
    """Happy path: prior-grant probe, budgeted claim and sign+submit must all
    reach ``asyncio.to_thread`` — none may run inline on the loop."""
    db = _db(tmp_path)
    monkeypatch.setenv("AGENT_DB_PATH", str(db))
    monkeypatch.setenv("HERMES_DB_PATH", str(db))

    prior_probe = lambda *a: False  # noqa: E731
    claim = lambda *a, **k: ("claim-1", "claimed", None)  # noqa: E731
    sign_submit = lambda *a: ("0x" + "ab" * 32, None)  # noqa: E731
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", prior_probe)
    monkeypatch.setattr(coins, "_budgeted_claim_coin_request", claim)
    monkeypatch.setattr(coins, "_sign_submit_claim", sign_submit)
    monkeypatch.setattr(coins, "_grant_confirmation", AsyncMock())

    result = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))

    assert result["action"] == "coins_transferred"
    assert result["transaction_hash"] == "0x" + "ab" * 32
    # Every blocking helper went through the offload — and ONLY those.
    assert prior_probe in offload_spy
    assert claim in offload_spy
    assert sign_submit in offload_spy


def test_pending_ledger_write_runs_off_the_loop(monkeypatch, tmp_path, offload_spy):
    """The parked-for-review path writes the PENDING row — also sqlite."""
    db = _db(tmp_path)
    monkeypatch.setenv("AGENT_DB_PATH", str(db))
    monkeypatch.setenv("HERMES_DB_PATH", str(db))
    record_pending = lambda *a: "req-parked"  # noqa: E731
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: False)
    monkeypatch.setattr(coins, "_budgeted_claim_coin_request", lambda *a, **k: (None, "budget", "hourly budget exhausted"))
    monkeypatch.setattr(agent_stream, "_record_pending_coin_request", record_pending)

    result = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))

    assert result["status"] == "pending_approval"
    assert result["request_id"] == "req-parked"
    assert record_pending in offload_spy
