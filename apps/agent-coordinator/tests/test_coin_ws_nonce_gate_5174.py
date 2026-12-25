"""#5174 pins: no nonce note, no send — the WebSocket coin grant must not
submit a payment whose attempt nonce never landed on the claim.

Pre-fix `_annotate_claim_nonce` is fire-and-forget: a locked/unwritable
database or a missed CAS is logged (or silently dropped) and the submit
proceeds anyway. If that submit's answer is then lost, nothing anywhere
records that a payment is on its way — the claim expires, a retry pays
again, and the faucet pays twice. The HTTP path has refused this since
#3400 (`_prepare_attempt` aborts before submit when the fold does not
land); the audit wants the same invariant on the WebSocket path.

Pin matrix:
- defect: annotation write failure (no conn / operational error) -> no submit
- defect: annotation CAS misses (row already moved) -> no submit
- defect-shape: the abort does not mark the claim FAILED — nothing was
  sent, the claim stays retriable — and the answer is honest about it
- control: a landed annotation submits exactly as before
- control: the ambiguous-after-annotation shape of #3402 is intact —
  claim kept with its nonce marker
- control: a definite rejection still marks FAILED (the row did go out)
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
    db = str(tmp_path / "coins.db")
    monkeypatch.setenv("AGENT_DB_PATH", db)
    monkeypatch.setenv("HERMES_DB_PATH", db)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(agent_stream, "_has_received_initial_coins", lambda *a: False)
    return db


def _cm():
    cm = agent_stream.ConnectionManager()
    cm.send_personal_message = AsyncMock(return_value=True)
    # #5253: the connection authenticates as the payout wallet —
    # the stream's proof shape; these suites pin payment mechanics.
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
    """Replace the node submit boundary with a spy; returns the call list."""
    calls: list[dict] = []
    payload = payload if payload is not None else {"success": True, "transaction_hash": "0xabc", "_outcome": "ok"}

    def spy(tx):
        calls.append(tx)
        return dict(payload)

    monkeypatch.setattr(agent_stream_coins._agent_stream, "_submit_transaction", spy)
    return calls


class TestNonceNoteGate:
    def test_write_failure_means_no_submit(self, monkeypatch, tmp_path):
        """Defect pin — the audit's exact shape: the database answers
        normally for the whole claim flow and goes locked exactly at the
        nonce-note write. Pre-fix the payment is signed and submitted with
        no note anywhere; if the answer is then lost, nothing records it."""
        _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        calls = _submit_spy(monkeypatch)
        real_factory = agent_stream_coins._agent_db_conn

        class _LockAtNoteConn:
            """Pass-through connection that goes locked only on the nonce
            annotation — the claim creation and reads all succeed first."""

            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if "UPDATE coin_requests" in sql and ":nonce=" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def close(self):
                return self._inner.close()

        monkeypatch.setattr(agent_stream_coins, "_agent_db_conn", lambda: _LockAtNoteConn(real_factory()))
        asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert calls == [], f"submit happened with no nonce note: {calls}"

    def test_conn_loss_at_note_time_means_no_submit(self, monkeypatch, tmp_path):
        """Defect pin: the annotation's own connection comes back dead (the
        silent-return branch) while the rest of the flow has working ones —
        same invariant through the other failure layer."""
        _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        calls = _submit_spy(monkeypatch)
        real_factory = agent_stream_coins._agent_db_conn
        state = {"claimed": False}

        class _WatchConn:
            """Real pass-through that flips the factory to dead as soon as
            the claim marker exists — modelling a database that dies
            between the claim write and the note write."""

            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                result = self._inner.execute(sql, params)
                if "claiming:" in str(params) or "claiming:" in sql:
                    state["claimed"] = True
                return result

            def commit(self):
                return self._inner.commit()

            def close(self):
                return self._inner.close()

        def factory():
            if state["claimed"]:
                return None  # database gone by note time
            inner = real_factory()
            return _WatchConn(inner) if inner is not None else None

        monkeypatch.setattr(agent_stream_coins, "_agent_db_conn", factory)
        asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert calls == [], f"submit happened with no nonce note: {calls}"

    def test_cas_miss_means_no_submit(self, monkeypatch, tmp_path):
        """Defect pin: the claim row moved under the signer (the CAS updates
        zero rows) — submitting anyway pays a request someone else owns."""
        _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        calls = _submit_spy(monkeypatch)
        real_conn = agent_stream_coins._agent_db_conn

        class _MovedRowConn:
            """The CAS genuinely misses: the annotation UPDATE runs for real
            but against a request id that names no row — exactly what the
            database reports when the row moved under the signer."""

            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if "UPDATE coin_requests" in sql and ":nonce=" in sql and params:
                    params = tuple(["no-such-claim" if i == 1 else v for i, v in enumerate(params)])
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def close(self):
                return self._inner.close()

        monkeypatch.setattr(agent_stream_coins, "_agent_db_conn", lambda: _MovedRowConn(real_conn()))
        asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert calls == [], f"submit happened after a missed nonce CAS: {calls}"


class TestAbortShape:
    def test_abort_keeps_claim_retriable_not_failed(self, monkeypatch, tmp_path):
        """The abort is pre-send: nothing is in flight, so FAILED is a lie
        and freeing is a re-grant invitation. The claim stays live."""
        db = _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        _submit_spy(monkeypatch)
        real_factory = agent_stream_coins._agent_db_conn

        class _LockAtNoteConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if "UPDATE coin_requests" in sql and ":nonce=" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def close(self):
                return self._inner.close()

        monkeypatch.setattr(agent_stream_coins, "_agent_db_conn", lambda: _LockAtNoteConn(real_factory()))
        r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        rows = _rows(db)
        if rows:
            assert rows[0]["status"] != "FAILED", "a pre-send abort must not mark the claim FAILED"
        assert r.get("action") != "coin_request_received" or "unknown" not in r.get("reason", ""), (
            "the abort is not the ambiguous-submit shape — nothing was sent"
        )


class TestGateControls:
    def test_landed_annotation_submits_normally(self, monkeypatch, tmp_path):
        """Control: the happy path is untouched — note lands, submit goes,
        the answer carries the tx hash."""
        db = _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        calls = _submit_spy(monkeypatch)
        asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert len(calls) == 1, "happy path must submit exactly once"
        rows = _rows(db)
        assert rows[0]["status"] in ("COMPLETED", "APPROVED")

    def test_ambiguous_after_annotation_keeps_nonce_marker(self, monkeypatch, tmp_path):
        """Control: the #3402 shape is intact — an ambiguous submit after a
        LANDED note keeps the claim with its nonce marker."""
        db = _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        _submit_spy(monkeypatch, payload={"_outcome": "ambiguous"})
        r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert r["status"] == "pending_approval"
        rows = _rows(db)
        assert rows[0]["status"] == "APPROVED"
        assert ":nonce=" in (rows[0]["transaction_hash"] or ""), "the nonce marker must survive"

    def test_rejection_still_marks_failed(self, monkeypatch, tmp_path):
        """Control: a definite node rejection after a landed note still
        marks the claim FAILED — the gate only bites pre-send."""
        db = _env(monkeypatch, tmp_path)
        _signer(monkeypatch)
        _submit_spy(monkeypatch, payload={"_outcome": "rejected", "success": False})
        r = asyncio.run(agent_stream.request_coins_handler(_msg("agent-1"), _cm(), MagicMock()))
        assert r["action"] == "coin_request_failed"
        rows = _rows(db)
        assert rows[0]["status"] == "FAILED"
