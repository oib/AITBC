"""#4939: ``crosschain`` RPC default must reach a node serving the chains.

On the sandbox hub, ``HUB_BLOCKCHAIN_RPC_URL`` names the hub's sync/peer
upstream — a follower that does not serve island chains — so the shared
transaction resolver sent ``aitbc crosschain confirm`` to a node answering
``chain aitbc-test-island-1 is not served by this node``. Cross-chain
commands now resolve the hub's *local* node RPC when ``is_hub_self()``;
off-hub they keep the local→hub-RPC preference (a follower's own node
cannot serve island chains either).
"""

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.cross_chain as cross_mod
import aitbc_cli.commands.transactions as tx_mod
from aitbc_cli.commands.cross_chain import _resolve_chain_rpc_url, confirm

_HUB_PEER_RPC = "http://10.103.5.37:8202"  # n1 — sync upstream, no island chain
_LOCAL_RPC = "http://127.0.0.1:8202"  # hub's own node — serves mesh + island


def _config(**over):
    base = {
        "blockchain_rpc_url": _LOCAL_RPC,
        "hub_blockchain_rpc_url": _HUB_PEER_RPC,
        "hub_discovery_url": "http://10.103.5.113",
    }
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def runner():
    return CliRunner()


class TestResolveChainRpcUrl:
    def test_explicit_rpc_url_wins_on_hub(self, monkeypatch):
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: True)
        monkeypatch.setattr(cross_mod, "get_config", lambda: _config())
        assert _resolve_chain_rpc_url("http://example:9999/rpc") == "http://example:9999"

    def test_hub_self_uses_local_node_not_peer_upstream(self, monkeypatch):
        """The #4939 repro: hub-self must not follow HUB_BLOCKCHAIN_RPC_URL to n1."""
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: True)
        monkeypatch.setattr(cross_mod, "get_config", lambda: _config())
        assert _resolve_chain_rpc_url(None) == _LOCAL_RPC

    def test_hub_self_honors_configured_local_rpc(self, monkeypatch):
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: True)
        monkeypatch.setattr(cross_mod, "get_config", lambda: _config(blockchain_rpc_url="http://10.103.5.113:8202"))
        assert _resolve_chain_rpc_url(None) == "http://10.103.5.113:8202"

    def test_follower_still_prefers_hub_rpc(self, monkeypatch):
        """Off-hub the local node cannot serve island chains — hub RPC stays."""
        follower_hub_rpc = "http://10.103.5.113:8202"
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: False)
        monkeypatch.setattr(cross_mod, "get_config", lambda: _config())
        monkeypatch.setattr(tx_mod, "get_config", lambda: _config())
        monkeypatch.setattr(tx_mod, "_hub_rpc_url", lambda: follower_hub_rpc)
        assert _resolve_chain_rpc_url(None) == follower_hub_rpc

    def test_follower_nonlocal_rpc_unchanged(self, monkeypatch):
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: False)
        cfg = _config(blockchain_rpc_url="http://10.0.0.9:8202")
        monkeypatch.setattr(cross_mod, "get_config", lambda: cfg)
        monkeypatch.setattr(tx_mod, "get_config", lambda: cfg)
        assert _resolve_chain_rpc_url(None) == "http://10.0.0.9:8202"


class TestConfirmReachesLocalOnHub:
    def test_confirm_uses_local_rpc_on_hub_self(self, runner, tmp_path, monkeypatch):
        """End-to-end shape of the player repro: confirm's HTTP client is
        built on the hub's local RPC, not the peer upstream."""
        (tmp_path / "w.json").write_text(json.dumps({"private_key": "0x" + "11" * 32}))
        monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
        monkeypatch.setattr(cross_mod, "is_hub_self", lambda: True)
        monkeypatch.setattr(cross_mod, "get_config", lambda: _config())
        monkeypatch.setattr(cross_mod, "_load_signing_wallet", lambda *a, **k: ("0x" + "22" * 20, "0x" + "11" * 32))
        client = mock.Mock()
        client.get = mock.Mock(return_value={"proof": "0xproof"})
        client.post = mock.Mock(return_value={"transfer_id": "0xt", "status": "confirmed"})
        with mock.patch.object(cross_mod, "AITBCHTTPClient", return_value=client) as ctor:
            result = runner.invoke(
                confirm,
                obj={"output_format": "table"},
                args=["--transfer-id", "0xtransfer", "--wallet", "w.json"],
            )
        assert result.exit_code == 0, result.output
        assert ctor.call_args.kwargs["base_url"] == _LOCAL_RPC
        client.get.assert_called_once()
        assert client.get.call_args.args[0].endswith("/rpc/bridge/transfer/0xtransfer/proof")
