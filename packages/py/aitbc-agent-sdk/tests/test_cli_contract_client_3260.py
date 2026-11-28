"""#3260 — CLIContractClient must refuse, not fake success.

Pre-fix it ran ``python3 /opt/aitbc/cli/unified_cli.py contract call`` (a
script that exists on no host) with flags the real ``aitbc contract call``
does not accept, returned a synthesized ``cli-<method>-<time>`` hash, and
``wait_for_transaction`` reported ``status: success`` for any hash. Every
contract operation appeared to succeed while never reaching the chain.
The client now refuses with ``NotImplementedError`` — the same contract
``ContractClient`` uses until real ABIs ship — and ``agent.py`` catches it.
"""

import inspect
import logging

import pytest

import aitbc_agent.cli_contract_client as cli_mod
from aitbc_agent.agent import Agent
from aitbc_agent.cli_contract_client import CLIContractClient
from aitbc_agent.contract_integration import ContractConfig, create_agent_contract_integration


def _config(use_cli: bool = True) -> ContractConfig:
    return ContractConfig(
        payment_processor="0xpp",
        agent_market="0xam",
        staking_contract="0xs",
        treasury_manager="0xt",
        cross_chain_atomic_swap="0xswap",
        use_cli=use_cli,
        network="mainnet",
        rpc_url="http://127.0.0.1:8545",
    )


def _agent() -> Agent:
    return Agent.create(name="t", agent_type="worker", capabilities={"compute_type": "inference"})


def test_constructor_refuses():
    with pytest.raises(NotImplementedError, match="not implemented"):
        CLIContractClient(_config())


def test_send_transaction_refuses():
    client = CLIContractClient.__new__(CLIContractClient)
    with pytest.raises(NotImplementedError, match="not implemented"):
        import asyncio

        asyncio.run(client.send_transaction("staking_contract", "stake", 1, 2))


def test_wait_for_transaction_refuses():
    client = CLIContractClient.__new__(CLIContractClient)
    with pytest.raises(NotImplementedError, match="not implemented"):
        import asyncio

        asyncio.run(client.wait_for_transaction("never-sent"))


def test_factory_use_cli_refuses():
    with pytest.raises(NotImplementedError, match="not implemented"):
        create_agent_contract_integration(config=_config(use_cli=True))


def test_agent_with_use_cli_config_degrades(caplog):
    """agent.py catches the refusal and runs without contract integration."""
    base = _agent()
    with caplog.at_level(logging.WARNING):
        agent = Agent(base.identity, base.capabilities, contract_config=_config(use_cli=True))
    assert agent.contract_integration is None
    assert "not implemented" in caplog.text


def test_no_dead_cli_path_in_source():
    """The nonexistent script must not be invoked and no hash synthesized."""
    src = inspect.getsource(cli_mod)
    assert '"/opt/aitbc/cli/unified_cli.py"' not in src  # dead script path
    assert "subprocess" not in src
    assert 'return f"cli-' not in src  # synthesized tx-hash prefix
