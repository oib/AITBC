"""#3400 pins — execute-claim race double-pay.

``/execute`` used to release its own claim while a payout was being signed
or sitting in the mempool: bare claims were released unchecked, the
mempool scan could not see a real node entry (flat content, no tx_hash),
and neither CAS checked its rowcount — so the same approved request could
pay twice, outside every budget.

Fixes pinned here:

- a LIVE claim (younger than EXECUTION_CLAIM_LIVE_SECONDS, or undated) is
  never released — bare or nonce-marked — the retry just 409s;
- a STALE claim with nothing on-chain is released as before;
- real ``/rpc/mempool`` entries (flat body, no ``tx_hash``) are seen via
  the recomputed canonical hash;
- the claim's ``:tx=`` hash gets a direct ``GET /rpc/transaction/{hash}``
  probe that sees sealed rows AND pooled entries;
- ``_prepare_attempt`` aborts with 409 BEFORE submit when its nonce CAS
  updates 0 rows (claim taken over);
- the settle CAS checks rowcount and only audits a row that holds our hash.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from agent_app.routers import coin_requests

from .conftest import (
    API_KEY,
    FakeTransactionService,
    PAYOUT,
    TX_HASH,
    _FakeSession,
    store_request,
    stored_request,
)

APPROVED = {"id": "req-3400", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}
GENESIS = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"  # FakeTransactionService.genesis_address
NONCE = 7


def _claim(age_seconds: float, nonce: int | None = NONCE, attempt_hash: str | None = "0x" + "ab" * 32) -> str:
    stamped = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    claim = f"{coin_requests.EXECUTION_CLAIM_PREFIX}{stamped}"
    if nonce is not None:
        claim += f":nonce={nonce}"
        if attempt_hash:
            claim += f":tx={attempt_hash}"
    return claim


def _seed_claimed(claim: str) -> None:
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == APPROVED["id"]).first()
        assert row is not None
        row.transaction_hash = claim


def _mempool_entry(**overrides) -> dict:
    """A REAL /rpc/mempool entry: the admitted tx body itself — flat fields,
    no content wrapper, no tx_hash."""
    entry = {
        "from": GENESIS,
        "to": APPROVED["wallet_address"],
        "amount": PAYOUT,
        "fee": 10,
        "nonce": NONCE,
        "type": "TRANSFER",
        "signature": "0xsig",
        "chain_id": "test-chain",
    }
    entry.update(overrides)
    return entry


def _node_hash(entry: dict) -> str:
    canonical = json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()
    return f"0x{hashlib.sha256(canonical).hexdigest()}"


class _EmptyChainClient:
    """Node that definitively has nothing: direct lookup 404s, scans empty."""

    def __init__(self, *_a, **_k) -> None:
        self.session = _FakeSession()

    def _build_url(self, endpoint: str) -> str:
        return endpoint

    def get_json(self, path, params=None):
        return {"transactions": []} if path == "/rpc/mempool" else []


class _Resp:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):  # noqa: ANN201
        return self._payload


class _SessionGet:
    """session.get stand-in returning a scripted response."""

    def __init__(self, resp: _Resp) -> None:
        self._resp = resp

    def get(self, _url: str, timeout: float | None = None, **_kwargs):  # noqa: ANN202
        return self._resp


@pytest.fixture
def claimed_env(bare_client, monkeypatch):
    """Approved request in the DB; the chain client is patched per test."""
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    return bare_client


# --- live claims are never released -------------------------------------------


def test_live_bare_claim_is_never_released(claimed_env):
    """A bare claim younger than the live window may belong to a signer
    mid-flight — recovery must keep it, not release into a second pay."""
    claim = _claim(age_seconds=5, nonce=None)
    _seed_claimed(claim)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


def test_live_nonce_claim_with_empty_chain_is_kept(claimed_env, monkeypatch):
    """Fresh nonce claim + empty chain: the first POST may still be in
    flight — keep the claim; the retry 409s instead of double-paying."""
    claim = _claim(age_seconds=5)
    _seed_claimed(claim)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _EmptyChainClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


def test_undated_claim_is_treated_as_live(claimed_env, monkeypatch):
    """A claim whose timestamp cannot be parsed is never auto-released."""
    claim = f"{coin_requests.EXECUTION_CLAIM_PREFIX}not-a-date:nonce={NONCE}"
    _seed_claimed(claim)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _EmptyChainClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


# --- stale claims release as before -------------------------------------------


def test_stale_bare_claim_releases(claimed_env, monkeypatch):
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60, nonce=None)
    _seed_claimed(claim)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _EmptyChainClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash is None


def test_stale_nonce_claim_with_empty_chain_releases(claimed_env, monkeypatch):
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)
    _seed_claimed(claim)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _EmptyChainClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash is None


# --- the mempool scan sees real node entries -----------------------------------


def test_hashless_mempool_entry_is_recovered(claimed_env, monkeypatch):
    """Real /rpc/mempool entries are the flat tx body with NO tx_hash — the
    old scan matched the nonce leg then returned None, releasing a live
    payout. Now the canonical hash is recomputed and finalized."""
    claim = _claim(age_seconds=10)
    _seed_claimed(claim)
    entry = _mempool_entry()
    expected_hash = _node_hash(entry)

    class _PoolClient(_EmptyChainClient):
        def get_json(self, path, params=None):
            if path == "/rpc/mempool":
                return {"success": True, "transactions": [entry]}
            return []

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _PoolClient, raising=False)
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found == expected_hash
    assert stored_request(APPROVED["id"]).transaction_hash == expected_hash


def test_hashless_mempool_foreign_amount_not_adopted(claimed_env, monkeypatch):
    """Same nonce/sender/recipient but a different amount is NOT our payout —
    while the claim is live it is kept (never finalized to the foreign tx,
    never released into a second payment)."""
    claim = _claim(age_seconds=10)
    _seed_claimed(claim)
    entry = _mempool_entry(amount=PAYOUT * 10)

    class _PoolClient(_EmptyChainClient):
        def get_json(self, path, params=None):
            if path == "/rpc/mempool":
                return {"success": True, "transactions": [entry]}
            return []

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _PoolClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


def test_sealed_entry_without_hash_is_kept_not_released(claimed_env, monkeypatch):
    """A sealed match that carries no tx_hash must keep the claim — hashing
    the row wrapper would produce a phantom hash."""
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)
    _seed_claimed(claim)
    sealed = [
        {"sender": GENESIS, "recipient": APPROVED["wallet_address"], "nonce": NONCE, "value": PAYOUT, "type": "TRANSFER"}
    ]

    class _SealedClient(_EmptyChainClient):
        def get_json(self, path, params=None):
            return sealed if path == "/rpc/transactions" else {"transactions": []}

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _SealedClient, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


# --- direct tx lookup ----------------------------------------------------------


def _lookup_client(payload: dict, status_code: int = 200):
    client = _EmptyChainClient()
    client.session = _SessionGet(_Resp(status_code, payload))
    return client


def test_direct_lookup_finds_pending_payout(claimed_env, monkeypatch):
    """GET /rpc/transaction/{attempt_hash} sees a pooled entry the bulk page
    missed — the claim finalizes to the hash the node reported."""
    attempt_hash = "0x" + "cd" * 32
    claim = _claim(age_seconds=10, attempt_hash=attempt_hash)
    _seed_claimed(claim)
    client = _lookup_client(
        {
            "tx_hash": attempt_hash,
            "state": "pending",
            "from": GENESIS,
            "to": APPROVED["wallet_address"],
            "amount": PAYOUT,
            "type": "TRANSFER",
        }
    )
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", lambda *a, **k: client, raising=False)
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found == attempt_hash
    assert stored_request(APPROVED["id"]).transaction_hash == attempt_hash


def test_direct_lookup_404_falls_through_to_scans(claimed_env, monkeypatch):
    """A definitive 404 on the attempt hash is not a keep — the bulk scans
    still run and a stale claim releases normally."""
    attempt_hash = "0x" + "cd" * 32
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60, attempt_hash=attempt_hash)
    _seed_claimed(claim)
    client = _lookup_client({}, status_code=404)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", lambda *a, **k: client, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash is None


def test_direct_lookup_wrong_recipient_keeps_claim(claimed_env, monkeypatch):
    attempt_hash = "0x" + "cd" * 32
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60, attempt_hash=attempt_hash)
    _seed_claimed(claim)
    client = _lookup_client(
        {"tx_hash": attempt_hash, "from": GENESIS, "to": "0x" + "99" * 20, "amount": PAYOUT, "type": "TRANSFER"}
    )
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", lambda *a, **k: client, raising=False)
    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim


# --- CAS rowcount aborts -------------------------------------------------------


def test_prepare_attempt_aborts_before_submit(coin_request_env):
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    # Row holds transaction_hash=None; the claim we hand _prepare_attempt is
    # one this call never wrote, so the nonce CAS matches 0 rows.
    with pytest.raises(HTTPException) as exc:
        coin_requests._prepare_attempt(
            FakeTransactionService(), APPROVED["id"], "claiming:stale-marker", PAYOUT, APPROVED["wallet_address"]
        )
    assert exc.value.status_code == 409
    # The row is untouched — nothing claimed, nothing submitted.
    assert stored_request(APPROVED["id"]).transaction_hash is None


def test_execute_end_to_end_still_pays_once(bare_client, coin_request_env):
    """Happy-path regression: a normal execute claims, signs, submits, settles."""
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    body = {
        "request_id": APPROVED["id"],
        "sender": "agent-under-test",
        "amount": PAYOUT,
        "wallet_address": APPROVED["wallet_address"],
        "approved_by": "cli",
    }
    response = bare_client.post("/api/v1/agent/coin-requests/execute", json=body, headers={"x-api-key": API_KEY})
    assert response.status_code == 200
    assert response.json()["tx_hash"] == TX_HASH
    assert stored_request(APPROVED["id"]).transaction_hash == TX_HASH
