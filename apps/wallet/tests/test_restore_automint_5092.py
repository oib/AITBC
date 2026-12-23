"""#5092 case-6 pins — the auto-mint restore scan gate.

A ledger restored from backup loses the deposit rows of the gap window;
the rescan re-inserts each deposit under a NEW local rowid and the mint
fires again — payload.deposit_id (the local rowid) can never match the
original timeline's mint. The chain-anchored evidence is the deposit's
ETH tx hash, carried forward in new mints as payload.deposit_ref and
scanned before anything is signed: a sealed carrier is adopted as
completed (never re-minted), a mempool-pending carrier is adopted as
'verified' for the seal drain, and any scan inconclusiveness fails
closed — a wrong absence verdict here is a double mint.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

GENESIS = "0x" + "b" * 40
ETH_TX = "0x" + "aa" * 32


class _Resp:
    def __init__(self, data, status_code: int = 200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _ChainClient:
    """SharedHttpClient fake routing by URL with scripted chain state."""

    account: dict = {"nonce": 0, "balance": 10**30}
    mempool_txs: list = []
    sealed_txs: list = []
    sealed_error: Exception | None = None
    mempool_error: Exception | None = None
    sealed_raw: object = "use-list"

    @staticmethod
    async def get(url, **kwargs):
        if "/rpc/account/" in url:
            return _Resp(dict(_ChainClient.account))
        if "/rpc/mempool" in url:
            if _ChainClient.mempool_error is not None:
                raise _ChainClient.mempool_error
            return _Resp({"transactions": list(_ChainClient.mempool_txs)})
        if "/rpc/transactions" in url:
            if _ChainClient.sealed_error is not None:
                raise _ChainClient.sealed_error
            if _ChainClient.sealed_raw != "use-list":
                return _Resp(_ChainClient.sealed_raw)
            return _Resp(list(_ChainClient.sealed_txs))
        return _Resp({})


@pytest.fixture(autouse=True)
def _reset_chain_client():
    _ChainClient.account = {"nonce": 0, "balance": 10**30}
    _ChainClient.mempool_txs = []
    _ChainClient.sealed_txs = []
    _ChainClient.sealed_error = None
    _ChainClient.mempool_error = None
    _ChainClient.sealed_raw = "use-list"


class _RecordingPostClient:
    """httpx.AsyncClient fake recording every submitted tx_payload."""

    posted: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        type(self).posted.append(kwargs.get("json") or {})
        return _Resp({"transaction_hash": "0x" + "ff" * 32})


@pytest.fixture(autouse=True)
def _reset_posted():
    _RecordingPostClient.posted = []


def _arm(monkeypatch, tmp_path: Path):
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_monitor as bm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    recipient = "0x" + "d" * 40
    deposit_id = bridge_db.insert_deposit(ETH_TX, "0xfrom", Decimal("1"), Decimal("100"), recipient=recipient)

    monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
    monkeypatch.setattr(bm, "GENESIS_WALLET_ADDRESS", GENESIS)
    monkeypatch.setattr(bm, "GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setattr(bm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(bm.httpx, "AsyncClient", _RecordingPostClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    return bm, bridge_db, deposit_id, recipient


def _mint_tx(sender: str, tx_hash: str, ref: str | None, deposit_id: str | None = None) -> dict:
    payload: dict = {"amount": 100 * 10**9}
    if deposit_id is not None:
        payload["deposit_id"] = deposit_id
    if ref is not None:
        payload["deposit_ref"] = ref
    return {"tx_hash": tx_hash, "from": sender, "payload": payload, "type": "TRANSFER"}


@pytest.mark.asyncio
async def test_p1_sealed_prior_mint_adopted_never_reminted(tmp_path: Path, monkeypatch):
    """P1 — the core restore pin: a sealed TRANSFER already carries this
    deposit's ref → adopted completed, zero new submits."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_txs = [_mint_tx(GENESIS, "0x" + "11" * 32, ETH_TX)]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "completed"
    assert row["ait_tx_hash"] == "0x" + "11" * 32
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p2_pending_prior_mint_adopted_for_drain(tmp_path: Path, monkeypatch):
    """P2 — a mempool-pending carrier is in flight: adopt as 'verified'
    with the hash recorded so the seal drain settles it — never re-mint."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.mempool_txs = [_mint_tx(GENESIS, "0x" + "22" * 32, ETH_TX)]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    # the claim leaves the row 'minting' — exactly the seal drain's input
    # vocabulary (get_verified_mint_rows serves verified+minting): the
    # drain settles the adopted hash like one of this lane's own submits.
    assert row["status"] == "minting"
    assert row["ait_tx_hash"] == "0x" + "22" * 32
    assert deposit_id in {r["id"] for r in bridge_db.get_verified_mint_rows()}
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p3_scan_probe_failure_fails_closed(tmp_path: Path, monkeypatch):
    """P3 — the sealed scan probe failing means absence is unproven:
    re-pend, sign nothing."""
    import httpx

    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_error = httpx.ConnectError("rpc down")

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "pending"
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p4_truncated_sealed_listing_fails_closed(tmp_path: Path, monkeypatch):
    """P4 — a sealed listing exactly at the scan limit cannot prove
    absence beyond the window."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_txs = [_mint_tx(GENESIS, f"0x{i:064x}", "0xother") for i in range(bm._PRIOR_MINT_SCAN_LIMIT)]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "pending"
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p5_clean_chain_mints_and_binds_ref(tmp_path: Path, monkeypatch):
    """P5 control — a legitimately clean chain mints normally, and the
    new mint's payload binds deposit_ref so the NEXT restore can scan."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    assert len(_RecordingPostClient.posted) == 1
    payload = _RecordingPostClient.posted[0]["payload"]
    assert payload["deposit_ref"] == ETH_TX
    assert payload["deposit_id"] == deposit_id


@pytest.mark.asyncio
async def test_p6_foreign_sender_carrier_not_adopted(tmp_path: Path, monkeypatch):
    """P6 — a deposit_ref carrier from a DIFFERENT sender is not this
    account's mint: the client-side sender re-check refuses the adoption
    even when the node widened the server filter."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    foreign = "0x" + "e" * 40
    _ChainClient.sealed_txs = [_mint_tx(foreign, "0x" + "33" * 32, ETH_TX)]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    assert len(_RecordingPostClient.posted) == 1
    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] != "completed"


@pytest.mark.asyncio
async def test_p7_legacy_deposit_id_only_mint_not_adopted(tmp_path: Path, monkeypatch):
    """P7 — the documented legacy gap: pre-upgrade mints carry only the
    local deposit_id, which a restored row can never safely match (the
    rowid may even belong to a different deposit now). The scan does not
    adopt it."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_txs = [_mint_tx(GENESIS, "0x" + "44" * 32, None, deposit_id=deposit_id)]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    assert len(_RecordingPostClient.posted) == 1


@pytest.mark.asyncio
async def test_p8_malformed_sealed_body_fails_closed(tmp_path: Path, monkeypatch):
    """P8 — a malformed scan body (dict, not list) is an inconclusive
    scan, never a clean one."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_raw = {"nonce": 0}

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "pending"
    assert _RecordingPostClient.posted == []
