"""#5136 pin — the wallet bridge refund must fill the hole before the first
waiting nonce.

`_refund_nonce` computed max(sealed, highest pending + 1). With the hole at
the account nonce itself (account 297, waiting {298, 299}) it signed 300 —
above a hole nobody will fill, stalling every later refund behind it. The
first free slot at or above the sealed nonce is the only signable answer.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("httpx", reason="wallet app dependencies not installed")

from wallet_app.bridge import bridge_refund  # noqa: E402
from wallet_app.bridge import bridge_withdraw_monitor as wdm  # noqa: E402
from wallet_app.bridge import bridge_withdraw_shared as shared  # noqa: E402

ADDR = "0x" + "ab" * 20


class _FakeResp:
    def __init__(self, payload: Any):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _FakeClient:
    def __init__(self, payload: Any):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url: str, params: dict | None = None, **_kw: Any):
        return _FakeResp(self._payload)


@pytest.mark.asyncio
async def test_refund_fills_the_hole_before_the_first_waiting_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    """The auditor's exact case: account nonce 297, waiting {298, 299} —
    the refund must sign 297, never 300."""
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", ADDR)
    monkeypatch.setattr(wdm, "resolve_chain_id", lambda: "test-chain")
    monkeypatch.setattr(bridge_refund.httpx, "AsyncClient", lambda **kw: _FakeClient({"nonce": 297}))

    async def _pending(get, **kw):
        return ([{"from": ADDR, "nonce": 298}, {"from": ADDR, "nonce": 299}], None)

    monkeypatch.setattr(shared, "pending_mempool_txs", _pending)
    result = await bridge_refund._refund_nonce()
    assert result == 297, f"refund signed {result} — above the hole at 297, that nonce can never seal"


@pytest.mark.asyncio
async def test_refund_contiguous_waiting_signs_above_highest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: no hole — account 297, waiting {297, 298} — signs 299."""
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", ADDR)
    monkeypatch.setattr(wdm, "resolve_chain_id", lambda: "test-chain")
    monkeypatch.setattr(bridge_refund.httpx, "AsyncClient", lambda **kw: _FakeClient({"nonce": 297}))

    async def _pending(get, **kw):
        return ([{"from": ADDR, "nonce": 297}, {"from": ADDR, "nonce": 298}], None)

    monkeypatch.setattr(shared, "pending_mempool_txs", _pending)
    assert await bridge_refund._refund_nonce() == 299
