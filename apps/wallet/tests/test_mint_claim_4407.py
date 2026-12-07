"""#4407 pins — the deposit mint claim (verified → 'minting' CAS).

Two concurrent ``mint-ait`` runs (or one racing the wallet auto-mint)
both saw 'verified', both passed the chain dedup scan before either
submitted, and both signed — a double payment. The claim is the
single-writer gate: exactly one lane wins ``verified → 'minting'``
before signing; a fresh claim loses with 409, a stale one (claimant
died pre-submit) is re-claimable, and the verified-mint drain keeps
settling claimed rows that did submit.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wallet_app.bridge import bridge_db
from wallet_app.bridge.bridge_db import (
    claim_deposit_mint,
    get_deposit_by_id,
    get_verified_mint_rows,
    init_db,
    insert_deposit,
    sum_pending_mint_ait,
    update_deposit_status,
)
from wallet_app.bridge.bridge_routes import exchange_router
from wallet_app.settings import settings

_TEST_KEY = "mint-claim-test-key"
_TX_HASH = "0x" + "ef" * 32
_STALE = "2000-01-01T00:00:00+00:00"
_CLAIM_TTL_SECONDS = 900.0


def _stale_before() -> str:
    """The route's stale cutoff: claims older than the TTL re-claim."""
    return (datetime.now(UTC) - timedelta(seconds=_CLAIM_TTL_SECONDS)).isoformat()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(path))
    init_db()
    return path


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(settings, "api_key", _TEST_KEY, raising=False)
    monkeypatch.setattr(settings, "auth_enabled", True, raising=False)
    app = FastAPI()
    app.include_router(exchange_router)
    return TestClient(app)


_deposit_seq = 0


def _deposit(status: str = "verified") -> str:
    global _deposit_seq
    _deposit_seq += 1
    deposit_id = insert_deposit(f"0xeth{_deposit_seq}", "0xfrom", Decimal("0.1"), Decimal("100"), recipient="0x" + "c" * 40)
    if status != "pending":
        assert update_deposit_status(deposit_id, status)
    return deposit_id


def _backdate_claim(db_path: Path, deposit_id: str) -> None:
    """Age the row's verified_at (the claim timestamp) past any TTL."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE eth_deposits SET verified_at = ? WHERE id = ?", (_STALE, deposit_id))
        conn.commit()
    finally:
        conn.close()


def _headers() -> dict[str, str]:
    return {"X-Api-Key": _TEST_KEY}


# --- claim_deposit_mint CAS semantics ------------------------------------


def test_claim_verified_to_minting(db):
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    row = get_deposit_by_id(deposit_id)
    assert row["status"] == "minting"
    # verified_at doubles as the claim timestamp.
    assert row["verified_at"] is not None


def test_fresh_minting_claim_refuses_second_lane(db):
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    # A second lane — even one asking for stale re-claim — loses while the
    # claim is fresh (verified_at is now, far newer than the cutoff).
    assert not claim_deposit_mint(deposit_id, stale_before=_stale_before())
    assert get_deposit_by_id(deposit_id)["status"] == "minting"


def test_stale_minting_claim_is_reclaimable(db):
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    _backdate_claim(db, deposit_id)
    assert claim_deposit_mint(deposit_id, stale_before=_stale_before())
    # The re-claim restamps verified_at — the row is fresh again.
    assert get_deposit_by_id(deposit_id)["verified_at"] != _STALE


def test_strict_claim_never_reclaims_minting(db):
    """The auto-mint lane passes no stale_before: a 'minting' row may hold
    its own in-flight TRANSFER — re-claiming would mint twice."""
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    _backdate_claim(db, deposit_id)
    assert not claim_deposit_mint(deposit_id)


def test_claim_refuses_non_mintable_statuses(db):
    for status in ("pending", "completed", "failed"):
        deposit_id = _deposit(status)
        assert not claim_deposit_mint(deposit_id, stale_before=_stale_before())
        assert get_deposit_by_id(deposit_id)["status"] == status


# --- route surface --------------------------------------------------------


def test_mint_claim_route_claims_verified(client):
    deposit_id = _deposit("verified")
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/mint-claim", headers=_headers())
    assert resp.status_code == 200
    assert resp.json()["status"] == "minting"
    assert get_deposit_by_id(deposit_id)["status"] == "minting"


def test_mint_claim_route_second_claim_409(client):
    deposit_id = _deposit("verified")
    assert client.post(f"/v1/exchange/deposits/{deposit_id}/mint-claim", headers=_headers()).status_code == 200
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/mint-claim", headers=_headers())
    assert resp.status_code == 409


def test_mint_claim_route_rejects_pending(client):
    deposit_id = _deposit("pending")
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/mint-claim", headers=_headers())
    assert resp.status_code == 400


def test_mint_claim_route_requires_admin(client):
    deposit_id = _deposit("verified")
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/mint-claim")
    assert resp.status_code in (401, 403)
    assert get_deposit_by_id(deposit_id)["status"] == "verified"


def test_tx_hash_and_complete_accept_minting(client):
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/tx-hash", headers=_headers(), json={"tx_hash": _TX_HASH})
    assert resp.status_code == 200
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/complete", headers=_headers(), json={"tx_hash": _TX_HASH})
    assert resp.status_code == 200
    row = get_deposit_by_id(deposit_id)
    assert row["status"] == "completed"
    assert row["ait_tx_hash"] == _TX_HASH


def test_complete_is_idempotent_on_completed(client):
    """The verified-mint drain can settle a claimed row before the
    claimant's own /complete lands — the second complete is a no-op."""
    deposit_id = _deposit("verified")
    assert update_deposit_status(deposit_id, "completed", expected_statuses={"verified"})
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/complete", headers=_headers())
    assert resp.status_code == 200
    assert resp.json()["success"] is True


# --- drain + cap vocabulary ----------------------------------------------


def test_verified_mint_drain_lists_minting_rows(db):
    deposit_id = _deposit("verified")
    assert claim_deposit_mint(deposit_id)
    rows = get_verified_mint_rows()
    assert [r["id"] for r in rows] == [deposit_id]
    assert rows[0]["status"] == "minting"


def test_sum_pending_mint_ait_counts_minting(db):
    deposit_id = _deposit("verified")
    assert sum_pending_mint_ait("other") == Decimal("100")
    assert claim_deposit_mint(deposit_id)
    # Still committed — a claimed row is paid-or-paying.
    assert sum_pending_mint_ait("other") == Decimal("100")


# --- auto-mint lane participation -----------------------------------------


class _Resp:
    def __init__(self, data, status_code: int = 200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _SpyClient:
    calls: list[str] = []

    @staticmethod
    async def get(url, **kwargs):
        _SpyClient.calls.append("get")
        if "/rpc/account/" in url:
            return _Resp({"nonce": 0, "balance": 10**30})
        if url.endswith("/mempool") or "/mempool" in url:
            return _Resp({"transactions": []})
        if "/rpc/transactions" in url:
            return _Resp([])
        if "/rpc/transaction/" in url:
            return _Resp({}, status_code=404)
        return _Resp({})


class _PostClient:
    """httpx.AsyncClient fake — _submit_transfer's only POST."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        return _Resp({"transaction_hash": _TX_HASH})


def _arm_auto_mint(monkeypatch, deposit_id: str, recipient: str):
    from wallet_app.bridge import bridge_monitor as bm

    monkeypatch.setattr(bm, "SharedHttpClient", _SpyClient)
    monkeypatch.setattr(bm, "GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setattr(bm, "GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setattr(bm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(bm.httpx, "AsyncClient", _PostClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    _SpyClient.calls = []
    return bm


@pytest.mark.asyncio
async def test_auto_mint_aborts_when_claim_lost(db, monkeypatch):
    """A lane that already holds 'minting' (e.g. a CLI mint-ait that
    claimed between this lane's verify CAS and its claim) must stop the
    auto-mint BEFORE the account view — else both sign and pay twice."""
    recipient = "0x" + "d" * 40
    deposit_id = insert_deposit("0xeth1", "0xfrom", Decimal("1"), Decimal("100"), recipient=recipient)

    bm = _arm_auto_mint(monkeypatch, deposit_id, recipient)
    monkeypatch.setattr(bm, "claim_deposit_mint", lambda *a, **k: False)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    # Verify CAS landed, claim lost → abort before any chain call.
    assert _SpyClient.calls == []
    assert get_deposit_by_id(deposit_id)["status"] == "verified"


@pytest.mark.asyncio
async def test_auto_mint_claims_and_stays_minting_until_seal(db, monkeypatch):
    """Post-submit the row sits 'minting' with its hash recorded — the
    drain (not 'verified') owns seal settlement now."""
    recipient = "0x" + "d" * 40
    deposit_id = insert_deposit("0xeth1", "0xfrom", Decimal("1"), Decimal("100"), recipient=recipient)

    bm = _arm_auto_mint(monkeypatch, deposit_id, recipient)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = get_deposit_by_id(deposit_id)
    assert row["status"] == "minting"
    assert row["ait_tx_hash"] == _TX_HASH
