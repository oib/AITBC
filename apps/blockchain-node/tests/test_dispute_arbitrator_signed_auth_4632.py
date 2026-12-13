"""AUDIT: arbitrator authorize/revoke used the legacy trusted-header auth (#4632).

``POST /rpc/disputes/arbitrators/{authorize,revoke}`` authenticated through
``get_authenticated_address`` — a bare ``X-Wallet-Address`` accepted only under
``TRUST_X_WALLET_ADDRESS=true`` (dev-only), while every other dispute write
moved to the #3052 wallet-signature proof. S55 leg 8 was unplayable on a
default sandbox. The routes now verify ``dispute_sign_data`` like their
siblings; the signer becomes ``owner_address`` and the contract still checks
it against the owner plus the separate ``owner_signature``.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from eth_keys import keys

import aitbc_chain.rpc.disputes as disputes
import aitbc_chain.rpc.utils as rpc_utils
import aitbc_chain.rpc.routers.disputes as disputes_router
from aitbc.blockchain.dispute_auth import new_dispute_proof_fields, sign_dispute_request

from aitbc_chain.chain_id import resolve_chain_id


def _keypair() -> tuple[str, str]:
    pk = keys.PrivateKey(secrets.token_bytes(32))
    return pk.public_key.to_checksum_address(), pk.to_hex()


ADDRESS, PRIVATE_KEY = _keypair()
OTHER_ADDRESS, OTHER_KEY = _keypair()
ARB = "0x" + "22" * 20


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(rpc_utils, "_nonce_db_path", lambda: tmp_path / "admin_nonces.db")
    app = FastAPI()
    app.include_router(disputes_router.router, prefix="/rpc")
    return TestClient(app, raise_server_exceptions=False)


def _signed(action: str, payload: dict[str, Any], *, address: str = ADDRESS, private_key: str = PRIVATE_KEY):
    proof = new_dispute_proof_fields()
    body = {
        **payload,
        "signature": sign_dispute_request(
            private_key,
            action=action,
            address=address,
            payload=payload,
            issued_at=int(proof["issued_at"]),
            nonce=str(proof["nonce"]),
            chain_id=resolve_chain_id(),
        ),
        **proof,
    }
    return {"X-Wallet-Address": address}, body


AUTHORIZE_PAYLOAD = {"arbitrator_address": ARB, "authorized": True, "owner_signature": "0xownersig"}
REVOKE_PAYLOAD = {"arbitrator_address": ARB, "owner_signature": "0xownersig"}


class TestLegacyHeaderAuthIsDead:
    """TRUST_X_WALLET_ADDRESS no longer opens the arbitrator grants."""

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            ("/rpc/disputes/arbitrators/authorize", AUTHORIZE_PAYLOAD),
            ("/rpc/disputes/arbitrators/revoke", REVOKE_PAYLOAD),
        ],
    )
    def test_trusted_header_without_signature_is_401(self, client, monkeypatch, path, payload):
        monkeypatch.setenv("TRUST_X_WALLET_ADDRESS", "true")
        resp = client.post(path, json=payload, headers={"X-Wallet-Address": ADDRESS})
        assert resp.status_code == 401
        assert "signature" in resp.json()["detail"].lower()

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            ("/rpc/disputes/arbitrators/authorize", AUTHORIZE_PAYLOAD),
            ("/rpc/disputes/arbitrators/revoke", REVOKE_PAYLOAD),
        ],
    )
    def test_no_credentials_is_401(self, client, path, payload):
        resp = client.post(path, json=payload)
        assert resp.status_code == 401
        assert "Authentication required" in resp.json()["detail"]


class TestSignedRequestAccepted:
    def test_authorize_reaches_service_as_owner(self, client, monkeypatch):
        seen: dict[str, Any] = {}

        def _fake(**kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return {"success": True, "status": "Authorized", "message": "ok"}

        monkeypatch.setattr(disputes.dispute_resolution_service, "authorize_arbitrator", _fake)
        headers, body = _signed("rpc/disputes/arbitrators/authorize", AUTHORIZE_PAYLOAD)
        resp = client.post("/rpc/disputes/arbitrators/authorize", json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        assert seen["owner_address"] == ADDRESS
        assert seen["arbitrator_address"] == ARB
        assert seen["owner_signature"] == "0xownersig"

    def test_revoke_reaches_service_as_owner(self, client, monkeypatch):
        seen: dict[str, Any] = {}

        def _fake(**kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return {"success": True, "status": "Revoked", "message": "ok"}

        monkeypatch.setattr(disputes.dispute_resolution_service, "revoke_arbitrator", _fake)
        headers, body = _signed("rpc/disputes/arbitrators/revoke", REVOKE_PAYLOAD)
        resp = client.post("/rpc/disputes/arbitrators/revoke", json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        assert seen["owner_address"] == ADDRESS
        assert seen["owner_signature"] == "0xownersig"

    def test_wrong_key_signature_is_403(self, client, monkeypatch):
        monkeypatch.setattr(
            disputes.dispute_resolution_service,
            "authorize_arbitrator",
            lambda **kw: {"success": True, "status": "Authorized", "message": "ok"},
        )
        headers, body = _signed(
            "rpc/disputes/arbitrators/authorize", AUTHORIZE_PAYLOAD, address=ADDRESS, private_key=OTHER_KEY
        )
        resp = client.post("/rpc/disputes/arbitrators/authorize", json=body, headers=headers)
        assert resp.status_code == 403

    def test_authorized_false_still_400_after_auth(self, client, monkeypatch):
        called: list[dict[str, Any]] = []
        monkeypatch.setattr(
            disputes.dispute_resolution_service,
            "authorize_arbitrator",
            lambda **kw: called.append(kw) or {"success": True},
        )
        payload = {"arbitrator_address": ARB, "authorized": False}
        headers, body = _signed("rpc/disputes/arbitrators/authorize", payload)
        resp = client.post("/rpc/disputes/arbitrators/authorize", json=body, headers=headers)
        assert resp.status_code == 400
        assert "revoke" in resp.json()["detail"]
        assert called == []
