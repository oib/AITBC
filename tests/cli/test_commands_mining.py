"""
Mining Commands Tests
Tests for mining CLI commands

Converted from skipped stubs to functional tests using the shared CLI mock
fixtures (see ``tests/fixtures/cli_mocks.py`` and ``tests/cli/conftest.py``).
"""

import json
from unittest.mock import patch

import pytest
from eth_keys import keys

# A real secp256k1 key so load_wallet_for_payment's derived-address check and
# the request signature are exercised end to end (#4761).
_PRIVATE_KEY = "11" * 32
_ADDRESS = keys.PrivateKey(bytes.fromhex(_PRIVATE_KEY)).public_key.to_checksum_address()


class TestMiningCommands:
    """Test mining command group"""

    def test_mining_group_exists(self):
        """Test that mining command group exists"""
        from aitbc_cli.commands.mining import mining

        assert mining is not None
        assert hasattr(mining, "name")

    def test_mining_group_name(self):
        """Test mining group name"""
        from aitbc_cli.commands.mining import mining

        assert mining.name == "mining"

    def test_mining_group_has_start_subcommand(self):
        """The ``start`` subcommand is registered on the mining group."""
        from aitbc_cli.commands.mining import mining

        assert "start" in mining.commands

    def test_mining_group_has_stop_subcommand(self):
        """The ``stop`` subcommand is registered on the mining group."""
        from aitbc_cli.commands.mining import mining

        assert "stop" in mining.commands

    def test_mining_group_has_status_subcommand(self):
        """The ``status`` subcommand is registered on the mining group."""
        from aitbc_cli.commands.mining import mining

        assert "status" in mining.commands

    def test_mining_group_has_list_subcommand(self):
        """The ``list`` subcommand is registered on the mining group."""
        from aitbc_cli.commands.mining import mining

        assert "list" in mining.commands

    @pytest.fixture
    def wallet_keystore(self, tmp_path):
        """A keystore dir holding one signing wallet, patched into the mining commands."""
        wallet_dir = tmp_path / "wallets"
        wallet_dir.mkdir()
        (wallet_dir / "default.json").write_text(json.dumps({"address": _ADDRESS, "private_key": _PRIVATE_KEY}))
        with patch("aitbc_cli.commands.mining._keystore_dirs", lambda: [wallet_dir]):
            yield wallet_dir

    @patch("aitbc_cli.commands.mining.AITBCHTTPClient")
    def test_mining_stop_command(self, mock_http_class, runner, mock_blockchain_rpc, wallet_keystore):
        """``mining stop`` stops mining via the mocked RPC."""
        mock_client = mock_http_class.return_value
        mock_client.post.return_value = {"status": "stopped"}
        mock_client.get.return_value = {"chain_id": "test-chain"}

        from aitbc_cli.commands.mining import mining

        result = runner.invoke(mining, ["stop"])

        assert result.exit_code == 0, result.output
        mock_client.post.assert_called_once()
        assert "/rpc/mining/stop" in mock_client.post.call_args[0][0]

    @staticmethod
    def _get_dispatch(mining_result):
        """client.get side_effect: /rpc/info answers the chain id the signature
        binds (#3073); the mining route answers its own payload."""

        def _get(path, params=None, headers=None):
            if path == "/rpc/info":
                return {"chain_id": "test-chain"}
            return mining_result

        return _get

    @patch("aitbc_cli.commands.mining.AITBCHTTPClient")
    def test_mining_status_command(self, mock_http_class, runner, mock_blockchain_rpc, wallet_keystore):
        """``mining status`` returns mining status from the mocked RPC."""
        mock_client = mock_http_class.return_value
        mock_client.get.side_effect = self._get_dispatch({"enabled": True, "threads": 4, "hash_rate": 1000})

        from aitbc_cli.commands.mining import mining

        result = runner.invoke(mining, ["status"])

        assert result.exit_code == 0, result.output
        assert "/rpc/mining/status" in [c.args[0] for c in mock_client.get.call_args_list]

    @patch("aitbc_cli.commands.mining.AITBCHTTPClient")
    def test_mining_list_command(self, mock_http_class, runner, mock_blockchain_rpc, wallet_keystore):
        """``mining list`` lists active miners from the mocked RPC."""
        mock_client = mock_http_class.return_value
        mock_client.get.side_effect = self._get_dispatch({"miners": [{"address": _ADDRESS, "threads": 2}]})

        from aitbc_cli.commands.mining import mining

        result = runner.invoke(mining, ["list"])

        assert result.exit_code == 0, result.output
        assert "/rpc/mining/miners" in [c.args[0] for c in mock_client.get.call_args_list]

    @patch("aitbc_cli.commands.mining.AITBCHTTPClient")
    def test_mining_start_command_with_wallet(self, mock_http_class, runner, mock_blockchain_rpc, tmp_path):
        """``mining start`` starts mining with a wallet file."""
        # Create a temporary wallet file holding a usable signing key (#4761)
        wallet_dir = tmp_path / "wallets"
        wallet_dir.mkdir()
        wallet_file = wallet_dir / "testwallet.json"
        wallet_file.write_text(json.dumps({"address": _ADDRESS, "private_key": _PRIVATE_KEY}))

        mock_client = mock_http_class.return_value
        mock_client.post.return_value = {"status": "started"}
        mock_client.get.return_value = {"chain_id": "test-chain"}

        from aitbc_cli.commands.mining import mining

        with patch("aitbc_cli.commands.mining._keystore_dirs", lambda: [wallet_dir]):
            result = runner.invoke(mining, ["start", "--wallet-name", "testwallet", "--threads", "2"])

        assert result.exit_code == 0, result.output
        mock_client.post.assert_called_once()
        assert "/rpc/mining/start" in mock_client.post.call_args[0][0]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
