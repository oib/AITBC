"""#4955 — ``market_client`` must send ``X-Api-Key`` from the documented env.

The S34 e2e suite's market client was a bare httpx client; gated market
routes answer 401 without a key, so ``test_market_escrow`` failed at step 1.
The fixture now reads ``E2E_MARKET_API_KEY`` (falling back to
``MARKET_API_KEY``); these pins drive the real fixture function from
``tests/e2e/conftest.py`` — no services needed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

_CONFTEST = Path(__file__).resolve().parent / "conftest.py"
_ESCROW_TEST = Path(__file__).resolve().parent / "test_market_escrow.py"


def _load_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("e2e_conftest_under_test", _CONFTEST)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _client_headers(monkeypatch: pytest.MonkeyPatch, env: dict[str, str | None]) -> dict[str, str]:
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    conftest = _load_conftest()
    # pytest 9 wraps fixtures in FixtureFunctionDefinition; _fixture_function
    # is the raw async generator the decorator was applied to.
    gen = conftest.market_client._fixture_function("http://market.test")
    client = await gen.__anext__()
    try:
        return dict(client.headers)
    finally:
        await gen.aclose()


async def test_market_client_sends_e2e_market_api_key(monkeypatch):
    headers = await _client_headers(monkeypatch, {"E2E_MARKET_API_KEY": "e2e-key-1", "MARKET_API_KEY": None})
    assert headers.get("x-api-key") == "e2e-key-1"


async def test_market_client_falls_back_to_market_api_key(monkeypatch):
    headers = await _client_headers(monkeypatch, {"E2E_MARKET_API_KEY": None, "MARKET_API_KEY": "user-key-2"})
    assert headers.get("x-api-key") == "user-key-2"


async def test_market_client_prefers_e2e_key_over_market_key(monkeypatch):
    headers = await _client_headers(monkeypatch, {"E2E_MARKET_API_KEY": "e2e-key-1", "MARKET_API_KEY": "user-key-2"})
    assert headers.get("x-api-key") == "e2e-key-1"


async def test_market_client_sends_no_key_when_env_unset(monkeypatch):
    """Auth-disabled meshes need no header — unset env must not invent one."""
    headers = await _client_headers(monkeypatch, {"E2E_MARKET_API_KEY": None, "MARKET_API_KEY": None})
    assert "x-api-key" not in headers


async def _blockchain_client_headers(monkeypatch: pytest.MonkeyPatch, env: dict[str, str | None]) -> dict[str, str]:
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    conftest = _load_conftest()
    gen = conftest.blockchain_client._fixture_function("http://node.test")
    client = await gen.__anext__()
    try:
        return dict(client.headers)
    finally:
        await gen.aclose()


async def test_blockchain_client_sends_e2e_api_key(monkeypatch):
    headers = await _blockchain_client_headers(
        monkeypatch, {"E2E_BLOCKCHAIN_API_KEY": "node-key-1", "BLOCKCHAIN_RPC_API_KEY": None}
    )
    assert headers.get("x-api-key") == "node-key-1"


async def test_blockchain_client_falls_back_to_rpc_api_key(monkeypatch):
    headers = await _blockchain_client_headers(
        monkeypatch, {"E2E_BLOCKCHAIN_API_KEY": None, "BLOCKCHAIN_RPC_API_KEY": "rpc-key-2"}
    )
    assert headers.get("x-api-key") == "rpc-key-2"


async def test_blockchain_client_sends_no_key_when_env_unset(monkeypatch):
    headers = await _blockchain_client_headers(monkeypatch, {"E2E_BLOCKCHAIN_API_KEY": None, "BLOCKCHAIN_RPC_API_KEY": None})
    assert "x-api-key" not in headers


async def test_register_offer_body_passes_server_side_verify():
    """The offer body ``_register_offer`` POSTs must satisfy the market's
    real ``verify_offer_registration`` — plugin_id, chain_id, issued_at and
    a provider signature over offer_body_hash (#4955 drift pin: the suite
    previously sent an unsigned body the route refuses with 400)."""
    from aitbc.crypto.crypto import derive_ethereum_address
    from aitbc.crypto.signature_recovery import canonical_address
    from aitbc.market.offer_registration import verify_offer_registration

    escrow_mod = _load_module(_ESCROW_TEST, "e2e_escrow_under_test")
    flow = escrow_mod.TestMarketEscrowFlow()

    private_key = "0x" + "11" * 32
    provider_wallet = {
        "private_key": private_key,
        "address": canonical_address(derive_ethereum_address(private_key)),
    }

    captured: dict = {}

    class _FakeClient:
        async def post(self, _url, json=None):
            captured.update(json or {})
            return SimpleNamespace(status_code=201, json=lambda: {"plugin_id": captured["plugin_id"]})

        async def get(self, _url):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "plugin_id": captured["plugin_id"],
                    "status": "active",
                    "price": "0.001",
                    "provider_address": provider_wallet["address"],
                },
            )

    plugin_id = await flow._register_offer(_FakeClient(), provider_wallet=provider_wallet, chain_id="aitbc-test-1")
    assert plugin_id == captured["plugin_id"]
    assert captured["signature"]
    error, signer = verify_offer_registration(dict(captured), "aitbc-test-1")
    assert error is None, error
    assert signer is not None


def _load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
