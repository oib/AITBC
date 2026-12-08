"""#4488 regression pin: steady-state RPC probes reuse one HTTP client.

The pre-fix monitor called module-level ``httpx.get`` on every poll. Each
call constructed and tore down a fresh client/transport; the allocator
fragmentation from that churn showed up as multi-MiB/hour RSS growth in
the sandbox bridge monitor. Reusing the client bounds that churn without
changing any RPC semantics.
"""

import os
import sys
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor  # noqa: E402


class _Resp:
    status_code = 200
    text = "ok"

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    instances = 0

    def __init__(self):
        type(self).instances += 1

    def get(self, url, **_kwargs):
        if url.endswith("/rpc/head"):
            return _Resp({"height": 42})
        return _Resp({"nonce": 3, "balance": 12345})

    def post(self, *_args, **_kwargs):
        return _Resp({"transaction_hash": "0xabc"})


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        return BridgeMonitor()


def test_rpc_probes_reuse_one_http_client(monitor, monkeypatch):
    _FakeClient.instances = 0
    monkeypatch.setattr(httpx, "Client", _FakeClient)

    assert monitor._payout_wallet_balance() == 12345
    assert monitor._payout_wallet_balance() == 12345
    assert monitor._head_height() == 42

    assert _FakeClient.instances == 1
    assert monitor._rpc_http() is monitor._rpc_http()
