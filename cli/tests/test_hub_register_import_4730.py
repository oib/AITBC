"""#4730 NODE-HUB-REGISTER-IMPORT-1: `node hub register|unregister` must name
the missing package when aitbc_chain is not importable, instead of surfacing
a bare ``No module named 'aitbc_chain'``.
"""

import sys

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.node import node


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for var in ("ISLAND_ID", "ISLAND_NAME"):
        monkeypatch.delenv(var, raising=False)
    # Deterministic missing keystore regardless of host state.
    monkeypatch.setenv("AITBC_VALIDATOR_KEYSTORE", str(tmp_path / "no-such-keystore.json"))


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def no_aitbc_chain(monkeypatch):
    """Make ``import aitbc_chain...`` raise ImportError like a venv without
    the .pth does. Every dotted name needs a None entry — a cached
    ``aitbc_chain.network.hub_discovery`` in sys.modules would otherwise
    satisfy the ``from`` import without consulting the parent."""
    for name in (
        "aitbc_chain",
        "aitbc_chain.network",
        "aitbc_chain.network.hub_discovery",
        "aitbc_chain.network.hub_manager",
    ):
        monkeypatch.setitem(sys.modules, name, None)


def test_register_names_missing_package(runner, no_aitbc_chain):
    result = runner.invoke(
        node,
        obj={},
        args=["hub", "register", "--public-address", "1.2.3.4", "--island-id", "i1"],
    )
    assert result.exit_code != 0
    assert "aitbc_chain" in result.output
    assert "blockchain-node package" in result.output
    assert "No module named" not in result.output
    assert "Traceback" not in result.output


def test_unregister_names_missing_package(runner, no_aitbc_chain):
    result = runner.invoke(node, obj={}, args=["hub", "unregister", "--island-id", "i1"])
    assert result.exit_code != 0
    assert "aitbc_chain" in result.output
    assert "blockchain-node package" in result.output
    assert "No module named" not in result.output
    assert "Traceback" not in result.output
