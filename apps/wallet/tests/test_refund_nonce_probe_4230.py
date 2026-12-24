"""#4230 AUDIT-WAD-REFUND-NONCE-PROBE-WRONG-ROUTE-1 pins.

``_refund_nonce`` probed ``{BLOCKCHAIN_RPC_URL}/mempool`` — a path the node
does not serve (the RPC router mounts under ``/rpc``). Every probe 404'd
into the warning+sealed-nonce degrade, so the #2917 nonce-refusal retry
re-read the same floor and refunds queued in one pass collided at one
nonce slot. The probe now shares ``pending_mempool_txs`` with the mint
floor and the refund-retry existence scan — all hitting ``/rpc/mempool``.

#5241 re-pin: #5136 moved the pick from ``max+1`` to
``first_free_nonce(sealed, pending)`` — fill the lowest hole at or above
the sealed account nonce, because that is the only slot that can land
immediately; the oldest waiting transaction is the one that expires or
is refused. The original pins still expected the pre-#5136 max+1 shape
and went red on main although the code is correct-by-design — a red
suite hides the next genuine regression in this path, so the
expectations are re-pinned to the intended semantics here.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest


class _RouteTableClient:
    """Fake node serving only the real route table: ``/rpc/mempool`` and
    ``/rpc/account/*`` are routed, bare ``/mempool`` 404s — exactly like
    the node (#4229/#4230)."""

    account: dict = {"nonce": 0}
    mempool: dict = {"transactions": []}
    status: int = 200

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
            return httpx.Response(_RouteTableClient.status, json=_RouteTableClient.mempool, request=request)
        if path.startswith("/rpc/account/"):
            return httpx.Response(200, json=_RouteTableClient.account, request=request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)


@pytest.fixture(autouse=True)
def _reset_routes(monkeypatch):
    _RouteTableClient.account = {"nonce": 0}
    _RouteTableClient.mempool = {"transactions": []}
    _RouteTableClient.status = 200
    monkeypatch.setattr(httpx, "AsyncClient", _RouteTableClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")


@pytest.fixture
def wdm():
    from wallet_app.bridge import bridge_withdraw_monitor as _wdm

    _wdm.BLOCKCHAIN_RPC_URL = "http://test-rpc"
    _wdm.GENESIS_WALLET_ADDRESS = "0x" + "b" * 40
    return _wdm


@pytest.mark.asyncio
async def test_refund_nonce_fills_hole_before_higher_pending(wdm):
    """#5241 positive pin: a hole below the highest waiting nonce is filled
    first. Sealed account nonce 5, pending at 5 and 7 — slot 6 is the first
    free one at or above the sealed nonce and the only pick that can land
    immediately; the pre-#5136 max+1 shape would sign 8 and wait on the
    hole. (The #4230 regression shape stands: pre-fix the bare ``/mempool``
    404 degraded to the sealed nonce on every call, so one-pass refunds all
    signed the same slot.)"""
    from wallet_app.bridge import bridge_refund

    sender = wdm.GENESIS_WALLET_ADDRESS
    _RouteTableClient.account = {"nonce": 5}
    _RouteTableClient.mempool = {
        "transactions": [
            {"from": sender, "nonce": 5},
            {"from": "0x" + "e" * 40, "nonce": 9},  # other sender — ignored
            {"from": sender, "nonce": 7},
        ]
    }

    nonce = await bridge_refund._refund_nonce()

    assert nonce == 6, f"the hole at 6 must be filled before the higher waiting nonce 7 — got {nonce}"


@pytest.mark.asyncio
async def test_refund_nonce_floors_above_contiguous_pending(wdm):
    """#5241: with no hole — pending occupies every slot from the sealed
    nonce upward — the floor is the first slot past the contiguous run,
    which coincides with the old highest+1 shape. This is the case the
    max+1 revert cannot break by construction; the hole pin is the one
    that must die under it."""
    from wallet_app.bridge import bridge_refund

    sender = wdm.GENESIS_WALLET_ADDRESS
    _RouteTableClient.account = {"nonce": 5}
    _RouteTableClient.mempool = {
        "transactions": [
            {"from": sender, "nonce": 5},
            {"from": sender, "nonce": 6},
            {"from": "0x" + "e" * 40, "nonce": 9},  # other sender — ignored
            {"from": sender, "nonce": 7},
        ]
    }

    nonce = await bridge_refund._refund_nonce()

    assert nonce == 8, f"a contiguous run 5,6,7 leaves 8 as the first free slot — got {nonce}"


@pytest.mark.asyncio
async def test_refund_nonce_probe_miss_degrades_to_sealed(wdm):
    """A 5xx on the real route is a probe miss like any transport failure —
    sealed nonce, never an exception."""
    from wallet_app.bridge import bridge_refund

    _RouteTableClient.account = {"nonce": 5}
    _RouteTableClient.status = 500

    nonce = await bridge_refund._refund_nonce()

    assert nonce == 5


@pytest.mark.asyncio
async def test_refund_retry_probe_miss_refuses(wdm):
    """``_find_existing_refund`` must raise on a probe miss — absence is
    never assumed before a second refund may be signed."""
    from wallet_app.bridge import withdraw_admin

    db = SimpleNamespace(
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
        get_withdrawal_by_ait_tx_hash=lambda h: {
            "from_address": "0x" + "c" * 40,
            "amount_ait": "1.5",
        },
    )
    _RouteTableClient.status = 500

    with pytest.raises(RuntimeError, match="mempool probe failed"):
        await withdraw_admin._find_existing_refund(wdm, db, "0x" + "aa" * 32)


@pytest.mark.asyncio
async def test_refund_retry_scan_reads_real_route(wdm):
    """A matching pending refund on the real route is found — pre-fix the
    bare ``/mempool`` 404 raised and refund-retry could never run."""
    from wallet_app.bridge import withdraw_admin

    sender = wdm.GENESIS_WALLET_ADDRESS
    want_to = "0x" + "c" * 40
    _RouteTableClient.mempool = {
        "transactions": [
            {
                "from": sender,
                "to": want_to,
                "amount": 54_000_000,  # 1.5 AIT at UNITS_PER_AIT=36_000_000
                "payload": {"reason": "bridge_withdrawal_failed"},
                "tx_hash": "0x" + "dd" * 32,
            }
        ]
    }
    db = SimpleNamespace(
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
        get_withdrawal_by_ait_tx_hash=lambda h: {
            "from_address": want_to,
            "amount_ait": "1.5",
        },
    )

    found = await withdraw_admin._find_existing_refund(wdm, db, "0x" + "aa" * 32)

    # #5109 probe contract: (hash, sealed) — a mempool-pending match is in-flight
    assert found == ("0x" + "dd" * 32, False)
