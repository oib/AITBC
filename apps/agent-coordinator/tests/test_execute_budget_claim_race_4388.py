"""#4388: POST /execute budget gate and claim must be one transaction.

Pre-fix the route summed paid auto-grants in its own session, released it,
then CAS-claimed the row — N concurrent executes on *different* request_ids
all read the same ``spent``, all passed the rolling budget, and all paid.
The WS grant path already serializes this under BEGIN IMMEDIATE
(``_budgeted_claim_coin_request``, #1658); ``_claim_for_execution`` now
does the same for the HTTP path.

These tests race real threads against the real route + real SQLite file:

* 6 concurrent executes of 1-AIT automatic requests against a 2-AIT hourly
  budget -> exactly 2 pay, the rest 429 — never 6 payouts.
* the same race with ``manual`` approval_mode -> budget does not apply,
  every request claims (operator approval is the authority).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from agent_app.routers import coin_requests
from agent_app.services import coin_request_policy as policy

from .conftest import API_KEY, PAYOUT, TX_HASH, signed_transactions


N_RACERS = 6
# #5170: the window counts each payment's transaction fee too, so "exactly
# two payouts fit" means two amount+fee pairs — the third payment's probe
# then reads two settled rows and breaks the cap.
HOURLY_BUDGET = (PAYOUT + 360000) * 2  # exactly two payouts with their fees fit


def _seed_automatic_requests(ids: list[str]) -> None:
    """N APPROVED automatic rows, each payable once, none yet claimed."""
    now = datetime.now(UTC).replace(tzinfo=None)
    with agent_db.get_db_session() as session:
        for i, rid in enumerate(ids):
            session.add(
                CoinRequest(
                    id=rid,
                    sender=f"agent-{i}",
                    recipient="hub-coordinator",
                    amount=PAYOUT,
                    wallet_address=f"0x{i:040x}",
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="automatic",
                    approved_by="coin-request-policy",
                    approved_at=now,
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )


def _seed_manual_requests(ids: list[str]) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    with agent_db.get_db_session() as session:
        for i, rid in enumerate(ids):
            session.add(
                CoinRequest(
                    id=rid,
                    sender=f"agent-{i}",
                    recipient="hub-coordinator",
                    amount=PAYOUT,
                    wallet_address=f"0x{i:040x}",
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="manual",
                    approved_by="cli",
                    approved_at=now,
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )


def _race_executes(ids: list[str]) -> list[int]:
    """Fire one POST /execute per request_id through real TestClients."""
    app = FastAPI()
    app.include_router(coin_requests.router)
    results: list[int] = [0] * len(ids)
    barrier = threading.Barrier(len(ids))

    def worker(i: int) -> None:
        barrier.wait(timeout=15)
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/v1/agent/coin-requests/execute",
            json={
                "request_id": ids[i],
                "sender": f"agent-{i}",
                "amount": PAYOUT,
                "wallet_address": f"0x{i:040x}",
                "approved_by": "cli",
            },
            headers={"x-api-key": API_KEY},
        )
        results[i] = resp.status_code

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(ids))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


def _budget(monkeypatch) -> None:
    monkeypatch.setattr(policy, "auto_budget_per_hour", lambda: HOURLY_BUDGET)
    monkeypatch.setattr(policy, "auto_budget_per_day", lambda: 10**15)


def test_concurrent_executes_never_exceed_auto_budget(coin_request_env, monkeypatch):
    """6 racers against an hourly budget fitting exactly two payouts with
    their fees: exactly 2 payouts, 4 budget refusals — the pre-fix
    check-then-claim gap paid all 6."""
    _budget(monkeypatch)
    ids = [f"req-race-{i}" for i in range(N_RACERS)]
    _seed_automatic_requests(ids)

    codes = _race_executes(ids)

    paid = [c for c in codes if c == 200]
    refused = [c for c in codes if c == 429]
    assert len(paid) == 2, f"expected exactly 2 payouts within budget, got codes {codes}"
    assert len(refused) == 4, f"expected 4 budget refusals, got codes {codes}"
    assert len(signed_transactions()) == 2

    paid_ids = {ids[i] for i, c in enumerate(codes) if c == 200}

    # Paid rows carry a settled tx hash; refused rows stay APPROVED and
    # unclaimed so a later budget window can still execute them.
    with agent_db.get_db_session() as session:
        for rid in ids:
            row = session.query(CoinRequest).filter(CoinRequest.id == rid).one()
            if rid in paid_ids:
                assert row.transaction_hash == TX_HASH
            else:
                assert row.transaction_hash is None
                assert row.status == CoinRequestStatus.APPROVED


def test_concurrent_manual_executes_ignore_budget(coin_request_env, monkeypatch):
    """approval_mode='manual' skips the rolling budget entirely — an
    operator's approval is the authority; all racers claim their own row."""
    _budget(monkeypatch)
    ids = [f"req-manual-{i}" for i in range(N_RACERS)]
    _seed_manual_requests(ids)

    codes = _race_executes(ids)

    assert codes == [200] * N_RACERS, f"manual rows must all execute, got {codes}"
    assert len(signed_transactions()) == N_RACERS
