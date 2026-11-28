"""#3259 pins: no genesis credential defaults in the agent-sdk.

- CLIContractClient must never append the fleet genesis keystore password
  file to contract-call argv, and must not accept an unusable private_key
- host_market_ipfs (sync+async) must require an explicit wallet — "genesis"
  is not a safe default payer identity
"""

import asyncio
import inspect
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aitbc_agent.cli_contract_client import CLIContractClient  # noqa: E402
from aitbc_agent.ipfs import IPFSOperations  # noqa: E402


def _config() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        cross_chain_atomic_swap="0xSwap",
        payment_processor="0xPay",
        agent_market="0xMarket",
        staking_contract="0xStake",
    )


class TestCLIContractClient:
    def test_no_genesis_password_file_in_argv(self):
        cmd = CLIContractClient._build_cli_command("0xAddr", "method", "[]")
        assert "--password-file" not in cmd
        assert not any("genesis" in part for part in cmd)

    def test_constructor_takes_no_private_key(self):
        params = list(inspect.signature(CLIContractClient.__init__).parameters)
        assert "private_key" not in params
        # and it still constructs with just a config
        client = CLIContractClient(_config())
        assert client.contracts["payment_processor"] == "0xPay"

    def test_password_file_path_absent_from_source(self):
        import aitbc_agent.cli_contract_client as mod

        source = Path(mod.__file__).read_text()
        assert ".genesis_password" not in source
        assert "password-file" not in source
        assert "password_file" not in source


class TestHostMarketIpfsWallet:
    def _ops(self) -> IPFSOperations:
        ops = IPFSOperations(cli_path="aitbc")
        ops.executor = MagicMock()
        ops.executor.execute_command = MagicMock(return_value={"success": True, "data": {}})
        ops.executor.execute_command_async = AsyncMock(return_value={"success": True, "data": {}})
        return ops

    def test_sync_requires_wallet(self):
        ops = self._ops()
        with pytest.raises(ValueError, match="wallet"):
            ops.host_market_ipfs("offer1", "QmCid")
        ops.executor.execute_command.assert_not_called()

    def test_async_requires_wallet(self):
        ops = self._ops()

        async def _run():
            with pytest.raises(ValueError, match="wallet"):
                await ops.host_market_ipfs_async("offer1", "QmCid")

        asyncio.run(_run())
        ops.executor.execute_command_async.assert_not_called()

    def test_explicit_wallet_reaches_argv(self):
        ops = self._ops()
        ops.host_market_ipfs("offer1", "QmCid", wallet="provider-wallet")
        command = ops.executor.execute_command.call_args[0][0]
        assert command == ["market", "--wallet", "provider-wallet", "host"]
        assert "genesis" not in command

    def test_async_explicit_wallet_reaches_argv(self):
        ops = self._ops()

        async def _run():
            await ops.host_market_ipfs_async("offer1", "QmCid", wallet="provider-wallet")

        asyncio.run(_run())
        command = ops.executor.execute_command_async.call_args[0][0]
        assert command == ["market", "--wallet", "provider-wallet", "host"]
