"""#4951: ``aitbc bridge ledger`` wraps the #4881 node-RPC outbox routes.

Pins the command→route mapping, the ``confirm`` gate on the deliberate
mutations, and the ``--api-key``/env key resolution — the surface S97's
recovery legs need playable with ``aitbc`` only.
"""

from __future__ import annotations

import json
from unittest import mock

from click.testing import CliRunner

from aitbc_cli.commands.bridge import _outbox as outbox_mod
from aitbc_cli.commands.bridge._outbox import dead_letters, ledger, reconcile, requeue, resolve


def _client_mock() -> mock.Mock:
    client = mock.Mock()
    client.get = mock.Mock(return_value={"count": 0, "dead_letters": []})
    client.post = mock.Mock(return_value={"ok": True})
    return client


def _invoke(command, args, client):
    runner = CliRunner()
    with (
        mock.patch.object(outbox_mod, "AITBCHTTPClient", return_value=client) as ctor,
        mock.patch.object(outbox_mod, "_resolve_rpc_api_key", return_value="test-key") as key_resolver,
    ):
        result = runner.invoke(command, args=args, obj={"output_format": "json"})
    return result, ctor, key_resolver


def test_ledger_group_registers_all_four_commands():
    assert set(ledger.commands) == {"dead-letters", "requeue", "resolve", "reconcile"}


def test_dead_letters_gets_outbox_route_with_limit():
    client = _client_mock()
    result, ctor, _ = _invoke(
        dead_letters,
        ["--limit", "50", "--rpc-url", "http://node1.example:8202/rpc", "--api-key", "k"],
        client,
    )
    assert result.exit_code == 0, result.output
    ctor.assert_called_once_with(base_url="http://node1.example:8202/rpc", timeout=30, api_key="test-key")
    client.get.assert_called_once_with("/bridge/ledger/outbox/dead-letter", params={"limit": 50})
    assert json.loads(result.stdout)["count"] == 0


def test_requeue_without_confirm_never_calls_the_route():
    client = _client_mock()
    result, ctor, _ = _invoke(requeue, ["--dead-id", "7", "--rpc-url", "http://h:8202/rpc"], client)
    assert result.exit_code != 0
    assert "--confirm" in result.output
    ctor.assert_not_called()
    client.post.assert_not_called()


def test_requeue_confirm_posts_confirm_true():
    client = _client_mock()
    result, _, _ = _invoke(requeue, ["--dead-id", "7", "--confirm", "--rpc-url", "http://h:8202/rpc"], client)
    assert result.exit_code == 0, result.output
    client.post.assert_called_once_with("/bridge/ledger/outbox/dead-letter/7/requeue", json={"confirm": True})


def test_resolve_confirm_posts_write_off_with_reason():
    client = _client_mock()
    result, _, _ = _invoke(
        resolve,
        ["--dead-id", "9", "--reason", "ledger already terminal", "--confirm", "--rpc-url", "http://h:8202/rpc"],
        client,
    )
    assert result.exit_code == 0, result.output
    client.post.assert_called_once_with(
        "/bridge/ledger/outbox/dead-letter/9/resolve",
        json={"resolution": "write_off", "reason": "ledger already terminal", "confirm": True},
    )


def test_resolve_without_confirm_never_calls_the_route():
    client = _client_mock()
    result, ctor, _ = _invoke(resolve, ["--dead-id", "9", "--rpc-url", "http://h:8202/rpc"], client)
    assert result.exit_code != 0
    assert "--confirm" in result.output
    ctor.assert_not_called()


def test_reconcile_posts_query_string():
    client = _client_mock()
    client.post = mock.Mock(return_value={"checked_transfers": 0, "truncated": False})
    result, _, _ = _invoke(
        reconcile,
        ["--limit", "50", "--timeout-seconds", "90", "--rpc-url", "http://h:8202/rpc"],
        client,
    )
    assert result.exit_code == 0, result.output
    (endpoint,), _ = client.post.call_args
    assert endpoint.startswith("/bridge/ledger/reconcile?")
    assert "limit=50" in endpoint and "timeout_seconds=90" in endpoint


def test_api_key_resolution_failure_aborts_before_http():
    client = _client_mock()
    runner = CliRunner()
    with (
        mock.patch.object(outbox_mod, "AITBCHTTPClient", return_value=client) as ctor,
        mock.patch.object(outbox_mod, "_resolve_rpc_api_key", side_effect=__import__("click").UsageError("no key")),
    ):
        result = runner.invoke(dead_letters, args=["--rpc-url", "http://h:8202/rpc"], obj={"output_format": "json"})
    assert result.exit_code != 0
    ctor.assert_not_called()
    client.get.assert_not_called()


def test_route_error_surfaces_server_detail():
    import httpx

    client = _client_mock()
    request = httpx.Request("POST", "http://h:8202/rpc/bridge/ledger/outbox/dead-letter/7/requeue")
    response = httpx.Response(404, request=request, json={"detail": "'no dead-letter row id=7'"})
    client.post = mock.Mock(side_effect=httpx.HTTPStatusError("404", request=request, response=response))
    result, _, _ = _invoke(requeue, ["--dead-id", "7", "--confirm", "--rpc-url", "http://h:8202/rpc"], client)
    assert result.exit_code != 0
    assert "no dead-letter row" in result.output
