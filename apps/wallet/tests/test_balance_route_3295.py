"""#3295 pins: GET /wallets/{id}/balance queries the key-derived address —
never caller-supplied metadata.address — and answers 502 (no balance
field) when the chain RPC fails, so an outage cannot read as 0 AIT.
"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wallet_app.api_rest import router
from wallet_app.deps import get_keystore, require_admin_api_key
from wallet_app.keystore.persistent_service import PersistentKeystoreService

from .conftest import TEST_PASSWORD


def _client(keystore: PersistentKeystoreService) -> TestClient:
    async def _admin() -> None:
        return None

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_keystore] = lambda: keystore
    app.dependency_overrides[require_admin_api_key] = _admin
    return TestClient(app, raise_server_exceptions=False)


class _Resp:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_balance_queries_derived_address_not_metadata(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """metadata.address is display-only: the RPC must be asked for the
    key's derived address, and a disagreement is flagged."""
    record = keystore.create_wallet("bea", TEST_PASSWORD, metadata={"address": "0x" + "99" * 20})
    queried: list[str] = []

    def fake_get(url, *args, **kwargs):
        queried.append(url)
        return _Resp(200, {"balance": 123, "chain_id": "test-chain"})

    monkeypatch.setattr(httpx, "get", fake_get)
    client = _client(keystore)

    resp = client.get("/wallets/bea/balance")

    assert resp.status_code == 200
    body = resp.json()
    assert len(queried) == 1
    assert record.public_key.lower() in queried[0].lower()
    assert ("0x" + "99" * 20).lower() not in queried[0].lower()
    assert body["balance"] == 123
    assert body["address"] == record.public_key
    assert body["metadata_address"] == "0x" + "99" * 20
    assert body["address_mismatch"] is True


def test_balance_matching_metadata_has_no_mismatch_flag(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = keystore.create_wallet("bea2", TEST_PASSWORD)
    # Point metadata.address at the same derived address in lowercase form.
    conn = sqlite3.connect(keystore.db_path)
    conn.execute(
        "UPDATE wallets SET metadata = ? WHERE wallet_id = ?",
        (json.dumps({"address": record.public_key.lower()}), "bea2"),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(httpx, "get", lambda url, *a, **k: _Resp(200, {"balance": 5}))
    client = _client(keystore)

    resp = client.get("/wallets/bea2/balance")

    assert resp.status_code == 200
    body = resp.json()
    assert body["balance"] == 5
    assert "address_mismatch" not in body
    assert body["metadata_address"] == record.public_key.lower()


def test_balance_rpc_connect_error_is_502_without_balance(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit's core4 repro: an RPC outage must not answer 200 balance=0."""
    keystore.create_wallet("bea3", TEST_PASSWORD)

    def explode(url, *args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", explode)
    client = _client(keystore)

    resp = client.get("/wallets/bea3/balance")

    assert resp.status_code == 502
    assert "balance" not in resp.json()
    assert resp.json()["detail"]["reason"] == "chain_rpc_unreachable"


def test_balance_rpc_error_status_is_502(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    keystore.create_wallet("bea4", TEST_PASSWORD)
    monkeypatch.setattr(httpx, "get", lambda url, *a, **k: _Resp(500))
    client = _client(keystore)

    resp = client.get("/wallets/bea4/balance")

    assert resp.status_code == 502
    assert "balance" not in resp.json()
    assert resp.json()["detail"]["reason"] == "chain_rpc_status"


def test_balance_uncreated_account_is_zero(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    """404/204 still means a genuine zero — the account was never created."""
    keystore.create_wallet("bea5", TEST_PASSWORD)
    monkeypatch.setattr(httpx, "get", lambda url, *a, **k: _Resp(404))
    client = _client(keystore)

    resp = client.get("/wallets/bea5/balance")

    assert resp.status_code == 200
    assert resp.json()["balance"] == 0
