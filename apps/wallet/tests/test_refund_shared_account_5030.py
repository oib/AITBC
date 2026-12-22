"""#5030 item-3 pin — the refund lane must refuse a shared nonce space.

The auto-mint refuses to sign when the monitor's payout account IS the
mint account (#2831): two services drawing nonces from one account with
no cross-service serialization collide in the mempool and burn each
other's envelopes. ``_submit_bridge_refund`` signs TRANSFERs from the
same GENESIS account but had no such check — both lanes could sign the
same nonce. Pin: a shared (or unreadable) payout account refuses the
refund before any signing; a distinct account lets it through.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

GENESIS = "0x" + "b" * 40
PRIVKEY = "0x" + "c" * 64


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _PostClient:
    outcome: object = None
    posts: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        type(self).posts.append((url, kwargs.get("json")))
        outcome = type(self).outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _arm(tmp_path: Path, monkeypatch, payout_account: str | None):
    """Bridge DB with a seeded payout_account state + wdm env configured."""
    import httpx

    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_refund
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    if payout_account is not None:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO bridge_monitor_state (key, value) VALUES ('payout_account', ?)",
                (payout_account,),
            )
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", GENESIS)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_PRIVATE_KEY", PRIVKEY)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "resolve_chain_id", lambda: "test-chain")

    async def _nonce():
        return 5

    monkeypatch.setattr(wdm, "_refund_nonce", _nonce)

    class Scripted(_PostClient):
        outcome = _Resp({"transaction_hash": "0xrefunded"})
        posts = []

    monkeypatch.setattr(httpx, "AsyncClient", Scripted)
    return bridge_refund, Scripted


@pytest.mark.asyncio
async def test_shared_payout_account_refuses_refund(tmp_path: Path, monkeypatch):
    """payout_account == GENESIS_WALLET_ADDRESS → the refund never signs;
    pre-fix it signed ahead and raced the monitor's envelopes."""
    bridge_refund, scripted = _arm(tmp_path, monkeypatch, GENESIS)

    with pytest.raises(RuntimeError, match="shared nonce space"):
        await bridge_refund._submit_bridge_refund("0x" + "d" * 40, Decimal("1"))

    assert scripted.posts == []


@pytest.mark.asyncio
async def test_unreadable_state_refuses_refund(tmp_path: Path, monkeypatch):
    """A state table that cannot be read cannot prove the accounts differ
    — fail closed exactly like the mint side (#4398)."""
    bridge_refund, scripted = _arm(tmp_path, monkeypatch, "0x" + "e" * 40)

    from wallet_app.bridge import bridge_monitor as bm

    def _boom(key):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bm, "get_monitor_state", _boom)

    with pytest.raises(RuntimeError, match="shared nonce space"):
        await bridge_refund._submit_bridge_refund("0x" + "d" * 40, Decimal("1"))

    assert scripted.posts == []


@pytest.mark.asyncio
async def test_distinct_payout_account_refund_proceeds(tmp_path: Path, monkeypatch):
    """Control: separate nonce spaces — the guard passes and the refund
    signs and posts normally."""
    bridge_refund, scripted = _arm(tmp_path, monkeypatch, "0x" + "e" * 40)

    tx_hash = await bridge_refund._submit_bridge_refund("0x" + "d" * 40, Decimal("1"))

    assert tx_hash == "0xrefunded"
    assert len(scripted.posts) == 1
    assert scripted.posts[0][1]["nonce"] == 5
