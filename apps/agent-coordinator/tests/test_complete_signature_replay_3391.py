"""#3391 pins: provider /complete + /fail signature replay and result_ref ordering.

Three defects shared one root — the legacy ``signature`` + ``signed_at``
form has no nonce and was checked BEFORE the req-v1 form, so a body
carrying both never consumed the req-v1 nonce and replayed forever; a
non-finite ``signed_at`` (NaN parses clean) made the skew check NaN and
never went stale; and ``/complete`` persisted ``result_ref_signed`` before
the release state check, so a replayed signed body rewrote the result CID
on a row whose settle then failed.

Pins drive the real HTTP routes with real secp256k1 signatures.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto.agent_envelope import sign_request_claim  # noqa: E402
from aitbc.crypto.crypto import (  # noqa: E402
    derive_ethereum_address,
    generate_ethereum_private_key,
    sign_transaction_data,
)
from aitbc.crypto.payment_escrow import PaymentEscrow  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

RESULT_REF = "QmReplayResult3391"


class FakeEscrowRPC:
    async def transaction_status_async(self, tx_hash, chain_id=None):
        return {"status": "confirmed", "block_height": 123, "payload": {}}


@pytest.fixture
def client(monkeypatch):
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = PaymentEscrow()
    fake_state.escrow_rpc = FakeEscrowRPC()
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    return TestClient(app), fake_state


def _locked(fake_state, task_id: str, agent: str, amount: int = 100):
    """Bookkeeping-only lock (no tx_hash_lock) — no buyer attestation needed."""
    entry = fake_state.payment_escrow.create_escrow(
        task_id=task_id, chain_id="c", requester="0xBuyer", agent=agent, amount=amount
    )
    fake_state.payment_escrow.lock(entry.escrow_id)
    return entry


def _legacy_sig(pk: str, action: str, task_id: str, **extra) -> dict:
    fields = {"action": action, "task_id": task_id, "signed_at": extra.pop("signed_at"), **extra}
    return {"signature": sign_transaction_data(fields, pk), **fields}


def _req_v1_sig(pk: str, task_id: str, action: str, **extra) -> dict:
    timestamp = datetime.now(UTC).isoformat()
    nonce = uuid.uuid4().hex
    claim = {"task_id": task_id, "timestamp": timestamp, "nonce": nonce, **extra}
    return {
        "timestamp": timestamp,
        "nonce": nonce,
        "agent_signature": sign_request_claim(claim, pk),
    }


class TestNonFiniteSignedAt:
    def test_nan_signed_at_rejected(self, client):
        """``float('nan')`` makes the skew NaN — ``nan > 300`` is False, so
        unfixed code accepts a signature that can never go stale."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-nan", derive_ethereum_address(pk))
        body = _legacy_sig(pk, "complete", "t-nan", signed_at="nan", amount_units=30)
        resp = test_client.post("/v1/tasks/t-nan/complete", json=body)
        assert resp.status_code == 403
        assert "signed_at" in resp.json()["detail"].lower()

    def test_infinite_signed_at_rejected(self, client):
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-inf", derive_ethereum_address(pk))
        body = _legacy_sig(pk, "complete", "t-inf", signed_at="inf", amount_units=30)
        resp = test_client.post("/v1/tasks/t-inf/complete", json=body)
        assert resp.status_code == 403


class TestReqV1NonceAlwaysConsumed:
    def test_dual_signed_complete_replays_die_on_nonce(self, client):
        """A body carrying BOTH forms must take req-v1: the first call
        spends the nonce, the identical replay gets nonce_replayed — not a
        second release attempt through the nonce-less legacy path."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-dual", derive_ethereum_address(pk))
        legacy = _legacy_sig(pk, "complete", "t-dual", signed_at=int(time.time()), amount_units=30)
        v1 = _req_v1_sig(pk, "t-dual", "complete", amount_units=30)
        body = {**legacy, **v1, "amount_units": 30}

        first = test_client.post("/v1/tasks/t-dual/complete", json=body)
        assert first.status_code == 200, first.text
        second = test_client.post("/v1/tasks/t-dual/complete", json=body)
        assert second.status_code == 403
        assert "nonce" in second.json()["detail"].lower()

    def test_dual_signed_fail_replays_die_on_nonce(self, client):
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-dual-f", derive_ethereum_address(pk))
        legacy = _legacy_sig(pk, "fail", "t-dual-f", signed_at=int(time.time()))
        v1 = _req_v1_sig(pk, "t-dual-f", "fail")
        body = {**legacy, **v1}

        first = test_client.post("/v1/tasks/t-dual-f/fail", json=body)
        assert first.status_code == 200, first.text
        second = test_client.post("/v1/tasks/t-dual-f/fail", json=body)
        assert second.status_code == 403
        assert "nonce" in second.json()["detail"].lower()

    def test_invalid_req_v1_gets_no_legacy_fallback(self, client):
        """agent_signature present but unverifiable must not downgrade to
        the nonce-less legacy form."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        other_pk = generate_ethereum_private_key()
        _locked(fake_state, "t-down", derive_ethereum_address(pk))
        legacy = _legacy_sig(pk, "complete", "t-down", signed_at=int(time.time()), amount_units=30)
        timestamp = datetime.now(UTC).isoformat()
        nonce = uuid.uuid4().hex
        # A well-formed req-v1 signature from the WRONG key — recovers a
        # different address, so req-v1 rejects and must not fall back.
        wrong_sig = sign_request_claim(
            {"task_id": "t-down", "timestamp": timestamp, "nonce": nonce, "amount_units": 30}, other_pk
        )
        body = {**legacy, "agent_signature": wrong_sig, "timestamp": timestamp, "nonce": nonce, "amount_units": 30}
        resp = test_client.post("/v1/tasks/t-down/complete", json=body)
        assert resp.status_code == 403
        # The escrow must be untouched — no release happened.
        assert fake_state.payment_escrow.get_escrow_for_task("t-down").status.value == "locked"


class TestResultRefWrittenOnlyAfterRelease:
    def test_failed_release_leaves_no_result_ref(self, client):
        """A signed result_ref must not persist when the release then fails
        its state check — a replayed body cannot rewrite the result CID."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        entry = _locked(fake_state, "t-ref", derive_ethereum_address(pk))
        # Settle once so the row is already RELEASED — the replayed complete
        # passes signature + attestation, then dies inside release().
        fake_state.payment_escrow.release(entry.escrow_id)
        fields = {
            "action": "complete",
            "task_id": "t-ref",
            "signed_at": int(time.time()),
            "amount_units": 30,
            "result_ref": RESULT_REF,
        }
        resp = test_client.post(
            "/v1/tasks/t-ref/complete",
            json={
                "signed_at": fields["signed_at"],
                "signature": sign_transaction_data(fields, pk),
                "amount_units": 30,
                "result_ref": RESULT_REF,
            },
        )
        assert resp.status_code == 409, resp.text
        refreshed = fake_state.payment_escrow.get_escrow_for_task("t-ref")
        assert "result_ref_signed" not in refreshed.metadata

    def test_successful_release_records_result_ref(self, client):
        """Guard: the happy path still records the signed ref."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-ref-ok", derive_ethereum_address(pk))
        fields = {
            "action": "complete",
            "task_id": "t-ref-ok",
            "signed_at": int(time.time()),
            "amount_units": 30,
            "result_ref": RESULT_REF,
        }
        resp = test_client.post(
            "/v1/tasks/t-ref-ok/complete",
            json={
                "signed_at": fields["signed_at"],
                "signature": sign_transaction_data(fields, pk),
                "amount_units": 30,
                "result_ref": RESULT_REF,
            },
        )
        assert resp.status_code == 200, resp.text
        assert fake_state.payment_escrow.get_escrow_for_task("t-ref-ok").metadata.get("result_ref_signed") == RESULT_REF

    def test_legacy_only_signature_still_accepted(self, client):
        """Guard: pre-req-v1 callers keep working — no agent_signature, no nonce."""
        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        _locked(fake_state, "t-legacy", derive_ethereum_address(pk))
        resp = test_client.post(
            "/v1/tasks/t-legacy/complete",
            json=_legacy_sig(pk, "complete", "t-legacy", signed_at=int(time.time()), amount_units=30),
        )
        assert resp.status_code == 200, resp.text
