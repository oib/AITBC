"""#3106: the wallet-transaction scan must run off the event loop — it walks
up to 1000 blocks with a blocking RPC call each."""

import asyncio
from types import SimpleNamespace

import pytest

from coordinator_api.agent_identity.wallet_adapter_enhanced import EthereumWalletAdapter


@pytest.mark.asyncio
async def test_wallet_scan_runs_via_to_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = EthereumWalletAdapter.__new__(EthereumWalletAdapter)
    seen: dict[str, object] = {}

    def fake_get(address: str, limit: int):
        seen["args"] = (address, limit)
        return [{"hash": "0x1"}]

    adapter._web3_client = SimpleNamespace(get_wallet_transactions=fake_get)

    real_to_thread = asyncio.to_thread

    async def spy(func, *args, **kwargs):
        seen["via_to_thread"] = True
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)
    out = await adapter._get_wallet_transactions("0xabc", 5, 0, None, None)
    assert out == [{"hash": "0x1"}]
    assert seen.get("via_to_thread") is True
    assert seen.get("args") == ("0xabc", 5)
