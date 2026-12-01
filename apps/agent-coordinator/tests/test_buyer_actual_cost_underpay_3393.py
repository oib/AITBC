"""#3393 (AUDIT-AC-MONEY-BUYER-ACTUAL-COST-UNDERPAY-1): attested-cost underpay.

The release ceiling was ``min(buyer-attested actual_cost, entry.amount)``
with no lock-time price floor and no provider consent on the sweep path:
a buyer could seal a ``software_job`` attestation claiming a token
``actual_cost`` after delivery, the attestation pass would settle the
escrow for that amount, and the chain would auto-refund the rest — the
provider paid for delivered work and got ~nothing.

The agreed price is ``entry.amount`` — the amount locked at escrow
creation, the only durable price on the row (quotes live in volatile
message state by design, #3085). The fix:

* the sweep releases only when the attestation covers the agreed price
  (``attested_units >= entry.amount`` → bill ``entry.amount``); an
  under-attested row stays LOCKED — still attested, so never refunded —
  and is flagged ``unpaid_work_review`` for the operator settle path;
* ``/complete`` is unchanged in substance: the provider's signed
  ``amount_units`` IS the consent for a below-price release, still capped
  by the attested cost — only its 409 text was wrong (it claimed "the
  accepted quote binds the release"; no quote is consulted anywhere).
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
from aitbc.crypto.crypto import (  # noqa: E402
    derive_ethereum_address,
    generate_ethereum_private_key,
    sign_transaction_data,
)

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _attestation_release_pass, _escrow_sweep_once  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

BUYER = "0xBuyer"
JOB_TX = "0x" + "ab" * 32
CHAIN_ID = "ait-test-chain-3393"


def _attestation_row(task_id: str, *, tx_hash: str = JOB_TX, actual_cost: str = "1", **over) -> dict:
    payload = {
        "action": "software_job",
        "status": "completed",
        "job_id": task_id,
        "result_hash": "0x" + "cd" * 32,
        "buyer_address": BUYER,
        "provider_address": "0xProvider",
        "actual_cost": actual_cost,
    }
    payload.update(over.pop("payload_over", {}))
    row = {
        "transaction_id": 42,
        "tx_hash": tx_hash,
        "block_height": 11,
        "sender": BUYER,
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": payload,
    }
    row.update(over)
    return row


class _ChainRPC:
    """ChainEscrowClient stand-in for the sweep paths."""

    def __init__(self, rows: list[dict] | None = None):
        self.rows = rows if rows is not None else []
        self.release_calls: list[dict] = []
        self.refund_calls: list[dict] = []

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        assert transaction_type == "GPU_MARKET"
        return [r for r in self.rows if (r.get("payload") or {}).get("job_id") == job_id]

    def transaction_probe(self, tx_hash, chain_id=None):
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        return None

    def get_escrow_record(self, job_id):
        return None

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        return {"tx_hash": "0x" + "ef" * 32}

    def refund(self, job_id, *, reason="timeout"):
        self.refund_calls.append({"job_id": job_id, "reason": reason})
        return "0x" + "99" * 32


@pytest.fixture
def sweep_env(monkeypatch):
    escrow = PaymentEscrow()
    rpc = _ChainRPC()
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)
    return escrow, rpc


def _locked(escrow: PaymentEscrow, task_id: str, *, expires_in: float = 3600.0, amount: int = 100):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester=BUYER,
        agent="0xProvider",
        amount=amount,
    )
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "11" * 32)
    entry.tx_hash_lock = "0x" + "11" * 32
    entry.expires_at = time.time() + expires_in
    return entry


class TestSweepUnderAttestation:
    """The headline pin: a token actual_cost must never settle the escrow."""

    def test_under_attested_cost_never_auto_releases(self, sweep_env):
        """Unfixed: the sweep released min(attested, lock) = 36 units and
        refunded the remaining 64 — the buyer-dictated underpay."""
        escrow, rpc = sweep_env
        rpc.rows = [_attestation_row("t-under", actual_cost="0.000001")]
        entry = _locked(escrow, "t-under", amount=100)

        result = _attestation_release_pass(escrow)

        # The attestation is real — it still suppresses the refund path.
        assert result.attested == {"t-under": JOB_TX}
        assert rpc.release_calls == []
        assert entry.status == EscrowStatus.LOCKED
        assert entry.metadata["unpaid_work_review"] == "attested_below_agreed_price"
        assert entry.metadata["attested_units"] == "36"

    def test_under_attested_expired_escrow_never_refunds(self, sweep_env):
        """Even past expiry the contested row stays LOCKED for review —
        delivered-and-attested work is never refunded to the buyer."""
        escrow, rpc = sweep_env
        rpc.rows = [_attestation_row("t-under-exp", actual_cost="0.000001")]
        entry = _locked(escrow, "t-under-exp", expires_in=-10, amount=100)
        entry.metadata["result_delivered_at"] = time.time() - 100
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        assert expired == []
        assert entry.status == EscrowStatus.LOCKED
        assert rpc.release_calls == []
        assert rpc.refund_calls == []
        assert entry.metadata["unpaid_work_review"] == "attested_below_agreed_price"

    def test_attestation_covering_price_releases_full_lock(self, sweep_env):
        """Guard: attested >= agreed price → bill the full locked amount."""
        escrow, rpc = sweep_env
        rpc.rows = [_attestation_row("t-cover", actual_cost="2")]
        entry = _locked(escrow, "t-cover", amount=100)

        _attestation_release_pass(escrow)

        assert rpc.release_calls[0]["amount_units"] == 100
        assert entry.status == EscrowStatus.RELEASED


# ---------------------------------------------------------------------------
# /complete path: provider-signed amount_units is the consent for a
# below-price release; only the 409 text was defective.
# ---------------------------------------------------------------------------


def _sealed_job_record(task_id: str, provider: str, **over) -> dict:
    payload = {
        "action": "software_job",
        "status": "completed",
        "job_id": task_id,
        "result_hash": "0x" + "cd" * 32,
        "buyer_address": BUYER,
        "provider_address": provider,
        "actual_cost": "1",
    }
    payload.update(over)
    return {
        "status": "confirmed",
        "block_height": 11,
        "transaction_id": 200,
        "type": "GPU_MARKET",
        "sender": BUYER,
        "payload": payload,
    }


class _AttestingRPC:
    def __init__(self, record: dict | None = None):
        self.record = record
        self.release_kwargs: dict = {}
        self.release_calls = 0

    def transaction_status(self, tx_hash, chain_id=None):
        if tx_hash == JOB_TX:
            return self.record
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def get_escrow_record(self, job_id):
        return None

    def release(self, job_id, **kwargs):
        self.release_calls += 1
        self.release_kwargs = kwargs
        return {"tx_hash": "0xrel"}


def _complete_sig(task_id: str, pk: str, **body_extra):
    signed_at = int(time.time())
    body: dict = {"signed_at": signed_at, **body_extra}
    fields = {
        "action": "complete",
        "task_id": task_id,
        "signed_at": signed_at,
        "amount_units": body.get("amount_units") or 0,
    }
    body["signature"] = sign_transaction_data(fields, pk)
    return body


@pytest.fixture
def api_env(monkeypatch):
    escrow = PaymentEscrow()
    distributor = MagicMock()
    distributor.submit_task = AsyncMock(return_value=True)
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "task_distributor", distributor)
    monkeypatch.setattr(state, "escrow_rpc", None)
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    return TestClient(app), escrow


def _api_locked(escrow: PaymentEscrow, task_id: str, agent: str, amount: int = 100):
    entry = escrow.create_escrow(task_id=task_id, chain_id="c", requester=BUYER, agent=agent, amount=amount)
    escrow.lock(entry.escrow_id)
    entry.tx_hash_lock = "0x" + "ef" * 32
    return entry


class TestCompletePath:
    def test_overbill_409_names_attested_cap_not_quote(self, api_env, monkeypatch):
        """The 409 must describe the actual binding — the buyer-attested
        actual_cost — not claim an accepted quote (none is consulted)."""
        client, escrow = api_env
        pk = generate_ethereum_private_key()
        provider = derive_ethereum_address(pk)
        record = _sealed_job_record("t-over", provider, actual_cost="0.000001")
        monkeypatch.setattr(state, "escrow_rpc", _AttestingRPC(record))
        _api_locked(escrow, "t-over", provider)

        resp = client.post(
            "/v1/tasks/t-over/complete",
            json=_complete_sig("t-over", pk, job_tx_hash=JOB_TX, amount_units=100),
        )

        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "attested" in detail
        assert "quote" not in detail.lower()

    def test_provider_consented_partial_release_still_works(self, api_env, monkeypatch):
        """Guard: the provider's signed amount_units below the agreed price
        is the consent the sweep lacks — it releases the consented amount
        when the attestation covers it."""
        client, escrow = api_env
        pk = generate_ethereum_private_key()
        provider = derive_ethereum_address(pk)
        rpc = _AttestingRPC(_sealed_job_record("t-consent", provider, actual_cost="0.01"))
        monkeypatch.setattr(state, "escrow_rpc", rpc)
        _api_locked(escrow, "t-consent", provider, amount=100)

        resp = client.post(
            "/v1/tasks/t-consent/complete",
            json=_complete_sig("t-consent", pk, job_tx_hash=JOB_TX, amount_units=30),
        )

        assert resp.status_code == 200, resp.text
        assert rpc.release_calls == 1
        assert rpc.release_kwargs["amount_units"] == 30
        assert escrow.get_escrow_for_task("t-consent").status == EscrowStatus.RELEASED
