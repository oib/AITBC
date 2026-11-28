"""#3267 — Agent(contract_config=…) must not raise NotImplementedError.

``ContractClient._load_contracts`` deliberately raises ``NotImplementedError``
(no real ABIs ship yet) with a comment saying ``agent.py`` catches it — but
the catch tuple didn't include it (it's a ``RuntimeError``, not an
``AITBCError``/``ImportError``/etc.), so passing ``contract_config`` crashed
the constructor in exactly the environment where contracts could work.
"""

import pytest

import aitbc_agent.contract_integration as ci
from aitbc_agent.agent import Agent
from aitbc_agent.contract_integration import ContractConfig


class _FakeProvider:
    def __init__(self, *args, **kwargs):
        pass


class _FakeWeb3:
    """Stands in for web3.Web3: any provider 'connects'."""

    HTTPProvider = _FakeProvider

    def __init__(self, provider):
        self.provider = provider

    def is_connected(self):
        return True


@pytest.fixture
def connected_web3(monkeypatch):
    monkeypatch.setattr(ci, "WEB3_AVAILABLE", True)
    monkeypatch.setattr(ci, "Web3", _FakeWeb3)
    monkeypatch.setattr(ci, "Contract", object)


def _config() -> ContractConfig:
    return ContractConfig(
        payment_processor="0xpp",
        agent_market="0xam",
        staking_contract="0xs",
        treasury_manager="0xt",
        network="mainnet",
        rpc_url="http://127.0.0.1:8545",
    )


def _agent() -> Agent:
    return Agent.create(name="t", agent_type="worker", capabilities={"compute_type": "inference"})


def test_contract_config_notimplemented_degrades(connected_web3, caplog):
    """web3 importable + RPC 'connected' → NIE is caught, agent builds."""
    import logging

    base = _agent()
    with caplog.at_level(logging.WARNING):
        agent = Agent(base.identity, base.capabilities, contract_config=_config())
    assert agent.contract_integration is None
    # Decisive: the caught error is the stub's NotImplementedError, not some
    # earlier AttributeError from the Web3 stub.
    assert "not implemented" in caplog.text


def test_contract_config_without_web3_still_degrades(monkeypatch):
    """The ImportError branch (no web3) keeps working — both environments."""
    monkeypatch.setattr(ci, "WEB3_AVAILABLE", False)
    base = _agent()
    agent = Agent(base.identity, base.capabilities, contract_config=_config())
    assert agent.contract_integration is None


def test_unrelated_contract_error_still_degrades(connected_web3, monkeypatch):
    """Other init failures (e.g. bad RPC answer shape) still log-and-continue."""
    monkeypatch.setattr(
        ci.ContractClient,
        "_connect",
        lambda self: (_ for _ in ()).throw(ValueError("boom")),
    )
    base = _agent()
    agent = Agent(base.identity, base.capabilities, contract_config=_config())
    assert agent.contract_integration is None
