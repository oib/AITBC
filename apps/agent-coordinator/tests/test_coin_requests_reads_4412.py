"""Hub-ledger read endpoints for off-hub CLIs (#4412).

Coin-request ledgers are per-host sqlite files: a follower's copy is stale
or empty, so ``aitbc coin-requests list|show|reconcile`` on a follower must
ask the hub. ``GET /coin-requests`` and ``GET /coin-requests/{id}`` are that
read — gated on a hub-operator credential, never the published
``FOLLOWER_API_KEY`` (the rows expose every payout wallet, amount and
audit trail).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus

from .conftest import PAYOUT

OPERATOR_KEY = "test-operator-key"
FOLLOWER_KEY = "test-published-follower-key"


def _seed(client_rows: list[dict]) -> None:
    with agent_db.get_db_session() as session:
        now = datetime.now(UTC).replace(tzinfo=None)
        for spec in client_rows:
            session.add(
                CoinRequest(
                    id=spec["id"],
                    sender=spec.get("sender", "agent-alpha"),
                    recipient=spec.get("wallet_address", "0x" + "ab" * 20),
                    amount=spec.get("amount", PAYOUT),
                    wallet_address=spec.get("wallet_address", "0x" + "ab" * 20),
                    status=spec.get("status", CoinRequestStatus.APPROVED),
                    approval_mode="automatic",
                    approved_by="coin-request-policy",
                    approved_at=now,
                    created_at=now - timedelta(minutes=spec.get("age_minutes", 0)),
                    expires_at=now + timedelta(hours=23),
                    transaction_hash=spec.get("transaction_hash"),
                    audit_log=spec.get("audit_log"),
                )
            )
        session.commit()


def _get(client, path: str, key: str | None):
    headers = {"x-api-key": key} if key is not None else {}
    return client.get(f"/api/v1/agent/coin-requests{path}", headers=headers)


@pytest.fixture
def operator_env(monkeypatch, coin_request_env):
    """Distinct operator vs published-follower keys so the auth split is real.

    Depends on ``coin_request_env`` so its key assignments land after the
    shared fixture's (which would otherwise re-set COORDINATOR_API_KEY).
    """
    monkeypatch.setenv("COORDINATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setenv("FOLLOWER_API_KEY", FOLLOWER_KEY)
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")


def test_list_requires_a_key(bare_client) -> None:
    assert _get(bare_client, "", None).status_code == 401


def test_list_refuses_the_published_follower_key(bare_client, operator_env) -> None:
    """FOLLOWER_API_KEY is public — it must not read the payout ledger."""
    assert _get(bare_client, "", FOLLOWER_KEY).status_code == 401


def test_list_accepts_an_operator_key(bare_client, operator_env) -> None:
    _seed([{"id": "req-a"}, {"id": "req-b", "age_minutes": 5}])
    response = _get(bare_client, "", OPERATOR_KEY)
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 2
    # Newest first.
    assert [r["request_id"] for r in body["requests"]] == ["req-a", "req-b"]
    row = body["requests"][0]
    assert row["status"] == "approved"
    assert row["amount"] == PAYOUT
    assert row["wallet_address"] == "0x" + "ab" * 20


def test_list_filters(bare_client, operator_env) -> None:
    _seed(
        [
            {"id": "req-auto", "sender": "agent-alpha", "status": CoinRequestStatus.APPROVED},
            {"id": "req-manual", "sender": "agent-beta", "status": CoinRequestStatus.PENDING},
            {"id": "req-paid", "sender": "agent-alpha", "transaction_hash": "0x" + "11" * 32},
        ]
    )
    pending = _get(bare_client, "?status=pending", OPERATOR_KEY).json()
    assert [r["request_id"] for r in pending["requests"]] == ["req-manual"]
    by_sender = _get(bare_client, "?sender=agent-alpha", OPERATOR_KEY).json()
    assert {r["request_id"] for r in by_sender["requests"]} == {"req-auto", "req-paid"}
    executed = _get(bare_client, "?executed_only=true", OPERATOR_KEY).json()
    assert [r["request_id"] for r in executed["requests"]] == ["req-paid"]


def test_list_rejects_an_unknown_status(bare_client, operator_env) -> None:
    assert _get(bare_client, "?status=bogus", OPERATOR_KEY).status_code == 422


def test_show_returns_the_full_row(bare_client, operator_env) -> None:
    _seed([{"id": "req-show", "audit_log": "Registered by follower", "transaction_hash": "0x" + "22" * 32}])
    response = _get(bare_client, "/req-show", OPERATOR_KEY)
    assert response.status_code == 200
    row = response.json()
    assert row["request_id"] == "req-show"
    assert row["transaction_hash"] == "0x" + "22" * 32
    assert row["audit_log"] == "Registered by follower"
    assert row["created_at"] is not None


def test_show_404s_on_an_unknown_id(bare_client, operator_env) -> None:
    assert _get(bare_client, "/req-nope", OPERATOR_KEY).status_code == 404


def test_show_refuses_the_follower_key(bare_client, operator_env) -> None:
    _seed([{"id": "req-x"}])
    assert _get(bare_client, "/req-x", FOLLOWER_KEY).status_code == 401
