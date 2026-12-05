"""AUDIT-CLI-CHAIN-LIFECYCLE-STUBS-1 (#4128): ``aitbc blockchain add`` and
``remove`` reported success while ``_add_chain_to_node`` /
``_remove_chain_from_node`` only logged — no node endpoint exists to attach
or detach a hosted chain. They must fail clearly ("not implemented",
non-zero exit), the same convention as #2534. ``create`` died client-side
because ``genesis_block.dict()`` leaves datetime objects that httpx's JSON
encoder cannot serialize; the payload must be JSON-safe.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.chain as chain_mod
from aitbc_cli.commands.chain import chain
from aitbc_cli.core import chain_manager as cm_mod
from aitbc_cli.core.chain_manager import ChainManager
from aitbc_cli.core.config import MultiChainConfig, NodeConfig
from aitbc_cli.models.chain import (
    ChainType,
    ConsensusAlgorithm,
    ConsensusConfig,
    GenesisBlock,
)


def _config() -> MultiChainConfig:
    return MultiChainConfig(nodes={"n1": NodeConfig(id="n1", endpoint="http://127.0.0.1:9")})


def _genesis_block() -> GenesisBlock:
    from datetime import datetime

    return GenesisBlock(
        chain_id="c-1",
        chain_type=ChainType.MAIN,
        purpose="test",
        name="t",
        timestamp=datetime(2026, 12, 5, 12, 0, 0),
        consensus=ConsensusConfig(algorithm=ConsensusAlgorithm.POA),
        state_root="0x00",
        hash="0x01",
    )


def test_add_chain_to_node_fails_not_implemented():
    manager = ChainManager(_config())

    async def _fake_info(chain_id, detailed=False, metrics=False):
        return SimpleNamespace(id=chain_id)

    manager.get_chain_info = _fake_info  # type: ignore[method-assign]
    with pytest.raises(NotImplementedError, match="not implemented"):
        asyncio.run(manager.add_chain_to_node("c-1", "n1"))


def test_remove_chain_from_node_fails_not_implemented():
    manager = ChainManager(_config())
    with pytest.raises(NotImplementedError, match="not implemented"):
        asyncio.run(manager.remove_chain_from_node("c-1", "n1"))


def test_create_chain_payload_is_json_serializable(monkeypatch):
    """The POST body must survive httpx's json encoder — datetime → ISO str."""
    captured = {}

    class _FakeClient:
        def __init__(self, node_config):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def create_chain(self, payload):
            captured["payload"] = payload
            return "chain-new-1"

    monkeypatch.setattr(cm_mod, "NodeClient", _FakeClient)
    manager = ChainManager(_config())
    asyncio.run(manager._create_chain_on_node("n1", _genesis_block()))

    payload = captured["payload"]
    json.dumps(payload)  # must not raise TypeError on datetime
    assert isinstance(payload["timestamp"], str)


def test_cli_add_reports_not_implemented(monkeypatch):
    class _FakeManager:
        def __init__(self, config):
            pass

        async def add_chain_to_node(self, chain_id, node_id):
            raise NotImplementedError("blockchain add is not implemented: no node endpoint exists")

    monkeypatch.setattr(chain_mod, "load_multichain_config", lambda: object())
    monkeypatch.setattr(chain_mod, "ChainManager", _FakeManager)

    result = CliRunner().invoke(chain, obj={"output_format": "table"}, args=["add", "--chain-id", "c1", "--node-id", "n1"])
    assert result.exit_code != 0
    assert "not implemented" in result.output
    assert "added to node" not in result.output


def test_cli_remove_reports_not_implemented(monkeypatch):
    class _FakeManager:
        def __init__(self, config):
            pass

        async def remove_chain_from_node(self, chain_id, node_id, migrate):
            raise NotImplementedError("blockchain remove is not implemented: no node endpoint exists")

    monkeypatch.setattr(chain_mod, "load_multichain_config", lambda: object())
    monkeypatch.setattr(chain_mod, "ChainManager", _FakeManager)

    result = CliRunner().invoke(chain, obj={"output_format": "table"}, args=["remove", "--chain-id", "c1", "--node-id", "n1"])
    assert result.exit_code != 0
    assert "not implemented" in result.output
    assert "removed from node" not in result.output
