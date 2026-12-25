"""#3409: the first-grant path must gate the amount actually PAID on the
automatic ceiling, not just the requested amount.

Pre-fix, `request_coins_handler` checked `amount > auto_approve_ceiling()`
against the caller-supplied request, but `_first_coin_request` then paid the
fixed INITIAL_COIN_AMOUNT (3 AIT) regardless — a ceiling below 3 AIT was
silently overspent on every first grant. Now the grant is
`min(INITIAL_COIN_AMOUNT, ceiling)` and a zero ceiling refuses outright.
"""

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from aitbc.utils.units import ait_to_units
# (import order like test_ws_coin_grant_budget)

from agent_app import config as _config_mod  # noqa: F401
from agent_app.config import settings
from agent_app.websocket import agent_stream
from agent_app.services import coin_request_policy


@pytest.fixture(autouse=True)
def _disabled(monkeypatch):
    """Wallet binding off: these tests exercise the ceiling path, not the gate."""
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
    cm.wallet_for = MagicMock(return_value="0xw")  # #5253: the stream proof shape
    return cm


def _msg(sender: str, content) -> dict:
    return {"sender_id": sender, "content": content}


def _signable(monkeypatch):
    fake_tx = MagicMock()
    fake_tx.generate_signed_transaction = MagicMock(return_value={"signed": True})
    monkeypatch.setattr(agent_stream, "TransactionService", lambda: fake_tx)
    monkeypatch.setattr(
        agent_stream, "_submit_transaction", lambda tx: {"success": True, "transaction_hash": "0x" + "ff" * 32}
    )
    return fake_tx


def _first_grant_env(monkeypatch, tmp_path):
    db = _db(tmp_path)
    monkeypatch.setenv("AGENT_DB_PATH", str(db))
    monkeypatch.setenv("HERMES_DB_PATH", str(db))
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: False)


def test_first_grant_shrinks_to_ceiling(monkeypatch, tmp_path):
    """Ceiling 0.5 AIT + requested 0.1 AIT -> pays 0.5, not the 3 AIT initial."""
    _first_grant_env(monkeypatch, tmp_path)
    monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "0.5")
    fake_tx = _signable(monkeypatch)
    ceiling = coin_request_policy.auto_approve_ceiling()
    assert ceiling < ait_to_units(3)

    result = asyncio.run(
        agent_stream.request_coins_handler(
            _msg("agent-1", json.dumps({"amount": ait_to_units("0.1"), "wallet_address": "0xw"})),
            _cm(),
            MagicMock(),
        )
    )
    assert result["action"] == "coins_transferred"
    assert result["amount"] == ceiling
    fake_tx.generate_signed_transaction.assert_called_once()
    assert fake_tx.generate_signed_transaction.call_args[0][1] == ceiling


def test_first_grant_unchanged_when_ceiling_above_initial(monkeypatch, tmp_path):
    """Ceiling 10 AIT -> the fixed 3 AIT initial grant still pays in full."""
    _first_grant_env(monkeypatch, tmp_path)
    monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "10")
    fake_tx = _signable(monkeypatch)
    initial = ait_to_units(3)

    result = asyncio.run(
        agent_stream.request_coins_handler(
            _msg("agent-1", json.dumps({"amount": ait_to_units("1"), "wallet_address": "0xw"})),
            _cm(),
            MagicMock(),
        )
    )
    assert result["action"] == "coins_transferred"
    assert result["amount"] == initial
    assert fake_tx.generate_signed_transaction.call_args[0][1] == initial


def test_first_grant_refused_when_ceiling_is_zero(monkeypatch):
    """A zero ceiling pays nothing — fail closed, never sign a zero grant."""
    monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "0")
    fake_tx = _signable(monkeypatch)

    result = asyncio.run(agent_stream._first_coin_request("agent-1", "0xw", _cm()))
    assert result["action"] == "coin_request_failed"
    assert "ceiling" in result["error"]
    fake_tx.generate_signed_transaction.assert_not_called()
