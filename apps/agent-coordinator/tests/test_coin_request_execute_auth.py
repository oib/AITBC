"""The coin-request remote-execution endpoint signs treasury transfers (V23-62).

`POST /api/v1/agent/coin-requests/execute` exists so an island operator who holds no genesis
key can approve a payout and have the hub sign it. Past its one auth check it calls
`generate_signed_transaction` against the genesis wallet, so it is the only unauthenticated-
by-default path in the tree that moves money.

It had no tests. The CLI that drives it was covered by `tests/cli/test_commands_coin_requests.py`,
which was deleted in the `test(cleanup)` sweep, leaving the whole path uncovered on both sides
while the hub was publishing the key that opens it at
`https://hub.example.net/agent/blockchain-secrets.env` (V23-58).

The tests below split into two groups:

  - the API key gate, which is all the endpoint used to have;
  - the stored request as the authority for what gets paid, which is what it was missing.

The second group is the substance. `request_id` used to reach the handler and be used in exactly
one place: a log line. The hub never loaded the request, never checked it was approved, never
checked it existed, and never recorded that it paid out — so `amount` and `wallet_address` were
whatever the caller typed. That made the endpoint a general "send N from the treasury to X"
primitive wearing the name of a narrower operation, held shut by a shared secret that every
island operator holds and that was being served over plain HTTP.
"""

from __future__ import annotations

import pytest

from aitbc.models import CoinRequestStatus
from agent_app.routers import coin_requests

from .conftest import (
    API_KEY,
    FakeTransactionService,
    PAYOUT,
    TREASURY_BALANCE,
    TX_HASH,
    FakeHttpClient,
    signed_transactions,
    store_request,
    stored_request,
)

APPROVED = {"id": "req-0001", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}
PENDING = {"id": "req-0002", "amount": 250, "wallet_address": "0x3e68f68531Da9c0748083f9dA97EC6e61B7d4A89"}


@pytest.fixture
def client(bare_client, coin_request_env):
    """A hub holding one approved request and one still pending."""
    from aitbc.db import agent_db

    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
        store_request(session, PENDING, CoinRequestStatus.PENDING)
    return bare_client


def _body(**overrides) -> dict:
    body = {
        "request_id": APPROVED["id"],
        "sender": "agent-under-test",
        "amount": APPROVED["amount"],
        "wallet_address": APPROVED["wallet_address"],
        "approved_by": "cli",
    }
    body.update(overrides)
    return body


def _execute(client, key: str | None = API_KEY, **overrides):
    headers = {"x-api-key": key} if key is not None else {}
    return client.post("/api/v1/agent/coin-requests/execute", json=_body(**overrides), headers=headers)


# --- The API key gate -------------------------------------------------------------------


def test_a_request_with_no_key_is_refused(client) -> None:
    assert _execute(client, key=None).status_code == 401
    assert signed_transactions() == []


def test_a_request_with_the_wrong_key_is_refused(client) -> None:
    assert _execute(client, key="not-the-key").status_code == 401
    assert signed_transactions() == []


def test_secret_key_is_refused_by_default(client, monkeypatch) -> None:
    """#1855: the cluster-wide SECRET_KEY no longer opens the faucet route —
    one env leak must not yield treasury authority. Only the dedicated
    FOLLOWER_API_KEY does, unless the legacy hatch is armed."""
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    monkeypatch.delenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", raising=False)
    monkeypatch.setenv("SECRET_KEY", "the-other-value")

    assert _execute(client, key="the-other-value").status_code == 401
    assert signed_transactions() == []


def test_secret_key_accepted_under_the_legacy_hatch(client, monkeypatch) -> None:
    """Migration path for hubs not yet provisioned with FOLLOWER_API_KEY."""
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    monkeypatch.delenv("FOLLOWER_API_KEY", raising=False)
    monkeypatch.setenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", "1")
    monkeypatch.setenv("SECRET_KEY", "the-other-value")

    assert _execute(client, key="the-other-value").status_code == 200


def test_a_valid_key_signs_a_transfer_from_the_treasury(client) -> None:
    response = _execute(client)

    assert response.status_code == 200
    assert signed_transactions() == [
        {"to": APPROVED["wallet_address"], "amount": PAYOUT, "fee": coin_requests.TRANSACTION_FEE}
    ]


def test_a_payout_above_the_treasury_balance_is_refused(client, monkeypatch) -> None:
    monkeypatch.setattr(FakeTransactionService, "get_balance", lambda _self, _address: PAYOUT - 1)

    response = _execute(client)

    # #3416: an empty faucet is a server-side condition — 503, not a 400
    # that makes the follower think its request was malformed.
    assert response.status_code == 503
    assert signed_transactions() == []


# --- The stored request is the authority ------------------------------------------------


def test_the_amount_comes_from_the_stored_request_not_the_request_body(client) -> None:
    """The whole defect in one assertion.

    A caller asking to execute `req-0001` — a request approved for 100 — could name any figure
    and the hub signed it. Nothing reconciled the body against what was approved, so the
    endpoint's authority was the treasury balance rather than the approval.
    """
    response = _execute(client, amount=TREASURY_BALANCE - 1)

    assert response.status_code == 200
    assert signed_transactions()[0]["amount"] == PAYOUT
    assert response.json()["amount"] == PAYOUT


def test_the_destination_comes_from_the_stored_request_not_the_request_body(client) -> None:
    attacker = "0x3476E0ee27BC5959c00de93834a9a3d033d32DAA"

    response = _execute(client, wallet_address=attacker)

    assert response.status_code == 200
    assert signed_transactions()[0]["to"] == APPROVED["wallet_address"]
    assert response.json()["recipient"] == APPROVED["wallet_address"]


def test_an_unknown_request_id_is_refused(client) -> None:
    response = _execute(client, request_id="req-does-not-exist")

    assert response.status_code == 404
    assert signed_transactions() == []


def test_a_request_that_was_never_approved_is_refused(client) -> None:
    response = _execute(client, request_id=PENDING["id"], amount=PENDING["amount"])

    assert response.status_code == 409
    assert "not approved" in response.json()["detail"]
    assert signed_transactions() == []


def test_the_same_request_cannot_be_executed_twice(client) -> None:
    """A replay must not pay again, and must still tell the caller what happened.

    Returning the original hash rather than an error matters for the case this endpoint
    actually meets: the CLI posts, the hub signs and submits, the response is lost. The
    retry then reconciles instead of leaving the operator unsure whether it paid.
    """
    first = _execute(client)
    assert first.status_code == 200
    assert first.json()["already_executed"] is False

    second = _execute(client)

    assert second.status_code == 200
    assert second.json()["already_executed"] is True
    assert second.json()["tx_hash"] == first.json()["tx_hash"]
    assert len(signed_transactions()) == 1


def test_a_successful_execution_is_recorded_against_the_request(client) -> None:
    """Without this the replay guard has nothing to consult, and `list` never shows it paid."""
    _execute(client)

    stored = stored_request(APPROVED["id"])
    assert stored is not None
    assert stored.transaction_hash == TX_HASH
    assert TX_HASH in (stored.audit_log or "")


def test_a_failed_submission_leaves_the_request_executable(client, monkeypatch) -> None:
    """A signed-but-failed submission keeps its claim (#851) — the tx may be
    in the mempool — and the RETRY's chain check is what releases it, once it
    has confirmed nothing landed."""

    class _RejectingHttpClient(FakeHttpClient):
        def post(self, _path: str, json: dict) -> dict:  # noqa: A002
            raise RuntimeError("blockchain unreachable")

        def get_json(self, path, params=None):
            # Chain check: mempool and history both empty — nothing landed.
            return {"transactions": []} if path == "/rpc/mempool" else []

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _RejectingHttpClient, raising=False)
    # #3400: a fresh claim is never released — this pin exercises the
    # stale-claim release path, so age the claim out instantly.
    monkeypatch.setattr(coin_requests, "EXECUTION_CLAIM_LIVE_SECONDS", 0)
    assert _execute(client).status_code == 502

    stored = stored_request(APPROVED["id"])
    assert stored is not None
    assert stored.transaction_hash is not None
    assert stored.transaction_hash.startswith("claiming:")

    # The retry reconciles: empty chain → claim released, a 409 tells the
    # caller the way is clear; the call after it executes fresh and succeeds.
    assert _execute(client).status_code == 409
    assert stored_request(APPROVED["id"]).transaction_hash is None

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", FakeHttpClient, raising=False)
    assert _execute(client).status_code == 200


class _KeylessTransactionService(FakeTransactionService):
    def __init__(self) -> None:
        super().__init__()
        self.genesis_private_key = None


class _AddresslessTransactionService(FakeTransactionService):
    def __init__(self) -> None:
        super().__init__()
        self.genesis_address = None


def test_missing_faucet_key_returns_503(client, monkeypatch, caplog) -> None:
    """No FAUCET_* and no GENESIS_* key: execute fails closed with 503 (#609)."""
    monkeypatch.delenv("FAUCET_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("GENESIS_PRIVATE_KEY", raising=False)
    monkeypatch.setattr("agent_app.routers.coin_requests.TransactionService", _KeylessTransactionService)

    resp = _execute(client)

    assert resp.status_code == 503
    assert "FAUCET_PRIVATE_KEY" in resp.json()["detail"]
    for secret in ("0x" + "11" * 32,):
        assert secret not in resp.text and secret not in caplog.text


def test_missing_faucet_address_returns_503(client, monkeypatch) -> None:
    monkeypatch.delenv("FAUCET_ADDRESS", raising=False)
    monkeypatch.delenv("GENESIS_ADDRESS", raising=False)
    monkeypatch.setattr("agent_app.routers.coin_requests.TransactionService", _AddresslessTransactionService)

    resp = _execute(client)

    assert resp.status_code == 503
    assert "FAUCET_ADDRESS" in resp.json()["detail"]
