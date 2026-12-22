"""#4462 pins: every nonce_view mempool probe must be sender-scoped.

#4446 taught the node a ``sender=`` filter on ``/rpc/mempool?nonce_view``
— completeness is then judged over that sender's pending set, so a
chain-wide backlog above the page cap can no longer answer
``nonce_view_complete: false`` and 503 the wallet /send floor. But no
caller asked for the scope: wallet /send, the bridge withdraw probes
(mint nonce floor, refund nonce floor, refund-retry existence scan) all
read the global view. Each probe must now pass ``sender=<signing
address>``; nodes predating the parameter ignore it and the incomplete
answer still fails closed.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from wallet_app.keystore.persistent_service import PersistentKeystoreService

SENDER = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20


class _Resp:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)  # type: ignore[arg-type]

    def json(self):
        return self._payload


_EMPTY_VIEW = {"success": True, "nonce_view_complete": True, "transactions": [], "count": 0}


# ------------------------------------------------------------- /send floor


def test_send_nonce_floor_scopes_nonce_view_to_sender(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /send probe URL must carry ``sender=<address>`` — the node then
    judges completeness over that sender's pending set (#4446)."""
    seen: list[str] = []

    def spy_get(url, *args, **kwargs):
        seen.append(str(url))
        if "/rpc/mempool" in str(url):
            return _Resp(_EMPTY_VIEW)
        return _Resp({"nonce": 7})

    monkeypatch.setattr(httpx, "get", spy_get)
    assert keystore._pending_nonce_floor(SENDER, 7, "test-chain") == 7
    mempool = [u for u in seen if "/rpc/mempool" in u]
    assert mempool, "expected a /rpc/mempool probe"
    assert all(f"sender={SENDER}" in u for u in mempool)


# ------------------------------------------------- shared bridge probe


@pytest.mark.asyncio
async def test_pending_mempool_txs_passes_sender_param() -> None:
    """``pending_mempool_txs`` must forward ``sender`` into the query
    params — the shared probe behind all three bridge nonce reads."""
    from wallet_app.bridge.bridge_withdraw_shared import pending_mempool_txs

    captured: dict = {}

    class _Get:
        @staticmethod
        async def __call__(url, **kwargs):
            captured.update(kwargs)
            return _Resp(_EMPTY_VIEW)

    txs, err = await pending_mempool_txs(
        _Get(),
        base_url="http://rpc.invalid",
        chain_id="test-chain",
        limit=500,
        sender=SENDER,
    )
    assert err is None and txs == []
    assert captured["params"]["sender"] == SENDER
    assert captured["params"]["nonce_view"] == "true"


@pytest.mark.asyncio
async def test_pending_mempool_txs_without_sender_stays_global() -> None:
    """``sender=None`` keeps the legacy global view (no param sent)."""
    from wallet_app.bridge.bridge_withdraw_shared import pending_mempool_txs

    captured: dict = {}

    class _Get:
        @staticmethod
        async def __call__(url, **kwargs):
            captured.update(kwargs)
            return _Resp(_EMPTY_VIEW)

    await pending_mempool_txs(_Get(), base_url="http://rpc.invalid", chain_id=None, limit=500)
    assert "sender" not in captured["params"]


# ------------------------------------------------- bridge call sites


class _RouteTableClient:
    """Fake node: /rpc/mempool routed; records the query params."""

    mempool: dict = {"transactions": []}
    params_seen: list = []

    @staticmethod
    async def get(url, **kwargs):
        _RouteTableClient.params_seen.append(kwargs.get("params"))
        return _Resp(_EMPTY_VIEW)


def _reset() -> None:
    _RouteTableClient.mempool = {"transactions": []}
    _RouteTableClient.params_seen = []


@pytest.mark.asyncio
async def test_mint_nonce_probe_scopes_to_sender(monkeypatch) -> None:
    """``_pending_mint_nonce`` must pass its ``sender`` argument through —
    the mint account's backlog must not mark the view incomplete."""
    from wallet_app.bridge import bridge_monitor as bm

    _reset()
    monkeypatch.setattr(bm, "SharedHttpClient", _RouteTableClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    await bm._pending_mint_nonce(5, SENDER)

    mempool_params = [p for p in _RouteTableClient.params_seen if p]
    assert mempool_params, "expected a mempool probe"
    assert all(p.get("sender") == SENDER for p in mempool_params)


@pytest.mark.asyncio
async def test_refund_nonce_probe_scopes_to_refund_sender(monkeypatch) -> None:
    """``_refund_nonce`` signs as GENESIS_WALLET_ADDRESS — the probe must
    scope to that account, not the chain-wide pool."""
    from wallet_app.bridge import bridge_refund, bridge_withdraw_monitor as wdm

    _reset()
    wdm.BLOCKCHAIN_RPC_URL = "http://test-rpc"
    wdm.GENESIS_WALLET_ADDRESS = SENDER
    _RouteTableClient.params_seen = []

    class _AsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kwargs):
            if "/rpc/mempool" in str(url):
                _RouteTableClient.params_seen.append(kwargs.get("params"))
                return _Resp(_EMPTY_VIEW)
            return _Resp({"nonce": 5})

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    await bridge_refund._refund_nonce()

    assert _RouteTableClient.params_seen, "expected a mempool probe"
    assert all(p.get("sender") == SENDER for p in _RouteTableClient.params_seen)


@pytest.mark.asyncio
async def test_refund_retry_scan_scopes_to_refund_sender(monkeypatch) -> None:
    """``_find_existing_refund`` scans the refund sender's pending set —
    the probe must be scoped so a chain-wide backlog cannot force a
    'cannot classify' refusal (or hide the sender's own entries)."""
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import withdraw_admin

    _reset()
    wdm.BLOCKCHAIN_RPC_URL = "http://test-rpc"
    wdm.GENESIS_WALLET_ADDRESS = SENDER

    class _AsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kwargs):
            if "/rpc/mempool" in str(url):
                _RouteTableClient.params_seen.append(kwargs.get("params"))
                return _Resp(_EMPTY_VIEW)
            return _Resp({"nonce": 5})

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    db = SimpleNamespace(
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
        get_withdrawal_by_ait_tx_hash=lambda h: {
            "from_address": OTHER,
            "amount_ait": "1.5",
        },
    )

    await withdraw_admin._find_existing_refund(wdm, db, "0x" + "aa" * 32)

    assert _RouteTableClient.params_seen, "expected a mempool probe"
    assert all(p.get("sender") == SENDER for p in _RouteTableClient.params_seen)
