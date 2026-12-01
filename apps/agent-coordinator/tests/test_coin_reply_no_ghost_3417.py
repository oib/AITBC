"""#3417 pins: the WS coin reply never carries a ghost request id or verbatim
internal error text.

Before this fix an unwritable/unreadable ledger made
``_record_pending_coin_request`` return ``req-<sender>-unknown`` and the
reply still said ``pending_approval`` — the operator was told to approve a
request that was never recorded. The handler's catch-all also returned
``str(e)`` verbatim (sqlite paths, RPC internals) to the agent.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from agent_app.websocket import agent_stream
from agent_app.websocket import agent_stream_coins


def _msg(sender: str, amount: int = 5) -> dict:
    return {
        "sender_id": sender,
        "content": json.dumps({"amount": amount, "wallet_address": "0x" + "ab" * 20}),
    }


def _cm():
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    return cm


async def test_pending_response_with_unwritable_ledger_fails_not_ghost(monkeypatch, tmp_path) -> None:
    """Ledger conn returns None → coin_request_failed, never a fake id."""
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "missing-dir" / "coins.db"))
    result = await agent_stream._pending_coin_response("agent-1", 5, "0x" + "ab" * 20, "some reason")
    assert result["action"] == "coin_request_failed"
    assert "unknown" not in str(result.get("request_id", ""))
    assert "pending_approval" not in str(result)


def test_unreadable_ledger_parks_as_failed_not_pending_approval(monkeypatch, tmp_path) -> None:
    """The #1082 unreadable-ledger path wrote its 'parked' row to the same
    broken store and replied pending_approval with a ghost id — now the
    agent gets an honest retryable failure."""
    bad = tmp_path / "broken.db"
    bad.write_bytes(b"\x00" * 64)  # not sqlite
    monkeypatch.setenv("AGENT_DB_PATH", str(bad))
    monkeypatch.setenv("HERMES_DB_PATH", str(bad))

    result = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))

    assert result["action"] == "coin_request_failed"
    assert result.get("status") != "pending_approval"
    assert "unknown" not in str(result)


def test_handler_exception_replies_generic_error(monkeypatch, tmp_path) -> None:
    """str(e) — sqlite paths, internal detail — must not reach the agent."""
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coins.db"))

    def boom(_content, _sender):
        raise RuntimeError("secret internal path /var/lib/aitbc/data/agent_coin_requests.db locked")

    monkeypatch.setattr(agent_stream_coins, "_parse_coin_request", boom)
    result = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))

    assert result["action"] == "coin_request_failed"
    assert result["error"] == "internal error processing coin request"
    assert "secret internal path" not in str(result)


def test_rejected_submit_does_not_leak_detail(monkeypatch, tmp_path) -> None:
    """A node rejection used to pass the whole result dict — including
    str(e) RPC error text — back to the agent as 'detail'."""
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coins.db"))

    fake_tx = MagicMock()
    fake_tx.generate_signed_transaction = MagicMock(return_value={"nonce": 7, "raw": "0xsig"})
    monkeypatch.setattr(agent_stream, "TransactionService", lambda: fake_tx)
    monkeypatch.setattr(
        agent_stream,
        "_submit_transaction",
        lambda _tx: {"success": False, "_outcome": "rejected", "error": "http://10.0.0.5:8545 refused"},
    )

    tx_hash, err = agent_stream._sign_submit_claim("0x" + "ab" * 20, 5, "claim-test-1")

    assert tx_hash == ""
    assert err is not None
    assert err["action"] == "coin_request_failed"
    assert "detail" not in err
    assert "10.0.0.5" not in str(err)
