"""#3299 pins: JSON-RPC wallet methods get REST input bounds + rate limits.

Before the fix ``wallet_id`` was taken raw from params — a dict or a 100 kB
string became a wallet id, and a dict reached ``ledger.record_event`` as a
sqlite bind (500). The Argon2id unlock/sign/create paths also had only the
global 100/min middleware while REST gave them 50/min per route. These pins
hold the ``_bounded_str`` wallet_id contract and the per-method budgets.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.rate_limiting import reset_rate_limit
from wallet_app.settings import settings

_KEY = "wallet-rpc-3299-pin-key-0123456789abcdef"


@pytest.fixture
def rpc_client(monkeypatch):
    from wallet_app.api_jsonrpc import router as rpc_router
    from wallet_app.deps import get_keystore, get_ledger, get_receipt_service

    monkeypatch.setattr(settings, "auth_enabled", True, raising=False)
    monkeypatch.setattr(settings, "api_key", _KEY, raising=False)

    keystore = MagicMock()
    keystore.unlock_wallet.return_value = bytearray(b"\x01" * 32)
    keystore.sign_message.return_value = b"\x02" * 65
    record = MagicMock()
    record.wallet_id = "w1"
    record.public_key = "0xabc"
    record.metadata = {}
    keystore.create_wallet.return_value = record
    ledger = MagicMock()

    app = FastAPI()
    app.include_router(rpc_router, prefix="/v1")
    app.dependency_overrides[get_keystore] = lambda: keystore
    app.dependency_overrides[get_ledger] = lambda: ledger
    app.dependency_overrides[get_receipt_service] = lambda: MagicMock()

    # The per-method limiters are process-wide singletons keyed on the
    # TestClient peer — reset before and after so a hammered bucket cannot
    # leak into other test files.
    reset_rate_limit("testclient")
    yield TestClient(app), keystore, ledger
    reset_rate_limit("testclient")


def _post(client: TestClient, method: str, params: dict | None = None, request_id: int = 1):
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return client.post("/v1/rpc", json=payload, headers={"X-API-Key": _KEY})


class TestWalletIdBounds:
    @pytest.mark.parametrize("bad_id", [{"a": 1}, ["x"], "x" * 100_000, 12345])
    def test_unlock_rejects_unbounded_wallet_id(self, rpc_client, bad_id):
        client, keystore, ledger = rpc_client
        resp = _post(client, "wallet.unlock", {"wallet_id": bad_id, "password": "pw"})
        assert resp.status_code == 200
        assert resp.json()["error"]["code"] == -32602
        keystore.unlock_wallet.assert_not_called()
        ledger.record_event.assert_not_called()

    @pytest.mark.parametrize("bad_id", [{"a": 1}, "x" * 100_000])
    def test_sign_rejects_unbounded_wallet_id(self, rpc_client, bad_id):
        client, keystore, _ = rpc_client
        import base64

        resp = _post(
            client,
            "wallet.sign",
            {"wallet_id": bad_id, "password": "pw", "message": base64.b64encode(b"hi").decode()},
        )
        assert resp.status_code == 200
        assert resp.json()["error"]["code"] == -32602
        keystore.sign_message.assert_not_called()

    def test_create_rejects_dict_wallet_id(self, rpc_client):
        client, keystore, _ = rpc_client
        resp = _post(client, "wallet.create", {"wallet_id": {"a": 1}, "password": "pw"})
        assert resp.status_code == 200
        assert resp.json()["error"]["code"] == -32602
        keystore.create_wallet.assert_not_called()

    def test_valid_wallet_id_still_works(self, rpc_client):
        client, keystore, _ = rpc_client
        resp = _post(client, "wallet.unlock", {"wallet_id": "w1", "password": "pw"})
        assert resp.status_code == 200
        assert resp.json()["result"]["unlocked"] is True
        keystore.unlock_wallet.assert_called_once_with("w1", "pw")


class TestPerMethodRateLimits:
    def _unlock(self, client: TestClient):
        return _post(client, "wallet.unlock", {"wallet_id": "w1", "password": "pw"})

    def test_unlock_budget_exhausts_at_51(self, rpc_client):
        client, _, _ = rpc_client
        for i in range(50):
            assert self._unlock(client).status_code == 200, f"request {i + 1} should pass"
        resp = self._unlock(client)
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "60"

    def test_budget_checked_before_param_validation(self, rpc_client):
        client, _, _ = rpc_client
        for _ in range(50):
            self._unlock(client)
        # Malformed params must not bypass the exhausted budget.
        resp = _post(client, "wallet.unlock", ["not", "a", "dict"])
        assert resp.status_code == 429

    def test_buckets_are_per_method(self, rpc_client):
        client, _, _ = rpc_client
        for _ in range(50):
            self._unlock(client)
        assert self._unlock(client).status_code == 429
        # wallet.sign has its own 50/min bucket — unaffected by unlock's.
        import base64

        resp = _post(
            client,
            "wallet.sign",
            {"wallet_id": "w1", "password": "pw", "message": base64.b64encode(b"hi").decode()},
        )
        assert resp.status_code == 200
        assert "signature" in resp.json()["result"]

    def test_unknown_method_not_rate_limited(self, rpc_client):
        client, _, _ = rpc_client
        for _ in range(60):
            resp = _post(client, "no.such.method")
        assert resp.status_code == 200
        assert resp.json()["error"]["code"] == -32601
