"""#3435: escrow evidence stamps require a verified envelope from the bound party.

``/send`` stamped ``result_delivered_at`` / ``attestation_claimed_*`` on the
task's LOCKED escrow for *any* sender, recipient, and signature state — any
registered agent who knew a ``task_id`` could forge the UNPAID-WORK-RISK flag
or overwrite the buyer's attestation audit trail. Evidence now stamps only
when the envelope verified AND its signer is the escrow's bound party
(``entry.agent`` for ``task_result``, ``entry.requester`` for
``task_attest``); unsigned envelopes in advisory/disabled mode are ignored.
"""

from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.routers import messages as messages_router  # noqa: E402
from agent_app.routers.messages import SendMessageRequest, _note_task_escrow_evidence  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
OTHER = "0xMallory"
CHAIN_ID = "ait-test-chain"


def _locked(escrow: PaymentEscrow, task_id: str):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=100)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "11" * 32)
    entry.expires_at = time.time() + 3600
    return entry


def _req(message_type: str, task_id: str, signer: str | None = None, **content) -> SendMessageRequest:
    payload = {"task_id": task_id, **content}
    return SendMessageRequest(sender="agent-x", recipient="agent-y", content=payload, message_type=message_type, signer=signer)


@pytest.fixture
def escrow(monkeypatch):
    esc = PaymentEscrow()
    monkeypatch.setattr(state, "payment_escrow", esc)
    return esc


class TestSignerGate:
    def test_wrong_signer_cannot_stamp_delivery(self, escrow):
        entry = _locked(escrow, "t-wrong")
        _note_task_escrow_evidence(_req("task_result", "t-wrong", signer=OTHER, status="success"), "m1", "verified")
        assert "result_delivered_at" not in entry.metadata

    def test_unverified_status_cannot_stamp(self, escrow):
        entry = _locked(escrow, "t-unver")
        for status in (None, "unsigned", "invalid"):
            _note_task_escrow_evidence(_req("task_result", "t-unver", signer=PROVIDER, status="success"), "m1", status)
        assert "result_delivered_at" not in entry.metadata

    def test_verified_without_signer_cannot_stamp(self, escrow):
        entry = _locked(escrow, "t-nosig")
        _note_task_escrow_evidence(_req("task_result", "t-nosig", status="success"), "m1", "verified")
        assert "result_delivered_at" not in entry.metadata

    def test_provider_cannot_stamp_buyer_attestation(self, escrow):
        """task_attest binds to entry.requester — the provider's verified
        signature must not overwrite the buyer's claim audit trail."""
        entry = _locked(escrow, "t-att-wrong")
        _note_task_escrow_evidence(
            _req("task_attest", "t-att-wrong", signer=PROVIDER, job_tx_hash="0x" + "ab" * 32), "m2", "verified"
        )
        assert "attestation_claimed_job_tx_hash" not in entry.metadata

    def test_buyer_verified_attest_still_stamps(self, escrow):
        entry = _locked(escrow, "t-att-ok")
        _note_task_escrow_evidence(
            _req("task_attest", "t-att-ok", signer=BUYER, job_tx_hash="0x" + "ab" * 32), "m3", "verified"
        )
        assert entry.metadata["attestation_claimed_job_tx_hash"] == "0x" + "ab" * 32

    def test_quote_and_accept_stamp_accepted_price(self, escrow, monkeypatch):
        entry = _locked(escrow, "t-quote-evidence")
        persists = []
        monkeypatch.setattr(escrow, "persist_entry", lambda row: persists.append(row))
        _note_task_escrow_evidence(
            _req("task_quote", "t-quote-evidence", signer=PROVIDER, price="0.02", offer_id="offer-1"), "mq", "verified"
        )
        assert entry.metadata["provider_quote_price"] == "0.02"
        assert "accepted_quote_price" not in entry.metadata
        _note_task_escrow_evidence(_req("task_accept", "t-quote-evidence", signer=BUYER, offer_id="offer-1"), "ma", "verified")
        assert entry.metadata["accepted_quote_price"] == "0.02"
        assert persists

    def test_wrong_signers_cannot_stamp_quote_evidence(self, escrow):
        entry = _locked(escrow, "t-quote-wrong")
        _note_task_escrow_evidence(_req("task_quote", "t-quote-wrong", signer=BUYER, price="0.02"), "mq", "verified")
        _note_task_escrow_evidence(_req("task_accept", "t-quote-wrong", signer=PROVIDER), "ma", "verified")
        assert "provider_quote_price" not in entry.metadata
        assert "accepted_quote_price" not in entry.metadata

    def test_provider_verified_result_still_stamps(self, escrow):
        entry = _locked(escrow, "t-res-ok")
        _note_task_escrow_evidence(_req("task_result", "t-res-ok", signer=PROVIDER, status="success"), "m4", "verified")
        assert entry.metadata["result_delivered_at"]
        assert entry.metadata["result_delivered_message_id"] == "m4"


class TestSendEndpointDisabledMode:
    """End-to-end: signature mode ``disabled`` verifies nothing, so /send
    must not stamp evidence even for a well-formed task_result."""

    def test_disabled_mode_send_does_not_stamp(self, escrow, monkeypatch):
        entry = _locked(escrow, "t-send-disabled")
        storage = MagicMock()
        storage.store_message = AsyncMock(return_value=True)
        storage.get_message = AsyncMock(return_value=None)
        storage.update_message_status = AsyncMock(return_value=True)
        cm = MagicMock()
        cm.send_personal_message = AsyncMock(return_value=False)
        monkeypatch.setattr(
            messages_router,
            "state",
            MagicMock(message_storage=storage, payment_escrow=escrow),
        )
        monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")

        app = FastAPI()
        app.include_router(messages_router.router)
        resp = TestClient(app).post(
            "/api/v1/agent/messages/send",
            json={
                "sender": "agent-x",
                "recipient": "agent-y",
                "content": {"task_id": "t-send-disabled", "status": "success"},
                "message_type": "task_result",
                "encrypt": False,
            },
        )
        assert resp.status_code == 200, resp.text
        assert "result_delivered_at" not in entry.metadata
        assert entry.status == EscrowStatus.LOCKED
