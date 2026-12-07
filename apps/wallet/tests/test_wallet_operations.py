"""Idempotency-Key handling on POST /wallets/{id}/send.

Wallet sends are the highest-risk replay surface: a broadcast that timed out
may have landed, so the ledger uses ``allow_adopt=False`` and terminal
failures — ambiguous outcomes go ``uncertain`` for operator resolution rather
than re-signing a second transaction.
"""

import os
import sqlite3
import stat
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from aitbc.operations import request_hash

from wallet_app.api_rest import router
from wallet_app.deps import get_keystore, get_ledger, require_admin_api_key
from wallet_app.models import WalletTransactionRequest
from fastapi import FastAPI

import wallet_app.api_rest as api_rest


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WALLET_OPERATIONS_DB", str(tmp_path / "ops.db"))
    api_rest._operations_ledger = None  # reset the module singleton
    # /send is rate-limited process-wide; tests share the 'testclient' bucket.
    from aitbc.rate_limiting import reset_rate_limit

    reset_rate_limit("testclient")

    keystore = MagicMock()
    keystore.sign_and_submit_transaction.return_value = {
        "success": True,
        "tx_hash": "0xdeadbeef",
        "status": "pending",
        "sender": "0xsender",
        "recipient": "0xrecipient",
        "amount": 5,
        "fee": 36,
        "nonce": 1,
    }
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    app.dependency_overrides[get_keystore] = lambda: keystore
    app.dependency_overrides[get_ledger] = lambda: MagicMock()
    app.dependency_overrides[require_admin_api_key] = lambda: None
    yield TestClient(app), keystore
    api_rest._operations_ledger = None


BODY = {"password": "pw", "recipient": "0xrecipient", "amount": 5}


def test_send_replays_same_tx(client):
    tc, keystore = client
    r1 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k1"})
    assert r1.status_code == 200
    r2 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k1"})
    assert r2.status_code == 200
    assert r2.json()["tx_hash"] == "0xdeadbeef"
    assert keystore.sign_and_submit_transaction.call_count == 1


def test_send_key_conflict_on_different_body(client):
    tc, _ = client
    tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k2"})
    r = tc.post("/v1/wallets/w1/send", json={**BODY, "amount": 9}, headers={"Idempotency-Key": "k2"})
    assert r.status_code == 409


def test_send_replays_across_password_change(client):
    """#3292: the idempotency hash excludes the password — the same key +
    same tx fields replay even when the password differs, and the stored
    request_hash carries no password material."""
    tc, keystore = client
    r1 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k5"})
    assert r1.status_code == 200
    r2 = tc.post(
        "/v1/wallets/w1/send",
        json={**BODY, "password": "different-pw"},
        headers={"Idempotency-Key": "k5"},
    )
    assert r2.status_code == 200
    assert r2.json()["tx_hash"] == "0xdeadbeef"
    assert keystore.sign_and_submit_transaction.call_count == 1

    conn = sqlite3.connect(os.environ["WALLET_OPERATIONS_DB"])
    (stored_hash,) = conn.execute("SELECT request_hash FROM operations").fetchone()
    conn.close()
    expected = request_hash(
        {
            "wallet_id": "w1",
            "body": WalletTransactionRequest(**BODY).model_dump(exclude={"password"}),
        }
    )
    assert stored_hash == expected
    # And the old oracle is gone: the hash of the password-inclusive body
    # must NOT match what was stored.
    assert stored_hash != request_hash({"wallet_id": "w1", "body": WalletTransactionRequest(**BODY).model_dump()})


def test_operations_db_is_owner_only(client, tmp_path):
    """#3292: wallet_operations.db is created 0600, not the unit's 0644."""
    tc, _ = client
    tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k6"})
    db = tmp_path / "ops.db"
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600


def test_wallet_ledger_db_is_owner_only(tmp_path):
    """#3292: wallet_ledger.db gets the same owner-only treatment as
    keystore.db — it was 0644 on a traversable data dir."""
    from wallet_app.ledger_mock.sqlite_adapter import SQLiteLedgerAdapter

    db = tmp_path / "wallet_ledger.db"
    SQLiteLedgerAdapter(db)
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600


def test_send_failure_marks_uncertain_not_retryable(client):
    tc, keystore = client
    keystore.sign_and_submit_transaction.return_value = {"success": False, "error": "insufficient funds"}
    r1 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k3"})
    assert r1.status_code == 400
    # A retry with the same key is refused — the outcome may have broadcast.
    keystore.sign_and_submit_transaction.return_value = {
        "success": True,
        "tx_hash": "0xabc",
        "status": "pending",
        "sender": "s",
        "recipient": "r",
        "amount": 5,
        "fee": 36,
        "nonce": 2,
    }
    r2 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k3"})
    assert r2.status_code == 409
    assert "unknown" in r2.json()["detail"]
    assert keystore.sign_and_submit_transaction.call_count == 1


def test_send_exception_marks_uncertain(client):
    tc, keystore = client
    keystore.sign_and_submit_transaction.side_effect = TimeoutError("rpc timeout")
    r1 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k4"})
    assert r1.status_code == 500
    keystore.sign_and_submit_transaction.side_effect = None
    r2 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k4"})
    assert r2.status_code == 409


def test_send_requires_idempotency_key(client):
    """#2930: an unkeyed send has no dedup backstop — a retry after an
    ambiguous broadcast would sign a new tx at the advanced nonce and
    double-pay, so the route refuses before touching the keystore."""
    tc, keystore = client
    r = tc.post("/v1/wallets/w1/send", json=BODY)
    assert r.status_code == 400
    assert "Idempotency-Key" in r.json()["detail"]
    keystore.sign_and_submit_transaction.assert_not_called()


def test_send_nonce_unavailable_maps_to_503(client):
    """#4427: an unclassifiable nonce view is a retryable refusal, not a
    400 — the route answers 503 with Retry-After and the Idempotency-Key
    stays non-terminal so the caller can resend once the node recovers."""
    tc, keystore = client
    keystore.sign_and_submit_transaction.return_value = {
        "success": False,
        "error": "cannot classify pending nonces",
        "definite": True,
        "nonce_unavailable": True,
    }
    r1 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k7"})
    assert r1.status_code == 503
    assert r1.headers.get("retry-after") == "5"
    # Non-terminal: the same key may retry once the nonce view recovers.
    keystore.sign_and_submit_transaction.return_value = {
        "success": True,
        "tx_hash": "0xdeadbeef",
        "status": "pending",
        "sender": "0xsender",
        "recipient": "0xrecipient",
        "amount": 5,
        "fee": 36,
        "nonce": 1,
    }
    r2 = tc.post("/v1/wallets/w1/send", json=BODY, headers={"Idempotency-Key": "k7"})
    assert r2.status_code == 200
