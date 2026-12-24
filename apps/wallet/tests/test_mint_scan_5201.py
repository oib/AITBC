"""#5201 pins — the auto-mint prior-mint scan must page the full history
and classify carrier status.

The auditor (23 Dec, follow-up to #5092):
1. From 200 transfers on, nothing is minted any more — the scan reads one
   page of 200; a full page counts as "cannot tell" forever.
2. A refused earlier mint counts as paid — the match looks at sender and
   reference only, never at the transfer's status; the deposit closes
   'completed' and the customer gets nothing.

Wanted: the search reads all pages; only a confirmed transfer closes a
deposit; a refused one whose nonce is used up does not block a new mint.

Harness mirrors test_restore_automint_5092's, extended with before_id
cursor paging and the status/nonce/block_height/transaction_id fields the
classification reads.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
    """SharedHttpClient fake routing by URL — with real cursor paging:

    /rpc/transactions answers newest-first pages of the scripted transfer
    history, honoring the ``limit`` and ``before_id`` the scan sends —
    exactly the node contract (#5092's harness answered one unpaged
    listing, which is why the truncation defect could hide behind it).
    """

    account: dict = {"nonce": 0, "balance": 10**30}
    mempool_txs: list = []
    sealed_txs: list = []
    page_requests: list = []

    @staticmethod
    async def get(url, **kwargs):
        if "/rpc/account/" in url:
            return _Resp(dict(_ChainClient.account))
        if "/rpc/mempool" in url:
            return _Resp({"transactions": list(_ChainClient.mempool_txs)})
        if "/rpc/transactions" in url:
            params = kwargs.get("params") or {}
            if not params and "?" in url:
                params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
            limit = int(params.get("limit") or 200)
            before_id = params.get("before_id")
            before_id = int(before_id) if before_id is not None else None
            _ChainClient.page_requests.append({"limit": limit, "before_id": before_id})
            rows = sorted(
                (t for t in _ChainClient.sealed_txs if before_id is None or t["transaction_id"] < before_id),
                key=lambda t: -t["transaction_id"],
            )
            return _Resp(rows[:limit])
        return _Resp({})


@pytest.fixture(autouse=True)
def _reset_chain_client():
    _ChainClient.account = {"nonce": 0, "balance": 10**30}
    _ChainClient.mempool_txs = []
    _ChainClient.sealed_txs = []
    _ChainClient.page_requests = []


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
    monkeypatch.setenv("BRIDGE_PAYOUT_ADDRESS", GENESIS)
    monkeypatch.setattr(bm, "GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setattr(bm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(bm.httpx, "AsyncClient", _RecordingPostClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    return bm, bridge_db, deposit_id, recipient


def _transfer(
    sender: str,
    tx_hash: str,
    ref: str | None,
    *,
    tid: int,
    status: str = "confirmed",
    nonce: int | None = 0,
    height: int | None = 100,
) -> dict:
    """A /rpc/transactions row in the node shape — transaction_id pages the
    cursor; status+block_height classify; nonce feeds the dead-carrier proof."""
    payload: dict = {"amount": 100 * 10**9}
    if ref is not None:
        payload["deposit_ref"] = ref
    return {
        "transaction_id": tid,
        "tx_hash": tx_hash,
        "from": sender,
        "sender": sender,
        "payload": payload,
        "type": "TRANSFER",
        "status": status,
        "block_height": height,
        "nonce": nonce,
    }


def _history(n: int, *, start_tid: int = 1, nonce_base: int = 0) -> list[dict]:
    """n non-carrier mint-account transfers, newest-last tid ordering."""
    return [_transfer(GENESIS, f"0x{i:064x}", "0xunrelated", tid=start_tid + i, nonce=nonce_base + i) for i in range(n)]


def _deposit_row(bridge_db, deposit_id):
    return bridge_db.get_deposit_by_id(deposit_id)


# ---------------------------------------------------------------------------
# defect 1 — the scan must page the full history


@pytest.mark.asyncio
async def test_p1_over_200_non_carrier_transfers_mint_proceeds(tmp_path: Path, monkeypatch):
    """AUDITOR DEFECT 1 VERBATIM: 250 earlier transfers of the mint
    account, none carrying this deposit's ref — pre-fix the full first
    page read 'cannot tell' forever; the scan must page to the end and
    the mint must proceed."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    _ChainClient.sealed_txs = _history(250)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    assert len(_RecordingPostClient.posted) == 1, (
        f"the mint must proceed once the scan proves absence across the whole history; "
        f"row status {_deposit_row(bridge_db, deposit_id)['status']}"
    )


@pytest.mark.asyncio
async def test_p2_confirmed_carrier_deep_in_history_adopted(tmp_path: Path, monkeypatch):
    """A confirmed carrier sitting BEYOND the first page — the scan pages
    to it and adopts: completed with the original hash, zero new submits."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "11" * 32, ETH_TX, tid=5, nonce=5)
    _ChainClient.sealed_txs = [carrier] + _history(250, start_tid=50)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "completed"
    assert row["ait_tx_hash"] == "0x" + "11" * 32
    assert _RecordingPostClient.posted == []


# ---------------------------------------------------------------------------
# defect 2 — only a confirmed transfer closes a deposit


@pytest.mark.asyncio
async def test_p3_rejected_carrier_consumed_nonce_does_not_block(tmp_path: Path, monkeypatch):
    """AUDITOR DEFECT 2 VERBATIM: the earlier mint sealed rejected and its
    nonce slot is used up (the account moved past it) — the customer was
    never paid and the carrier can never seal: the mint must proceed."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "33" * 32, ETH_TX, tid=10, status="rejected", nonce=3, height=None)
    _ChainClient.sealed_txs = [carrier] + _history(5, start_tid=20, nonce_base=4)
    _ChainClient.account = {"nonce": 8, "balance": 10**30}

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] != "completed", "a refused mint is not payment — the row must never close completed"
    assert len(_RecordingPostClient.posted) == 1, "the dead carrier must not block a fresh mint"


@pytest.mark.asyncio
async def test_p4_failed_carrier_consumed_nonce_does_not_block(tmp_path: Path, monkeypatch):
    """Auditor matrix row 3: the earlier mint sealed failed — a reverted
    apply moved no value — same dead-carrier shape as rejected."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "44" * 32, ETH_TX, tid=10, status="failed", nonce=3)
    _ChainClient.sealed_txs = [carrier] + _history(5, start_tid=20, nonce_base=4)
    _ChainClient.account = {"nonce": 8, "balance": 10**30}

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] != "completed"
    assert len(_RecordingPostClient.posted) == 1


@pytest.mark.asyncio
async def test_p5_rejected_carrier_free_nonce_blocks(tmp_path: Path, monkeypatch):
    """FAIL-CLOSED CONTROL: a rejected carrier whose nonce slot is still
    free can theoretically still seal (#2745/#3326 — sealing beats
    rejection) — the scan cannot prove no payment will ever land:
    re-pend, sign nothing."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "55" * 32, ETH_TX, tid=10, status="rejected", nonce=9, height=None)
    _ChainClient.sealed_txs = [carrier]
    _ChainClient.account = {"nonce": 5, "balance": 10**30}  # account behind the carrier nonce

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "pending"
    assert row["status"] != "completed"
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p6_carrier_missing_nonce_blocks(tmp_path: Path, monkeypatch):
    """FAIL-CLOSED CONTROL: a non-confirmed carrier whose nonce is absent
    or unreadable cannot be proven dead — blocking is the honest read."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "66" * 32, ETH_TX, tid=10, status="rejected", nonce=None, height=None)
    del carrier["nonce"]
    _ChainClient.sealed_txs = [carrier]
    _ChainClient.account = {"nonce": 8, "balance": 10**30}

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "pending"
    assert _RecordingPostClient.posted == []


# ---------------------------------------------------------------------------
# controls


@pytest.mark.asyncio
async def test_p7_scan_cap_hit_fails_closed(tmp_path: Path, monkeypatch):
    """CONTROL: a history so deep the paging budget cannot reach the
    bottom cannot prove absence — re-pend, sign nothing. The cap is the
    honest repositioning of the pre-fix truncation doctrine: a FULL PAGE
    is normal history now; only an exhausted walk is inconclusive."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    max_pages = getattr(bm, "_PRIOR_MINT_SCAN_MAX_PAGES", 50)
    page_size = bm._PRIOR_MINT_SCAN_LIMIT
    _ChainClient.sealed_txs = _history((max_pages + 1) * page_size)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "pending"
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p8_confirmed_carrier_first_page_adopted(tmp_path: Path, monkeypatch):
    """CONTROL (both eras): a confirmed carrier on the first page is
    adopted completed, never re-minted — the core #5092 restore pin."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    carrier = _transfer(GENESIS, "0x" + "11" * 32, ETH_TX, tid=10, nonce=3)
    _ChainClient.sealed_txs = [carrier] + _history(5, start_tid=20)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "completed"
    assert row["ait_tx_hash"] == "0x" + "11" * 32
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p9_pending_mempool_carrier_adopted_for_drain(tmp_path: Path, monkeypatch):
    """CONTROL (both eras): a mempool-pending carrier is in flight — adopt
    for the seal drain, never re-mint."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    pending = _transfer(GENESIS, "0x" + "22" * 32, ETH_TX, tid=0, status="pending", height=None)
    _ChainClient.mempool_txs = [pending]

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] == "minting"
    assert row["ait_tx_hash"] == "0x" + "22" * 32
    assert _RecordingPostClient.posted == []


@pytest.mark.asyncio
async def test_p10_foreign_sender_deep_carriers_do_not_suppress(tmp_path: Path, monkeypatch):
    """CONTROL: crafted references from foreign senders deep in the
    paged history neither adopt nor suppress — the scan matches the
    mint account's sends only, across every page."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path)
    foreign = _transfer("0x" + "e" * 40, "0x" + "77" * 32, ETH_TX, tid=5, nonce=0)
    _ChainClient.sealed_txs = [foreign] + _history(250, start_tid=50)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = _deposit_row(bridge_db, deposit_id)
    assert row["status"] != "completed"
    assert len(_RecordingPostClient.posted) == 1
