"""#4962: ``aitbc node mempool seed`` wraps the gated outbox-seed route.

Pins the command→route mapping, the ``--confirm`` gate (the deliberate-action
contract, same as ``requeue``), ``--content`` JSON parsing, and that a
non-dict payload is refused client-side before any RPC call.
"""

from __future__ import annotations

import importlib
import json
from unittest import mock

from click.testing import CliRunner

import aitbc_cli.commands.node as node_pkg

# ``node.mempool`` resolves to the click Group; the command module lives in
# sys.modules under the same dotted name.
mempool_mod = importlib.import_module("aitbc_cli.commands.node.mempool")

SEED = node_pkg.mempool.commands["seed"]
TX_HASH = "0x" + "ab" * 32


def _client_mock() -> mock.Mock:
    client = mock.Mock()
    client.post = mock.Mock(return_value={"tx_hash": TX_HASH, "seeded": True, "content_source": "explicit"})
    return client


def _invoke(args, client):
    runner = CliRunner()
    with mock.patch.object(mempool_mod, "_rpc_client_for", return_value=("http://node:8202/rpc", client)):
        return runner.invoke(SEED, args=args, obj={"output": "json"})


def test_seed_without_confirm_never_calls_the_route():
    client = _client_mock()
    result = _invoke([TX_HASH], client)
    assert result.exit_code != 0
    assert "--confirm" in result.output
    client.post.assert_not_called()


def test_seed_posts_tx_hash_and_confirm():
    client = _client_mock()
    result = _invoke([TX_HASH, "--confirm", "--chain-id", "aitbc-local-1", "--node-url", "http://n:8202/rpc"], client)
    assert result.exit_code == 0, result.output
    client.post.assert_called_once_with(
        "/rpc/mempool/requeue/outbox/seed",
        json={"tx_hash": TX_HASH, "confirm": True, "chain_id": "aitbc-local-1"},
    )
    assert json.loads(result.stdout)["seeded"] is True


def test_seed_with_content_and_error_label():
    client = _client_mock()
    content = {"tx_hash": TX_HASH, "type": "TRANSFER", "fee": 1}
    result = _invoke(
        [TX_HASH, "--confirm", "--content", json.dumps(content), "--error", "drill"],
        client,
    )
    assert result.exit_code == 0, result.output
    body = client.post.call_args.kwargs["json"]
    assert body["content"] == content
    assert body["error"] == "drill"
    assert body["confirm"] is True


def test_seed_rejects_invalid_json_content():
    client = _client_mock()
    result = _invoke([TX_HASH, "--confirm", "--content", "{not json"], client)
    assert result.exit_code != 0
    client.post.assert_not_called()


def test_seed_rejects_non_object_content():
    client = _client_mock()
    result = _invoke([TX_HASH, "--confirm", "--content", "[1,2,3]"], client)
    assert result.exit_code != 0
    client.post.assert_not_called()
