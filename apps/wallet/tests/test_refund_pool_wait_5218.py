"""#5218 AUDIT-WALLET-REFUND-WAITING-IN-POOL-1 — a refund waiting in the pool is invisible to the scan.

After a restore, a rejected withdrawal can be refunded twice when its first
refund is still waiting in the mempool: the scan reads ``/rpc/transactions``
(sealed and refused only), and ``_refund_nonce`` steps over the waiting
refund's nonce — both envelopes seal.

The auditor's directions, pinned here:

* the scan must read the pool FIRST and the sealed list SECOND — the reverse
  order still pays twice when the refund leaves the pool and seals inside the
  check (neither read sees it);
* a reference-matching transfer waiting in the pool puts the refund off;
* an unreadable pool also puts it off — never prove absence on a probe miss.

Pins:

* P1  waiting in the pool → nothing signed, row put off (the defect verbatim)
* P2  seals during the check → pool-first ordering still blocks the second
      envelope; list-first would miss it in both reads (the ordering proof)
* P3  unreadable pool → put off, nothing signed
* P4  no refund anywhere → the row is refunded exactly once (control)
* P5  refund already sealed → adopted, nothing signed (control, #5092 intact)
* P6  a pooled transfer with a FOREIGN reference does not block (control)
* P7  a pooled reference-carrier from a FOREIGN sender does not block —
      otherwise anyone could freeze every refund with crafted dust (control)
"""

from __future__ import annotations

import logging
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

GENESIS = "0x" + "b" * 40
PRIVKEY = "0x" + "c" * 64
USER = "0x" + "d" * 40
WTX = "0x" + "a1" * 32
SEALED_REFUND_HASH = "0x" + "f2" * 32
POOLED_REFUND_HASH = "0x" + "e3" * 32


def _chain_refund_tx(*, status="confirmed", block_height=900, tx_hash=SEALED_REFUND_HASH, sender=GENESIS, reference=WTX):
    return {
        "transaction_id": 42,
        "tx_hash": tx_hash,
        "nonce": 3,
        "block_height": block_height,
        "status": status,
        "type": "TRANSFER",
        "sender": sender,
        "recipient": USER,
        "value": 1000,
        "payload": {"amount": 1000, "reason": "bridge_withdrawal_failed", "withdrawal": reference},
    }


def _pooled_refund_tx(*, sender=GENESIS, reference=WTX):
    """The mempool shape of the same refund envelope — no block_height, no seal."""
    return {
        "tx_hash": POOLED_REFUND_HASH,
        "nonce": 5,
        "type": "TRANSFER",
        "sender": sender,
        "from": sender,
        "recipient": USER,
        "to": USER,
        "value": 1000,
        "payload": {"amount": 1000, "reason": "bridge_withdrawal_failed", "withdrawal": reference},
    }


class _ChainClient:
    """Fake node: /rpc/transactions (sender-filtered, paged), /rpc/mempool,
    /rpc/account/* — plus the race mode for P2: the first list read happens
    while the refund is still pooled (invisible there) and flips the world —
    after it the refund has sealed and left the pool, so a pool read made
    only now misses it too. Pool-first ordering is the only order that can
    not lose it."""

    scan_rows: list = []
    mempool_rows: list = []
    mempool_status: int = 200
    race_mode: bool = False
    sealed_now: bool = False
    posts: list = []
    posted_hashes: list = []
    sealed_posts: list = []
    account: dict = {"nonce": 5}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None, **kwargs):
        path = httpx.URL(url).path
        request = httpx.Request("GET", url)
        if path == "/rpc/transactions":
            if type(self).race_mode and not type(self).sealed_now:
                # the seal lands inside the check — this read still misses it
                type(self).sealed_now = True
                return httpx.Response(200, json={"transactions": []}, request=request)
            rows = list(type(self).scan_rows)
            if params and params.get("before_id") is not None:
                rows = [r for r in rows if int(r.get("transaction_id") or 0) < int(params["before_id"])]
            sender = (params or {}).get("sender")
            if sender:
                rows = [r for r in rows if str(r.get("sender") or "").lower() == str(sender).lower()]
            return httpx.Response(200, json={"transactions": rows[:500]}, request=request)
        if path == "/rpc/mempool":
            if type(self).mempool_status != 200:
                return httpx.Response(type(self).mempool_status, json={}, request=request)
            if type(self).race_mode and type(self).sealed_now:
                return httpx.Response(200, json={"transactions": []}, request=request)
            return httpx.Response(200, json={"transactions": list(type(self).mempool_rows)}, request=request)
        if path.startswith("/rpc/account/"):
            return httpx.Response(200, json=type(self).account, request=request)
        if path.startswith("/rpc/transaction/"):
            return self._point_read(path, request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)

    def _point_read(self, path, request):
        # #5109 composition: a posted envelope is provable once the test
        # seals it — before that the point-read knows nothing, the honest
        # in-flight shape. 'refunded' means sealed. The lane probes the
        # deterministic envelope hash (not the node-returned one), which
        # this fake cannot recompute — but the harness only ever carries
        # one refund in flight, so once the test seals, the probed hash
        # IS the posted envelope.
        tx_hash = path.rsplit("/", 1)[-1]
        if type(self).sealed_posts:
            return httpx.Response(
                200,
                json={"status": "confirmed", "block_height": 901, "tx_hash": tx_hash},
                request=request,
            )
        return httpx.Response(404, json={"detail": "not found"}, request=request)

    async def post(self, url, json=None, **kwargs):
        type(self).posts.append((url, json))
        if "/rpc/transaction" in str(url):
            type(self).posted_hashes.append("0xnewrefund")
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"transaction_hash": "0xnewrefund"}, request=request)


@pytest.fixture
def lane(tmp_path: Path, monkeypatch):
    from wallet_app.bridge import bridge_db, bridge_refund
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", GENESIS)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_PRIVATE_KEY", PRIVKEY)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "resolve_chain_id", lambda: "test-chain")
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "e" * 40)
    monkeypatch.setenv("HOME", str(tmp_path))

    async def _nonce():
        return 6  # the stepped-over nonce of the defect — the pool read is not the fix, the scan is

    monkeypatch.setattr(wdm, "_refund_nonce", _nonce)
    _ChainClient.scan_rows = []
    _ChainClient.mempool_rows = []
    _ChainClient.mempool_status = 200
    _ChainClient.race_mode = False
    _ChainClient.sealed_now = False
    _ChainClient.posts = []
    _ChainClient.posted_hashes = []
    _ChainClient.sealed_posts = []
    monkeypatch.setattr(httpx, "AsyncClient", _ChainClient)
    wdm.insert_withdrawal(
        ait_tx_hash=WTX,
        from_address=USER,
        eth_address="0x" + "9" * 40,
        amount_ait=Decimal("1"),
        fee_ait=Decimal("0"),
        net_ait=Decimal("1"),
        amount_eth=Decimal("0.001"),
        status="rejected",
        ait_block_height=100,
        error="rejected withdrawal refund",
    )
    return bridge_refund, wdm


async def _drive(bridge_refund):
    await bridge_refund._refund_withdrawal(
        WTX, USER, Decimal("1"), "rejected withdrawal refund", expected_statuses={"rejected"}
    )


def _broadcasts():
    return [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]


@pytest.mark.asyncio
async def test_p1_waiting_in_pool_blocks_the_second_refund(lane):
    """The defect verbatim: the first refund waits in the pool — nothing may be signed."""
    bridge_refund, wdm = lane
    _ChainClient.mempool_rows = [_pooled_refund_tx()]
    await _drive(bridge_refund)
    assert _broadcasts() == [], f"DOUBLE REFUND — signed although the first refund waits in the pool: {_broadcasts()}"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "rejected", f"a put-off row keeps its state for the next pass, got {row['status']}"


@pytest.mark.asyncio
async def test_p2_seals_during_the_check_pool_first_still_blocks(lane):
    """The ordering proof: the refund is pooled when the check starts and
    seals inside it. Pool-first sees it waiting; list-first misses it in
    both reads and signs the second envelope."""
    bridge_refund, wdm = lane
    _ChainClient.race_mode = True
    _ChainClient.mempool_rows = [_pooled_refund_tx()]
    await _drive(bridge_refund)
    assert _broadcasts() == [], "signed although the refund was in flight — the pool must be read BEFORE the sealed list"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "rejected"


@pytest.mark.asyncio
async def test_p3_unreadable_pool_puts_off(lane):
    """A probe miss never proves absence — the pool could be hiding the first refund."""
    bridge_refund, wdm = lane
    _ChainClient.mempool_status = 500
    await _drive(bridge_refund)
    assert _broadcasts() == [], "signed with the pool unreadable — fail-open"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "rejected"


@pytest.mark.asyncio
async def test_p4_no_refund_anywhere_signs_once(lane):
    """Control: genuinely unrefunded — the lane still pays exactly once.
    #5109 composed: admission is not payment, so the completion waits for
    the seal — strengthened into a full-lifecycle pin: broadcast, in-flight,
    sealed, adopted; still exactly one envelope ever."""
    bridge_refund, wdm = lane
    await _drive(bridge_refund)
    assert len(_broadcasts()) == 1, "a genuinely unrefunded row must still be refunded"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] != "refunded", "admission alone must never write refunded — #5109"
    _ChainClient.sealed_posts.extend(_ChainClient.posted_hashes)
    await _drive(bridge_refund)
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "refunded"
    assert len(_broadcasts()) == 1, "the completion adopts the sealed envelope — nothing is sent twice"


@pytest.mark.asyncio
async def test_p5_sealed_refund_still_adopted(lane, caplog):
    """Control: the #5092 adoption is intact — sealed chain truth wins."""
    bridge_refund, wdm = lane
    _ChainClient.scan_rows = [_chain_refund_tx()]
    with caplog.at_level(logging.CRITICAL):
        await _drive(bridge_refund)
    assert _broadcasts() == []
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "refunded"
    assert row.get("refund_tx_hash") == SEALED_REFUND_HASH


@pytest.mark.asyncio
async def test_p6_foreign_reference_in_pool_does_not_block(lane):
    """Control: a pooled transfer referencing ANOTHER withdrawal is not this row's refund."""
    bridge_refund, wdm = lane
    _ChainClient.mempool_rows = [_pooled_refund_tx(reference="0x" + "b9" * 32)]
    await _drive(bridge_refund)
    assert len(_broadcasts()) == 1, "an unrelated pooled transfer must not freeze the lane"


@pytest.mark.asyncio
async def test_p7_foreign_sender_reference_in_pool_does_not_block(lane):
    """Control: a crafted reference-carrier from another sender must never
    freeze refunds — only the refund account's own envelopes count."""
    bridge_refund, wdm = lane
    evil = _pooled_refund_tx(sender="0x" + "7" * 40)
    _ChainClient.mempool_rows = [evil]
    await _drive(bridge_refund)
    assert len(_broadcasts()) == 1, "a foreign crafted reference must not suppress the real refund"
