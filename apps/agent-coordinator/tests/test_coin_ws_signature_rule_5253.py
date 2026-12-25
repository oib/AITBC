"""#5253 Part B pins, WebSocket half: no wallet proof, no automatic payment.

The auditor's table rows for the stream:
- WebSocket without a login, mode enforce → refused (unchanged)
- WebSocket without a login, mode advisory or disabled → waits (was PAID)
- a connection whose authenticated wallet matches the payout → paid (control)

The gate is coin policy and must not depend on AGENT_MSG_SIGNATURE_MODE.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

from agent_app.config import settings
from agent_app.websocket import agent_stream
from agent_app.websocket import agent_stream_coins

WALLET = "0x" + "aa" * 20


def _env(monkeypatch, tmp_path, mode: str) -> str:
    db = str(tmp_path / "coins.db")
    monkeypatch.setenv("AGENT_DB_PATH", db)
    monkeypatch.setenv("HERMES_DB_PATH", db)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", mode)
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: False)
    return db


def _cm(monkeypatch, auth_wallet=None):
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    cm.wallet_for = MagicMock(return_value=auth_wallet)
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
    monkeypatch.setattr(agent_stream_coins._agent_stream, "TransactionService", lambda: fake_tx)
    monkeypatch.setattr(agent_stream, "TransactionService", lambda: fake_tx)
    return fake_tx


def _submit_spy(monkeypatch):
    calls: list[dict] = []

    def spy(tx):
        calls.append(tx)
        return {"success": True, "transaction_hash": "0xabc", "_outcome": "ok"}

    monkeypatch.setattr(agent_stream_coins._agent_stream, "_submit_transaction", spy)
    return calls


def test_w1_enforce_mode_unauthenticated_refused_control(monkeypatch, tmp_path):
    """Unchanged: enforce mode already refuses the proofless connection."""
    _env(monkeypatch, tmp_path, "enforce")
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(monkeypatch, auth_wallet=None), MagicMock()))
    assert r.get("error") == "wallet_mismatch" or r.get("status") == "pending_approval", r
    assert calls == [], "nothing may be paid to a proofless connection"


def test_w2_advisory_mode_unauthenticated_waits_not_paid(monkeypatch, tmp_path):
    """The auditor's row: advisory mode, no login — PAID today, waits with the rule."""
    db = _env(monkeypatch, tmp_path, "advisory")
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(monkeypatch, auth_wallet=None), MagicMock()))
    assert r.get("status") == "pending_approval", f"proofless must wait, got {r}"
    assert calls == [], "a proofless connection must never be auto-paid"
    rows = _rows(db)
    assert len(rows) == 1, "the request is recorded for manual review"
    assert rows[0]["status"] == "PENDING"


def test_w3_disabled_mode_unauthenticated_waits_not_paid(monkeypatch, tmp_path):
    """The rule does not depend on the signature mode: disabled waits too."""
    _env(monkeypatch, tmp_path, "disabled")
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(monkeypatch, auth_wallet=None), MagicMock()))
    assert r.get("status") == "pending_approval", f"mode-independent: proofless waits — got {r}"
    assert calls == []


def test_w4_authenticated_matching_wallet_pays_control(monkeypatch, tmp_path):
    """Control: a connection that proved the payout wallet is paid as before."""
    _env(monkeypatch, tmp_path, "advisory")
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(monkeypatch, auth_wallet=WALLET), MagicMock()))
    assert r.get("action") == "coins_transferred", f"proven connections keep the automatic grant: {r}"
    assert len(calls) == 1


def test_w5_authenticated_wrong_wallet_waits(monkeypatch, tmp_path):
    """Authenticated as another wallet: the proof covers the RECEIVING wallet,
    not just any wallet — naming someone else's address waits (advisory)."""
    db = _env(monkeypatch, tmp_path, "advisory")
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    other = "0x" + "bb" * 20
    r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(monkeypatch, auth_wallet=other), MagicMock()))
    assert r.get("status") == "pending_approval", f"proof must cover the receiving wallet: {r}"
    assert calls == []
    rows = _rows(db)
    assert rows[0]["sender_proven"] in (0, None), f"the row must not stamp proven: {rows[0]['sender_proven']}"


def test_w6_proven_parked_rows_stamp_proven(monkeypatch, tmp_path):
    """Attribution honesty: a proven connection whose request parks (budget or
    repeat) still stamps proven — the prior-grant probe's strong clause then
    protects exactly the right party."""
    db = _env(monkeypatch, tmp_path, "advisory")
    _signer(monkeypatch)
    _submit_spy(monkeypatch)
    cm = _cm(monkeypatch, auth_wallet=WALLET)
    # first: paid
    r1 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), cm, MagicMock()))
    assert r1.get("action") == "coins_transferred", r1
    # repeat: the approval strategy parks it — the row must stamp proven
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: True)
    asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), cm, MagicMock()))
    rows = _rows(db)
    pending = [row for row in rows if row["status"] == "PENDING"]
    if pending:  # strategy-dependent — when it parks, the stamp is the pin
        assert all(row["sender_proven"] == 1 for row in pending), (
            f"proven connections must stamp proven even when parked: {[dict(p) for p in pending]}"
        )
