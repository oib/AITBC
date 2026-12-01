"""#3399 pins — tasks router hygiene.

* ``_admin_settle_entry`` carried an ``action`` argument it never used —
  dropped; both settle routes call it with ``escrow_id`` only.
* ``admin_release_escrow`` built the release submitter — including
  ``float(auto_reinvest_pct)`` — *outside* its try, so a corrupt stored
  percentage escaped as an unhandled 500 where ``/complete`` answers 409.
  The submitter construction now sits inside the try.
* Post-release bookkeeping (``_record_reinvest_outcome``,
  ``persist_entry``, ``_settle_load_balancer_assignment``) ran inside the
  release try on both ``/complete`` and the admin release route, so a
  bookkeeping failure after a committed release answered 502 "the payment
  was not released" — a lie. Bookkeeping is now best-effort after the
  release commits.

(The audit's docstring-placement item needs no change: every /v1/tasks
route already emits a description in the generated OpenAPI spec —
verified against docs/api/agent-coordinator-openapi.json.)
"""

from __future__ import annotations

import inspect
import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto.crypto import (  # noqa: E402
    derive_ethereum_address,
    generate_ethereum_private_key,
    sign_transaction_data,
)
from aitbc.crypto.payment_escrow import PaymentEscrow  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

BUYER = "0x" + "aa" * 20


def _legacy_sig(pk: str, action: str, task_id: str, **extra) -> dict:
    fields = {"action": action, "task_id": task_id, "signed_at": extra.pop("signed_at"), **extra}
    return {"signature": sign_transaction_data(fields, pk), **fields}


@pytest.fixture
def state_env(monkeypatch):
    """Shared fake state: real PaymentEscrow, bookkeeping-only locks."""
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = PaymentEscrow()
    fake_state.escrow_rpc = None
    fake_state.load_balancer = None
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    return TestClient(app), fake_state


def _locked(fake_state, task_id: str, agent: str, amount: int = 100):
    entry = fake_state.payment_escrow.create_escrow(task_id=task_id, chain_id="c", requester=BUYER, agent=agent, amount=amount)
    fake_state.payment_escrow.lock(entry.escrow_id)
    return entry


class TestAdminSettleEntrySignature:
    def test_no_unused_action_parameter(self):
        params = list(inspect.signature(tasks_router._admin_settle_entry).parameters)
        assert params == ["escrow_id"]


class TestAdminReleaseHygiene:
    def test_corrupt_auto_reinvest_pct_is_409_not_500(self, state_env, monkeypatch):
        """float() on a corrupt stored percentage must land in the route's
        ValueError->409 mapping, not escape as an unhandled 500."""
        client, fake_state = state_env
        # The submitter branch only builds when an on-chain lock exists.
        fake_state.escrow_rpc = MagicMock()
        entry = _locked(fake_state, "t-badpct", "0xAgent")
        entry.tx_hash_lock = "0x" + "11" * 32
        entry.metadata["auto_reinvest_pct"] = "not-a-number"

        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "reviewed"})

        assert resp.status_code == 409, resp.text

    def test_bookkeeping_failure_after_release_is_not_502(self, state_env, monkeypatch):
        """_record_reinvest_outcome raising post-release must not turn a
        committed release into a 502 'payment was not released'."""
        client, fake_state = state_env
        entry = _locked(fake_state, "t-rel-ok", "0xAgent")

        def _boom(*_a, **_k):
            raise RuntimeError("ledger unavailable")

        monkeypatch.setattr(tasks_router, "_record_reinvest_outcome", _boom)
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "reviewed"})

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "success"


class TestCompleteBookkeepingSplit:
    def test_bookkeeping_failure_after_release_is_not_502(self, state_env, monkeypatch):
        """Same lie on /complete: the escrow released, then bookkeeping died —
        the answer must be success, not 502 'payment was not released'."""
        client, fake_state = state_env
        pk = generate_ethereum_private_key()
        agent = derive_ethereum_address(pk)
        _locked(fake_state, "t-comp", agent)

        def _boom(*_a, **_k):
            raise RuntimeError("ledger unavailable")

        monkeypatch.setattr(tasks_router, "_record_reinvest_outcome", _boom)
        body = _legacy_sig(pk, "complete", "t-comp", signed_at=int(time.time()), amount_units=30)
        resp = client.post("/v1/tasks/t-comp/complete", json=body)

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "success"
