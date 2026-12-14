"""``aitbc node chain start|stop`` lifecycle (#4683, supersedes the #2534
fail-clearly stubs).

The node RPC has served ``POST /rpc/chains/start|stop`` since v0.6.4
(MultiChainManager) — the ``node chain`` spelling now calls it, same as
``aitbc blockchain start|stop``. These pins cover the wiring: correct
endpoint/payload, success and refusal paths, and a clear non-zero abort
when no node answers.
"""

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


class _FakeClient:
    def __init__(self, result=None, error=None):
        self.result = result if result is not None else {"success": True, "chain_id": "side-1"}
        self.error = error
        self.calls = []
        self.closed = False

    def post(self, path, json=None):
        self.calls.append((path, json))
        if self.error is not None:
            raise self.error
        return self.result

    def close(self):
        self.closed = True


def _patch_client(monkeypatch, client):
    import sys

    bridge_mod = sys.modules["aitbc_cli.commands.node.bridge"]
    monkeypatch.setattr(bridge_mod, "_rpc_client", lambda rpc_url: client)


def test_chain_start_posts_to_node_rpc(runner, monkeypatch):
    from aitbc_cli.commands.node import node

    client = _FakeClient()
    _patch_client(monkeypatch, client)
    result = runner.invoke(
        node,
        ["chain", "start", "--chain-id", "side-1", "--chain-type", "bilateral"],
        obj={"output": "table", "rpc_url": "http://node.test:8202"},
    )
    assert result.exit_code == 0, result.output
    assert client.calls == [("/rpc/chains/start", {"chain_id": "side-1", "chain_type": "bilateral"})]
    assert client.closed
    assert "started successfully" in result.output


def test_chain_stop_posts_to_node_rpc(runner, monkeypatch):
    from aitbc_cli.commands.node import node

    client = _FakeClient(result={"success": True, "chain_id": "side-1"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(
        node,
        ["chain", "stop", "--chain-id", "side-1"],
        obj={"output": "table", "rpc_url": "http://node.test:8202"},
    )
    assert result.exit_code == 0, result.output
    assert client.calls == [("/rpc/chains/stop", {"chain_id": "side-1"})]
    assert "stopped successfully" in result.output


def test_chain_start_refusal_is_nonzero(runner, monkeypatch):
    """success=false (e.g. chain already exists) must not print success."""
    from aitbc_cli.commands.node import node

    client = _FakeClient(result={"success": False, "chain_id": "side-1", "message": "already exists"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(
        node,
        ["chain", "start", "--chain-id", "side-1"],
        obj={"output": "table", "rpc_url": "http://node.test:8202"},
    )
    assert result.exit_code != 0
    assert "started successfully" not in result.output
    assert "already exists" in result.output


def test_chain_start_unreachable_aborts(runner, monkeypatch):
    """No node answering → non-zero, names the URL, no success text."""
    from aitbc_cli.commands.node import node
    from aitbc_cli.utils.http_client import NetworkError

    client = _FakeClient(error=NetworkError("connection refused"))
    _patch_client(monkeypatch, client)
    result = runner.invoke(
        node,
        ["chain", "start", "--chain-id", "side-1"],
        obj={"output": "table", "rpc_url": "http://127.0.0.1:1"},
    )
    assert result.exit_code != 0
    assert "started successfully" not in result.output
    assert "127.0.0.1:1" in result.output
