"""#3402 pins: an ambiguous transaction submit must NOT mark the coin claim
FAILED.

Pre-fix, `_submit_transaction` returned None on any transport error and
`_sign_submit_claim` marked the claim FAILED — but a read timeout or 5xx can
arrive AFTER the node admitted the tx to its mempool. The FAILED row then
dropped out of the prior-grant probe and the rolling budget sums, so the
agent's next REQUEST_COINS was paid again. Now only a definite rejection
(HTTP 4xx / explicit success:false) marks FAILED; an ambiguous outcome keeps
the APPROVED claim with its nonce marker for reconciliation.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import httpx

from agent_app.config import settings
from agent_app.websocket import agent_stream

WALLET = "0x" + "aa" * 20


def _env(monkeypatch, tmp_path) -> str:
    db = str(tmp_path / "coins.db")
    monkeypatch.setenv("AGENT_DB_PATH", db)
    monkeypatch.setenv("HERMES_DB_PATH", db)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: False)
    return db


def _cm():
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    cm.wallet_for = MagicMock(return_value=WALLET)  # #5253: authenticate as the payout wallet
    return cm


def _msg(sender: str) -> dict:
    return {"sender_id": sender, "content": json.dumps({"amount": 1, "wallet_address": WALLET})}


def _rows(db: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM coin_requests").fetchall()
    conn.close()
    return rows


def _signer(monkeypatch, nonce=7):
    fake_tx = MagicMock()
    fake_tx.generate_signed_transaction = MagicMock(return_value={"nonce": nonce, "signed": True})
    monkeypatch.setattr(agent_stream, "TransactionService", lambda: fake_tx)
    return fake_tx


def test_read_timeout_keeps_claim_and_blocks_regrant(monkeypatch, tmp_path):
    """The audit repro: ReadTimeout on submit, then a second REQUEST_COINS —
    pre-fix this signed twice; now the kept claim blocks the re-grant."""
    db = _env(monkeypatch, tmp_path)
    fake_tx = _signer(monkeypatch)

    def boom(*_a, **_k):
        raise httpx.ReadTimeout("node slow")

    monkeypatch.setattr(httpx, "post", boom)

    r1 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r1["status"] == "pending_approval"
    assert "unknown" in r1["reason"]

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "APPROVED"  # NOT FAILED — the payout may have landed
    assert rows[0]["transaction_hash"].startswith("claiming:")
    assert ":nonce=7" in rows[0]["transaction_hash"]

    r2 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r2["status"] == "pending_approval"
    assert fake_tx.generate_signed_transaction.call_count == 1  # no second payout


def test_definite_rejection_still_marks_failed(monkeypatch, tmp_path):
    """HTTP 403 (bad signature) is a definite refusal — FAILED is correct."""
    db = _env(monkeypatch, tmp_path)
    _signer(monkeypatch)
    resp = httpx.Response(403, request=httpx.Request("POST", "http://rpc/rpc/transaction"))
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: resp)

    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r["action"] == "coin_request_failed"
    rows = _rows(db)
    assert rows[0]["status"] == "FAILED"


def test_explicit_success_false_marks_failed(monkeypatch, tmp_path):
    db = _env(monkeypatch, tmp_path)
    _signer(monkeypatch)

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"success": False, "error": "bad nonce"}

    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Resp())
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r["action"] == "coin_request_failed"
    assert _rows(db)[0]["status"] == "FAILED"


def test_5xx_is_ambiguous_not_failed(monkeypatch, tmp_path):
    """A 500 can be raised AFTER mempool.add — same ambiguity as a timeout."""
    db = _env(monkeypatch, tmp_path)
    _signer(monkeypatch)
    resp = httpx.Response(500, request=httpx.Request("POST", "http://rpc/rpc/transaction"))
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: resp)

    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r["status"] == "pending_approval"
    assert _rows(db)[0]["status"] == "APPROVED"


def test_submit_outcome_classes(monkeypatch):
    """Direct outcome mapping on _submit_transaction."""
    import agent_app.websocket.agent_stream_coins as coins

    class _Resp:
        def __init__(self, code, payload):
            self.status_code = code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=httpx.Request("POST", "http://x"), response=None)

        def json(self):
            return self._payload

    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Resp(200, {"success": True, "transaction_hash": "0x1"}))
    assert coins._submit_transaction({})["_outcome"] == "ok"

    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Resp(200, {"success": False}))
    assert coins._submit_transaction({})["_outcome"] == "rejected"

    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Resp(503, {}))
    assert coins._submit_transaction({})["_outcome"] == "ambiguous"

    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Resp(400, {"detail": "bad"}))
    assert coins._submit_transaction({})["_outcome"] == "rejected"

    def boom(*_a, **_k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", boom)
    assert coins._submit_transaction({})["_outcome"] == "ambiguous"
