"""#5261 pins: after a failed nonce note the promised retry must be PAID —
not parked at manual approval — and the first request must not stay
marked as being paid.

The audit's repro: the nonce-note write fails (database locked at note
time), the answer says "nothing was sent, retry shortly". Pre-fix the
retry is a lie twice over: the stuck APPROVED row carrying its bare
``claiming:`` marker counts as a prior grant forever, so the retry
routes to the repeat-approval strategy and parks at manual approval —
and nothing anywhere ever clears the marker.

The invariant that makes the repair safe: post-#5174, a payment is
submitted ONLY after its nonce note lands on the claim. A bare
``claiming:`` marker — no ``:nonce=`` — is therefore proof-positive that
nothing was ever signed-and-sent for that row, so re-driving it to
payment cannot double-pay: it completes an approved commitment that
provably never executed. The annotate CAS inside the signer lock
serialises a re-drive against any concurrent flight exactly as it does
for first flights.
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


def _env(monkeypatch, tmp_path) -> str:
    """Unlike the #5174 harness, the prior-grant probe is NOT stubbed —
    the retry must route on the real row state."""
    db = str(tmp_path / "coins.db")
    monkeypatch.setenv("AGENT_DB_PATH", db)
    monkeypatch.setenv("HERMES_DB_PATH", db)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    return db


def _cm():
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    # #5253: the connection authenticates as the payout wallet —
    # the stream's proof shape; these pins target retry mechanics.
    cm.wallet_for = MagicMock(return_value=WALLET)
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


def _submit_spy(monkeypatch, payload=None):
    calls: list[dict] = []
    payload = payload if payload is not None else {"success": True, "transaction_hash": "0xabc", "_outcome": "ok"}

    def spy(tx):
        calls.append(tx)
        return dict(payload)

    monkeypatch.setattr(agent_stream_coins._agent_stream, "_submit_transaction", spy)
    return calls


def _lock_at_note(monkeypatch, state: dict):
    """Database goes locked exactly at nonce-note writes while ``state['locked']``
    is set — the audit's transient outage, recoverable by flipping the flag."""
    real_factory = agent_stream_coins._agent_db_conn

    class _LockAtNoteConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if state["locked"] and "UPDATE coin_requests" in sql and ":nonce=" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, params)

        def commit(self):
            return self._inner.commit()

        def close(self):
            return self._inner.close()

    monkeypatch.setattr(agent_stream_coins, "_agent_db_conn", lambda: _LockAtNoteConn(real_factory()))


def _first_attempt_fails_note(monkeypatch, tmp_path):
    """Drive the audit's first act: claim, sign, note fails, abort pre-send."""
    db = _env(monkeypatch, tmp_path)
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    state = {"locked": True}
    _lock_at_note(monkeypatch, state)
    r1 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r1.get("error") == "grant temporarily unavailable — nothing was sent, retry shortly", (
        f"first act drifted from the audit shape: {r1}"
    )
    assert calls == [], "the first attempt must not have submitted anything"
    state["locked"] = False  # the database answers again
    return db, calls


def test_p1_retry_after_failed_note_is_paid_not_parked(monkeypatch, tmp_path):
    """The audit's repro verbatim. Pre-fix the retry parks at 'Pending
    manual approval' and nothing is ever paid; post-fix the retry
    re-drives the provably-never-sent claim and pays exactly once."""
    db, calls = _first_attempt_fails_note(monkeypatch, tmp_path)
    r2 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert len(calls) == 1, f"the retry must submit exactly one payment, got {len(calls)}"
    assert r2.get("action") == "coins_transferred", f"the retry must complete the grant: {r2}"
    rows = _rows(db)
    assert len(rows) == 1, "the retry completes the ORIGINAL row — no second grant row"
    assert rows[0]["transaction_hash"] == "0xabc", (
        f"the first request must not stay marked as being paid — it must BE paid: {rows[0]['transaction_hash']}"
    )


def test_p2_nonce_annotated_claim_is_never_redriven(monkeypatch, tmp_path):
    """Safety boundary: a claim carrying ``:nonce=`` is genuinely ambiguous
    — it may have been submitted. A retry must NOT re-drive it; the row
    parks for reconciliation exactly as before."""
    db = _env(monkeypatch, tmp_path)
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch, payload={"_outcome": "ambiguous"})
    # first request: annotate LANDS, submit is ambiguous — the #3402 shape
    asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert len(calls) == 1
    rows = _rows(db)
    assert ":nonce=" in (rows[0]["transaction_hash"] or "")
    calls.clear()
    # retry: must not fire another payment — reconciliation territory —
    # and must not be told "retry shortly" either: that answer is only
    # honest for a provably-never-sent claim. An ambiguous row re-driven
    # would fail its annotate CAS forever, inviting an infinite retry loop
    # over a payment that may already be in flight.
    r2 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert calls == [], f"an annotated (ambiguous) claim must never be re-driven: {calls}"
    assert "retry shortly" not in str(r2.get("error", "")), (
        f"the ambiguous row must keep the reconciliation answer, not the retry invitation: {r2}"
    )


def test_p3_no_double_pay_across_the_completed_retry(monkeypatch, tmp_path):
    """After the retry completes the grant, a third request takes the
    repeat path (manual approval) — the re-drive opens no re-grant hole."""
    db, calls = _first_attempt_fails_note(monkeypatch, tmp_path)
    asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert len(calls) == 1
    r3 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert len(calls) == 1, f"a third payment must never fire: {calls}"
    assert r3.get("action") != "coins_transferred", "the repeat path must not auto-pay again"


def test_p4_paid_wallet_repeat_path_unchanged(monkeypatch, tmp_path):
    """Control: a wallet with a genuinely PAID row still parks at the
    repeat-approval path — only provably-never-sent claims re-drive."""
    _env(monkeypatch, tmp_path)
    _signer(monkeypatch)
    calls = _submit_spy(monkeypatch)
    r1 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert r1.get("action") == "coins_transferred"
    assert len(calls) == 1
    r2 = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
    assert len(calls) == 1, "no re-drive of a completed payment"
    assert r2.get("action") != "coins_transferred"
