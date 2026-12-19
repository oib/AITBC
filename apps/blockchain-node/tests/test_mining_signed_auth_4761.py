"""#4761 — ``/rpc/mining/*`` accept wallet-signed requests on hardened nodes.

``CLI-MINING-STATUS-UNTRUSTED-WALLET-HEADER-1``: the mining routes
authenticated on a bare ``X-Wallet-Address`` header trusted verbatim under
``TRUST_X_WALLET_ADDRESS=true`` — with the flag unset (the #3052 hardened
default) every ``aitbc mining`` command 401s. The routes now verify a
secp256k1 signature over ``aitbc.blockchain.mining_auth.mining_sign_data``:
POSTs carry ``signature``/``issued_at``/``nonce`` in the JSON body
(dispute-write style), the GETs carry them as
``X-Wallet-Signature``/``X-Wallet-Issued-At``/``X-Wallet-Nonce`` headers.
A request with no proof still falls through to the legacy
``get_authenticated_address`` path.

These tests pin the accept and reject sides at the HTTP layer. The
legacy-header fallback itself is not exercised here: ``TestClient``'s
peer is not loopback, so ``get_authenticated_address`` refuses the bare
header even with the trust flag on — which is exactly the hardened-node
behaviour this row fixes.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc_chain.base_models import MinerRegistry
from aitbc_chain.chain_id import resolve_chain_id
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import router as rpc_router
from aitbc_chain.rpc import utils as rpc_utils
from eth_keys import keys
from eth_utils import keccak
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc.blockchain.mining_auth import (
    ACTION_MINING_MINERS,
    ACTION_MINING_START,
    ACTION_MINING_STATUS,
    ACTION_MINING_STOP,
    new_mining_proof_fields,
    sign_mining_request,
)
from aitbc.crypto.signature_recovery import verify_signature


def _keypair() -> tuple[str, str]:
    """Return ``(checksummed_address, raw_private_key_hex)``."""
    pk = keys.PrivateKey(secrets.token_bytes(32))
    return pk.public_key.to_checksum_address(), pk.to_hex()


ADDRESS, PRIVATE_KEY = _keypair()
OTHER_ADDRESS, OTHER_KEY = _keypair()


@pytest.fixture
def client(monkeypatch, tmp_path):
    """Mining routes behind /rpc with an isolated nonce store + in-memory chain db."""
    monkeypatch.setattr(rpc_utils, "_nonce_db_path", lambda: tmp_path / "admin_nonces.db")
    # StaticPool + check_same_thread=False: the endpoint runs in a worker
    # thread, and a plain :memory: engine would hand it a different (empty)
    # database than the one create_all populated on this thread.
    engine = create_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    chain_metadata.create_all(engine)

    @contextmanager
    def scope(chain_id: str = ""):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(rpc_router, "session_scope", scope)

    app = FastAPI()
    app.include_router(rpc_router.router, prefix="/rpc")
    return TestClient(app, raise_server_exceptions=False), engine


def _proof(action: str, payload: dict[str, Any], *, address: str = ADDRESS, private_key: str = PRIVATE_KEY, **overrides: Any):
    """Build ``(headers, body_or_headers)`` pieces for one signed mining request."""
    chain_id = str(overrides.pop("chain_id", resolve_chain_id()))
    proof = new_mining_proof_fields()
    proof.update(overrides)
    signature = sign_mining_request(
        private_key,
        action=action,
        address=address,
        payload=payload,
        issued_at=int(proof["issued_at"]),
        nonce=str(proof["nonce"]),
        chain_id=chain_id,
    )
    return signature, proof


def _post(client: TestClient, path: str, action: str, payload: dict[str, Any], **kwargs: Any):
    signature, proof = _proof(action, payload, **kwargs)
    body = {**payload, "signature": signature, **proof}
    return client.post(path, json=body, headers={"X-Wallet-Address": kwargs.get("address", ADDRESS)})


def _get(client: TestClient, path: str, action: str, **kwargs: Any):
    signature, proof = _proof(action, {}, **kwargs)
    headers = {
        "X-Wallet-Address": kwargs.get("address", ADDRESS),
        "X-Wallet-Signature": signature,
        "X-Wallet-Issued-At": str(proof["issued_at"]),
        "X-Wallet-Nonce": str(proof["nonce"]),
    }
    return client.get(path, headers=headers)


def _seed_miner(engine, *, miner: str, enabled: bool = True, authorized_by: str | None = None) -> None:
    with Session(engine) as session:
        session.add(
            MinerRegistry(
                chain_id=resolve_chain_id(),
                miner_address=miner,
                threads=1,
                enabled=enabled,
                authorized_by=authorized_by or miner,
                started_at=datetime.now(UTC),
            )
        )
        session.commit()


START_PAYLOAD = {"miner_address": ADDRESS, "threads": 2, "enabled": True}
STOP_PAYLOAD = {"miner_address": ADDRESS}


class TestSignedPostAccepted:
    def test_start_with_valid_signature(self, client):
        tc, _engine = client
        resp = _post(tc, "/rpc/mining/start", ACTION_MINING_START, START_PAYLOAD)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "started"

    def test_stop_with_valid_signature(self, client):
        tc, engine = client
        _seed_miner(engine, miner=ADDRESS)
        resp = _post(tc, "/rpc/mining/stop", ACTION_MINING_STOP, STOP_PAYLOAD)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "stopped"


class TestSignedGetAccepted:
    def test_status_with_valid_signature(self, client):
        tc, _engine = client
        resp = _get(tc, "/rpc/mining/status", ACTION_MINING_STATUS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] in ("idle", "mining")

    def test_miners_with_valid_signature(self, client):
        tc, _engine = client
        resp = _get(tc, "/rpc/mining/miners", ACTION_MINING_MINERS)
        assert resp.status_code == 200, resp.text
        assert "miners" in resp.json()


class TestBareHeaderStillRejected:
    """No proof fields → legacy path → hardened node refuses the bare header."""

    @pytest.mark.parametrize(
        "method,path,payload",
        [
            ("post", "/rpc/mining/start", START_PAYLOAD),
            ("post", "/rpc/mining/stop", STOP_PAYLOAD),
            ("get", "/rpc/mining/status", None),
            ("get", "/rpc/mining/miners", None),
        ],
    )
    def test_header_without_signature_is_401(self, client, monkeypatch, method, path, payload):
        monkeypatch.setenv("TRUST_X_WALLET_ADDRESS", "true")
        tc, _engine = client
        headers = {"X-Wallet-Address": ADDRESS}
        if method == "post":
            resp = tc.post(path, json=payload, headers=headers)
        else:
            resp = tc.get(path, headers=headers)
        assert resp.status_code == 401

    def test_no_credentials_is_401(self, client):
        tc, _engine = client
        resp = tc.get("/rpc/mining/status")
        assert resp.status_code == 401


class TestBadProofRejected:
    def test_wrong_key_signature_is_403(self, client):
        tc, _engine = client
        resp = _post(
            tc,
            "/rpc/mining/start",
            ACTION_MINING_START,
            START_PAYLOAD,
            private_key=OTHER_KEY,
        )
        assert resp.status_code == 403

    def test_signature_for_other_address_is_403(self, client):
        """Signed by OTHER_KEY but claiming ADDRESS — recovery must match the claim."""
        tc, _engine = client
        resp = _post(
            tc,
            "/rpc/mining/start",
            ACTION_MINING_START,
            START_PAYLOAD,
            address=ADDRESS,
            private_key=OTHER_KEY,
        )
        assert resp.status_code == 403

    def test_payload_tampering_breaks_signature(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_START, START_PAYLOAD)
        tampered = {**START_PAYLOAD, "threads": 99}
        body = {**tampered, "signature": signature, **proof}
        resp = tc.post("/rpc/mining/start", json=body, headers={"X-Wallet-Address": ADDRESS})
        assert resp.status_code == 403

    def test_action_binding_blocks_cross_route_replay(self, client):
        """A proof minted for /status must not verify on /mining/miners."""
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Address": ADDRESS,
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        resp = tc.get("/rpc/mining/miners", headers=headers)
        assert resp.status_code == 403

    def test_nonce_replay_is_rejected(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Address": ADDRESS,
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        assert tc.get("/rpc/mining/status", headers=headers).status_code == 200
        resp = tc.get("/rpc/mining/status", headers=headers)
        assert resp.status_code == 403
        assert "nonce" in resp.json()["detail"].lower()

    def test_stale_issued_at_is_rejected(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {}, issued_at=int(time.time()) - 3600)
        headers = {
            "X-Wallet-Address": ADDRESS,
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        resp = tc.get("/rpc/mining/status", headers=headers)
        assert resp.status_code == 403

    def test_wrong_chain_id_in_signature_is_403(self, client):
        """#4885: domain separation — proof must target this node's chain_id."""
        tc, _engine = client
        resp = _post(
            tc,
            "/rpc/mining/start",
            ACTION_MINING_START,
            START_PAYLOAD,
            chain_id="wrong-chain-id",
        )
        assert resp.status_code == 403

    def test_malformed_address_with_proof_is_401(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Address": "not-an-address",
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        resp = tc.get("/rpc/mining/status", headers=headers)
        assert resp.status_code == 401

    def test_missing_wallet_header_with_proof_is_401(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        resp = tc.get("/rpc/mining/status", headers=headers)
        assert resp.status_code == 401


class TestSignedPayloadMatchesPostedFields:
    """The signature must cover exactly the business fields the client posts."""

    def test_signature_verifies_over_posted_payload(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_START, START_PAYLOAD)
        body = {**START_PAYLOAD, "signature": signature, **proof}
        resp = tc.post("/rpc/mining/start", json=body, headers={"X-Wallet-Address": ADDRESS})
        assert resp.status_code == 200, resp.text

        sign_data = {
            "action": ACTION_MINING_START,
            "address": ADDRESS,
            "payload": START_PAYLOAD,
            "issued_at": int(proof["issued_at"]),
            "nonce": str(proof["nonce"]),
            "chain_id": resolve_chain_id(),
        }
        msg = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
        assert verify_signature(keccak(msg), signature, ADDRESS)


class _LoopbackClientMiddleware:
    """Force ASGI scope client to loopback so TRUST_X_WALLET_ADDRESS can apply."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = ("127.0.0.1", 0)
        await self.app(scope, receive, send)


class TestConcurrentNonceAdmission:
    """#4885: threaded races on the same nonce admit exactly one request."""

    def test_concurrent_get_same_nonce_single_200(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Address": ADDRESS,
            "X-Wallet-Signature": signature,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        status_codes: list[int] = []
        lock = threading.Lock()

        def one_get() -> None:
            code = tc.get("/rpc/mining/status", headers=headers).status_code
            with lock:
                status_codes.append(code)

        threads = [threading.Thread(target=one_get) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert status_codes.count(200) == 1
        assert status_codes.count(403) == len(status_codes) - 1

    def test_concurrent_post_same_nonce_single_200(self, client):
        tc, _engine = client
        signature, proof = _proof(ACTION_MINING_START, START_PAYLOAD)
        body = {**START_PAYLOAD, "signature": signature, **proof}
        post_headers = {"X-Wallet-Address": ADDRESS}
        status_codes: list[int] = []
        lock = threading.Lock()

        def one_post() -> None:
            code = tc.post("/rpc/mining/start", json=body, headers=post_headers).status_code
            with lock:
                status_codes.append(code)

        threads = [threading.Thread(target=one_post) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert status_codes.count(200) == 1
        assert status_codes.count(403) == len(status_codes) - 1


class TestLegacyLoopbackTrustHeader:
    """#4885: TRUST_X_WALLET_ADDRESS from loopback without signed proof."""

    @pytest.fixture
    def loopback_client(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rpc_utils, "_nonce_db_path", lambda: tmp_path / "admin_nonces.db")
        engine = create_engine(
            "sqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        chain_metadata.create_all(engine)

        @contextmanager
        def scope(chain_id: str = ""):
            with Session(engine) as session:
                yield session

        monkeypatch.setattr(rpc_router, "session_scope", scope)

        app = FastAPI()
        app.include_router(rpc_router.router, prefix="/rpc")
        wrapped = _LoopbackClientMiddleware(app)
        return TestClient(wrapped, raise_server_exceptions=False), engine

    def test_bare_header_accepted_from_loopback_when_trust_enabled(self, loopback_client, monkeypatch):
        monkeypatch.setenv("TRUST_X_WALLET_ADDRESS", "true")
        tc, _engine = loopback_client
        resp = tc.get("/rpc/mining/status", headers={"X-Wallet-Address": ADDRESS})
        assert resp.status_code == 200, resp.text

    def test_partial_proof_does_not_downgrade_to_trusted_header(self, loopback_client, monkeypatch):
        """#4885: issued_at+nonce without a signature is a partial proof —
        the request must NOT fall back to the TRUST_X_WALLET legacy path
        even from loopback; ``_mining_caller_address`` rejects it 401."""
        monkeypatch.setenv("TRUST_X_WALLET_ADDRESS", "true")
        tc, _engine = loopback_client
        _signature, proof = _proof(ACTION_MINING_STATUS, {})
        headers = {
            "X-Wallet-Address": ADDRESS,
            "X-Wallet-Issued-At": str(proof["issued_at"]),
            "X-Wallet-Nonce": str(proof["nonce"]),
        }
        resp = tc.get("/rpc/mining/status", headers=headers)
        assert resp.status_code == 401
