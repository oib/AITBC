"""
CLI-based contract client for AITBC
Provides the same interface as ContractClient but uses CLI commands
"""

from typing import Any

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


def set_logger(log):
    global logger
    logger = log


class CLIContractClient:
    """Contract client that uses AITBC CLI instead of Web3.

    Refuses at construction (#3260). The previous implementation ran
    ``python3 /opt/aitbc/cli/unified_cli.py contract call`` — a script that
    exists on no host — with flags the real ``aitbc contract call`` does
    not accept, built non-JSON params, returned a synthesized
    ``cli-<method>-<time>`` "tx hash", and ``wait_for_transaction``
    reported ``status: success`` for any hash without checking anything.
    Every on-chain operation through this client therefore appeared to
    succeed while never reaching the chain.

    There is still no honest path to implement: the installed CLI's
    ``contract call`` only reads the node-local contract registry
    (``cli/aitbc_cli/commands/contract.py``) and no RPC route submits
    arbitrary contract method calls — the same reason ``ContractClient``
    refuses until real ABIs ship. ``agent.py`` catches
    :class:`NotImplementedError` and runs without contract integration.
    """

    _REFUSAL = (
        "CLI-based contract calls are not implemented: the aitbc CLI exposes "
        "no contract-write path ('aitbc contract call' reads the node-local "
        "registry only) and no RPC route submits arbitrary contract calls. "
        "Use ContractClient once real contract ABIs ship."
    )

    def __init__(self, config):
        raise NotImplementedError(self._REFUSAL)

    async def send_transaction(self, contract_name: str, method_name: str, *args: Any, **kwargs: Any) -> str:
        """Send transaction via CLI — refused, see class docstring."""
        raise NotImplementedError(self._REFUSAL)

    async def wait_for_transaction(self, tx_hash: str, timeout: int = 120) -> dict[str, Any]:
        """Wait for transaction — refused, see class docstring."""
        raise NotImplementedError(self._REFUSAL)
