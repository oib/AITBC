"""#4231 AUDIT-WAD-REFUND-RETRY-PROBE-WRONG-ROUTE-1 pin.

``withdraw_admin refund-retry`` could never run: its double-pay probe
``_find_existing_refund`` GET ``{BLOCKCHAIN_RPC_URL}/mempool`` — a path
the node does not serve — raised on the 404, and ``_refund_withdrawal``
re-parked the row 'failed' without signing. The probe now shares
``pending_mempool_txs`` and hits ``/rpc/mempool``; this pin drives the
full ``refund-retry --confirm`` command against a fake node serving only
the real route table and proves the already-paid refund is adopted
instead of double-paying.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest


class _RouteTableClient:
    """Fake node serving only the real route table — bare ``/mempool``
    404s exactly like the node (#4229/#4230/#4231)."""

    mempool: dict = {"transactions": []}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        path = httpx.URL(url).path
        request = httpx.Request("GET", url)
        if path == "/rpc/mempool":
            return httpx.Response(200, json=_RouteTableClient.mempool, request=request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)


@pytest.fixture(autouse=True)
def _reset_routes(monkeypatch):
    _RouteTableClient.mempool = {"transactions": []}
    monkeypatch.setattr(httpx, "AsyncClient", _RouteTableClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")


@pytest.mark.asyncio
async def test_refund_retry_adopts_existing_refund_via_real_route(monkeypatch):
    """refund-retry --confirm finds the already-broadcast refund on
    ``/rpc/mempool`` and adopts it as 'refunded' — pre-fix the bare
    ``/mempool`` 404 raised inside the probe and the row re-parked
    'failed' without ever reaching this point."""
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import withdraw_admin

    sender = "0x" + "b" * 40
    want_to = "0x" + "c" * 40
    refund_hash = "0x" + "dd" * 32
    _RouteTableClient.mempool = {
        "transactions": [
            {
                "from": sender,
                "to": want_to,
                "amount": 54_000_000,  # 1.5 AIT at UNITS_PER_AIT=36_000_000
                "payload": {"reason": "bridge_withdrawal_failed"},
                "tx_hash": refund_hash,
            }
        ]
    }

    row = {
        "id": "w1",
        "ait_tx_hash": "0x" + "aa" * 32,
        "from_address": want_to,
        "amount_ait": "1.5",
        "status": "failed",
    }
    db = SimpleNamespace(
        get_withdrawal_by_ait_tx_hash=lambda h: row,
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
    )

    class _NullLock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    writes: list[tuple] = []

    def _record_status(tx_hash, status, **kwargs):
        writes.append((tx_hash, status, kwargs))
        row["status"] = status
        return True

    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", sender)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(wdm, "_eth_release_file_lock", lambda: _NullLock())
    monkeypatch.setattr(wdm, "update_withdrawal_status", _record_status)

    args = SimpleNamespace(
        ait_tx_hash="0x" + "aa" * 32,
        confirm=True,
        note="operator re-drive",
        operator="tester",
    )

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, args)

    assert rc == 0
    assert row["status"] == "refunded"
    refunded = [w for w in writes if w[1] == "refunded"]
    assert refunded and refunded[0][2].get("refund_tx_hash") == refund_hash
