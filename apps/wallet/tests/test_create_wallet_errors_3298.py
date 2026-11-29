"""#3298 pins: POST /v1/wallets error mapping and registration metadata.

Before the fix every ``ValueError`` from ``create_wallet`` surfaced as
``password_too_weak`` (including "wallet already exists" and bad key
material), out-of-range 32-byte keys and the concurrent-create
``IntegrityError`` escaped as 500s, and the REST surface persisted the
caller's ``metadata`` verbatim — dropping the keystore's chain-registration
outcome and honouring caller-supplied ``chain_registered``/``chain_balance``
claims. These pins hold the typed mapping, the 409 duplicate path, and the
authoritative ``record.metadata`` contract.
"""

from __future__ import annotations

import base64
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wallet_app.api_rest import router
from wallet_app.deps import get_keystore, get_ledger, require_admin_api_key
from wallet_app.keystore.persistent_service import (
    InvalidSecretKeyError,
    PasswordPolicyError,
    WalletExistsError,
)

from .conftest import TEST_PASSWORD


def _app(keystore) -> FastAPI:
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    app.dependency_overrides[get_keystore] = lambda: keystore
    app.dependency_overrides[get_ledger] = lambda: MagicMock()
    app.dependency_overrides[require_admin_api_key] = lambda: None
    return app


def _body(wallet_id: str, **overrides) -> dict:
    body = {
        "chain_id": "test-chain",
        "wallet_id": wallet_id,
        "password": TEST_PASSWORD,
        "metadata": {},
    }
    body.update(overrides)
    return body


class TestCreateWalletRouteErrors:
    def test_duplicate_wallet_id_is_409_not_password_error(self, keystore):
        tc = TestClient(_app(keystore))
        assert tc.post("/v1/wallets", json=_body("dup1")).status_code == 201
        resp = tc.post("/v1/wallets", json=_body("dup1"))
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["reason"] == "wallet_exists"
        assert "already exists" in detail["message"]

    def test_weak_password_is_400_password_reason(self, keystore):
        tc = TestClient(_app(keystore))
        resp = tc.post("/v1/wallets", json=_body("weak1", password="short"))
        assert resp.status_code == 400
        assert resp.json()["detail"]["reason"] == "password_too_weak"

    def test_wrong_length_secret_is_400_invalid_secret_key(self, keystore):
        tc = TestClient(_app(keystore))
        secret = base64.b64encode(b"\x01" * 31).decode()
        resp = tc.post("/v1/wallets", json=_body("badlen", secret_key=secret))
        assert resp.status_code == 400
        assert resp.json()["detail"]["reason"] == "invalid_secret_key"

    def test_out_of_range_secret_is_400_not_500(self, keystore):
        tc = TestClient(_app(keystore))
        # 32 zero bytes: below the curve order minimum — eth_keys
        # ValidationError must map to a client error, not a 500.
        secret = base64.b64encode(b"\x00" * 32).decode()
        resp = tc.post("/v1/wallets", json=_body("badkey", secret_key=secret))
        assert resp.status_code == 400
        assert resp.json()["detail"]["reason"] == "invalid_secret_key"

    def test_valid_secret_still_creates(self, keystore):
        tc = TestClient(_app(keystore))
        secret = base64.b64encode(b"\x01" + b"\x00" * 31).decode()
        resp = tc.post("/v1/wallets", json=_body("good1", secret_key=secret))
        assert resp.status_code == 201


class TestCreateWalletMetadata:
    def test_failed_registration_overrides_caller_claims(self, keystore):
        """conftest stubs registration to failure — caller-supplied
        chain_registered/chain_balance must not survive."""
        ledger = MagicMock()
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        app.dependency_overrides[get_keystore] = lambda: keystore
        app.dependency_overrides[get_ledger] = lambda: ledger
        app.dependency_overrides[require_admin_api_key] = lambda: None
        tc = TestClient(app)

        resp = tc.post(
            "/v1/wallets",
            json=_body(
                "meta1",
                metadata={
                    "chain_registered": "true",
                    "chain_status": "created",
                    "chain_balance": "999999",
                    "note": "keep-me",
                },
            ),
        )
        assert resp.status_code == 201
        meta = resp.json()["wallet"]["metadata"]
        assert meta["chain_registered"] == "false"
        assert meta["chain_status"] == "pending"
        assert "chain_balance" not in meta
        assert meta["note"] == "keep-me"
        assert meta["key_scheme"] == "secp256k1"

        # The ledger saw the same authoritative map, not the caller's.
        _, _, persisted = ledger.upsert_wallet.call_args.args
        assert persisted["chain_registered"] == "false"
        assert "chain_balance" not in persisted

    def test_successful_registration_persists_outcome(self, keystore, monkeypatch):
        monkeypatch.setattr(
            keystore,
            "_register_account_on_chain",
            lambda address: {
                "success": True,
                "created": True,
                "pending": False,
                "message": "ok",
                "balance": 42,
            },
        )
        ledger = MagicMock()
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        app.dependency_overrides[get_keystore] = lambda: keystore
        app.dependency_overrides[get_ledger] = lambda: ledger
        app.dependency_overrides[require_admin_api_key] = lambda: None
        tc = TestClient(app)

        resp = tc.post(
            "/v1/wallets",
            json=_body("meta2", metadata={"chain_registered": "false", "chain_balance": "1"}),
        )
        assert resp.status_code == 201
        meta = resp.json()["wallet"]["metadata"]
        assert meta["chain_registered"] == "true"
        assert meta["chain_status"] == "created"
        assert meta["chain_balance"] == "42"
        _, _, persisted = ledger.upsert_wallet.call_args.args
        assert persisted["chain_registered"] == "true"


class TestCreateWalletServiceErrors:
    """Service-level pins for the typed errors the route maps."""

    def test_duplicate_via_insert_race_is_wallet_exists(self, keystore, monkeypatch):
        keystore.create_wallet("race1", TEST_PASSWORD)
        # Simulate losing the pre-check race: the row exists but the
        # unlocked read reports absent, so the INSERT hits the PK.
        monkeypatch.setattr(keystore, "_get_wallet_unlocked", lambda wallet_id: None)
        with pytest.raises(WalletExistsError):
            keystore.create_wallet("race1", TEST_PASSWORD)

    def test_weak_password_raises_policy_error(self, keystore):
        with pytest.raises(PasswordPolicyError):
            keystore.create_wallet("pw1", "weak")

    def test_short_secret_raises_invalid_key(self, keystore):
        with pytest.raises(InvalidSecretKeyError):
            keystore.create_wallet("key1", TEST_PASSWORD, secret=b"\x01" * 31)

    @pytest.mark.parametrize("blob", [b"\x00" * 32, b"\xff" * 32])
    def test_out_of_range_secret_raises_invalid_key(self, keystore, blob):
        with pytest.raises(InvalidSecretKeyError):
            keystore.create_wallet("key2", TEST_PASSWORD, secret=blob)

    def test_existing_wallet_raises_exists(self, keystore):
        keystore.create_wallet("dup2", TEST_PASSWORD)
        with pytest.raises(WalletExistsError):
            keystore.create_wallet("dup2", TEST_PASSWORD)
