"""#5092 AUDIT-WAL-RESTORED-LEDGER-RELEASES-AGAIN-1 — case 7 pins.

A 'rejected' withdrawal row with no refund intent is NOT proof the refund
never started: after a ledger restore, the row is exactly that shape even
though the refund already sealed on chain. ``_resume_interrupted_refunds``
reads "no intent" as "never inside the broadcast window" and signs fresh —
the second refund. The refund TRANSFER carries the exact withdrawal hash
in ``payload.withdrawal``, so chain truth is decidable: before signing
fresh, scan the refund sender's sealed history for the reference. Match →
adopt + critical alert (the adoption is the restore detector). Inconclusive
scan → fail closed, never guess.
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
WTX = "0x" + "a1" * 32  # the withdrawal's burn hash
SEALED_REFUND_HASH = "0x" + "f2" * 32  # the refund that already landed pre-restore


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)

    def json(self):
        return self._data


def _chain_refund_tx(*, status="confirmed", block_height=900, recipient=USER, reference=WTX, tx_hash=SEALED_REFUND_HASH):
    return {
        "transaction_id": 42,
        "tx_hash": tx_hash,
        "nonce": 3,
        "block_height": block_height,
        "status": status,
        "type": "TRANSFER",
        "sender": GENESIS,
        "recipient": recipient,
        "value": 1000,
        "payload": {"amount": 1000, "reason": "bridge_withdrawal_failed", "withdrawal": reference},
    }


class _ChainClient:
    """Fake node: serves /rpc/transactions (sender-filtered, paged),
    /rpc/mempool, /rpc/account/*, and records every POST."""

    scan_rows: list = []
    ignore_sender_filter: bool = False
    scan_status: int = 200
    posts: list = []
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
            if self.scan_status != 200:
                return httpx.Response(self.scan_status, json={}, request=request)
            rows = list(type(self).scan_rows)
            if params and params.get("before_id") is not None:
                rows = [r for r in rows if int(r.get("transaction_id") or 0) < int(params["before_id"])]
            sender = (params or {}).get("sender")
            if sender and not type(self).ignore_sender_filter:
                rows = [r for r in rows if str(r.get("sender") or "").lower() == str(sender).lower()]
            return httpx.Response(200, json={"transactions": rows[:500]}, request=request)
        if path == "/rpc/mempool":
            return httpx.Response(200, json={"transactions": []}, request=request)
        if path.startswith("/rpc/account/"):
            return httpx.Response(200, json=type(self).account, request=request)
        if path.startswith("/rpc/transaction/"):
            return httpx.Response(404, json={"detail": "not found"}, request=request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)

    async def post(self, url, json=None, **kwargs):
        type(self).posts.append((url, json))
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
        return 5

    monkeypatch.setattr(wdm, "_refund_nonce", _nonce)
    _ChainClient.scan_rows = []
    _ChainClient.ignore_sender_filter = False
    _ChainClient.scan_status = 200
    _ChainClient.posts = []
    monkeypatch.setattr(httpx, "AsyncClient", _ChainClient)
    # a 'rejected' withdrawal row, refund never started AS FAR AS THE
    # (restored) LEDGER knows — the restore shape verbatim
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
    row_module = bridge_refund
    await row_module._refund_withdrawal(WTX, USER, Decimal("1"), "rejected withdrawal refund", expected_statuses={"rejected"})


@pytest.mark.asyncio
async def test_p1_sealed_refund_adopted_not_repaid(lane, caplog):
    """The defect verbatim: the refund already sealed pre-restore —
    the automatic pass must adopt chain truth, never sign again."""
    bridge_refund, wdm = lane
    _ChainClient.scan_rows = [_chain_refund_tx()]
    with caplog.at_level(logging.CRITICAL):
        await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert posts == [], f"DOUBLE REFUND — a second envelope was broadcast although the refund is sealed on chain: {posts}"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "refunded", f"the row should adopt chain truth as refunded, got {row['status']}"
    assert row.get("refund_tx_hash") == SEALED_REFUND_HASH, "the adopted chain hash must be retained as evidence"
    assert any(r.levelno >= logging.CRITICAL for r in caplog.records), (
        "adoption is the restore detector — it must alert critically"
    )


@pytest.mark.asyncio
async def test_p2_no_match_refund_proceeds(lane):
    """Both-ways control: no sealed refund on chain — the automatic refund
    signs and broadcasts exactly once, exactly as before. #5109: the row is
    in flight after the broadcast, not 'refunded' — the seal earns that."""
    bridge_refund, wdm = lane
    _ChainClient.scan_rows = []
    await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert len(posts), "a genuinely unrefunded row must still be refunded"
    assert len(posts) == 1, "exactly one broadcast — never a second signature"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] != "refunded"
    assert row["refund_tx_hash"]


@pytest.mark.asyncio
async def test_p3_scan_failure_fails_closed(lane):
    """Transport failure mid-scan: absence is not proven — never sign."""
    bridge_refund, wdm = lane
    _ChainClient.scan_status = 500
    await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert posts == [], "signed a refund with the scan inconclusive — fail-open"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] != "refunded"


@pytest.mark.asyncio
async def test_p4_sealed_failed_match_not_adopted(lane):
    """A sealed-FAILED refund moved no value — it is not payment; the row
    must still be refunded (exactly once)."""
    bridge_refund, wdm = lane
    _ChainClient.scan_rows = [_chain_refund_tx(status="failed")]
    await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert len(posts) == 1, "a sealed-failed refund pays nothing — the row is still owed exactly one refund"


@pytest.mark.asyncio
async def test_p5_unsealed_match_defers(lane):
    """A reference-carrying tx with no block_height may seal at any moment —
    inconclusive, not proof of absence: no fresh signature this pass."""
    bridge_refund, wdm = lane
    _ChainClient.scan_rows = [_chain_refund_tx(block_height=None, status="pending")]
    await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert posts == [], "signed fresh although a reference-carrying tx sits unsealed — it may still land"


@pytest.mark.asyncio
async def test_p6_foreign_reference_never_adopted(lane):
    """A transfer carrying this withdrawal's reference but sent by someone
    ELSE is not this row's refund — a crafted reference must never be
    adopted, or the victim's real refund is never paid. The scan skips it
    and the row is refunded exactly once."""
    bridge_refund, wdm = lane
    evil = _chain_refund_tx()
    evil["sender"] = "0x" + "7" * 40  # attacker-crafted reference carrier
    _ChainClient.scan_rows = [evil]
    # the server-side filter is the primary defense — this pin exercises
    # the CLIENT-side defense in depth, so the fake server must drift
    _ChainClient.ignore_sender_filter = True
    await _drive(bridge_refund)
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert len(posts) == 1, "a foreign reference carrier must not suppress the real refund"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row.get("refund_tx_hash") != SEALED_REFUND_HASH, "adopted the attacker's crafted reference"
