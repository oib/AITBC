"""#4786 CLI-BRIDGE-VALIDATORS-READ-1: ``aitbc bridge validators``.

S88 step 1 checked each chain's registered validator set with a raw
``curl <rpc>/bridge/validators/<chain_id>`` — the CLI had
``register-validator`` and ``security-status`` but no read for the set
under an arbitrary chain id. The command wraps the existing
``BridgeClient.get_validator_set``; these pins cover the argument
passthrough (chain id + optional epoch), the output shape, and the
ops-error abort.
"""

from __future__ import annotations

import json
from unittest import mock

import httpx
import pytest
from click.testing import CliRunner

from aitbc_cli.commands import bridge as bridge_pkg
from aitbc_cli.commands.bridge._service import validators


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _client(return_value=None, exc=None) -> mock.Mock:
    client = mock.Mock()
    client.__aenter__ = mock.AsyncMock(return_value=client)
    client.__aexit__ = mock.AsyncMock(return_value=None)
    if exc is not None:
        client.get_validator_set = mock.AsyncMock(side_effect=exc)
    else:
        client.get_validator_set = mock.AsyncMock(return_value=return_value)
    return client


VSET = {
    "success": True,
    "chain_id": "bc-2-island-1",
    "epoch": 0,
    "threshold": 2,
    "total": 2,
    "validators": [
        {
            "address": "0xHub1",
            "public_key": "0xPub1",
            "is_active": True,
            "registered_at": "2026-10-28T00:00:00+00:00",
        },
        {
            "address": "0xNode1",
            "public_key": "0xPub2",
            "is_active": True,
            "registered_at": "2026-10-28T00:00:01+00:00",
        },
    ],
}


def test_validators_lists_set_for_chain(runner):
    client = _client(return_value=VSET)
    with mock.patch.object(bridge_pkg, "_get_bridge_client", return_value=client):
        result = runner.invoke(
            validators,
            args=["--chain-id", "bc-2-island-1", "--rpc-url", "http://prod:8202/rpc"],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output
    client.get_validator_set.assert_awaited_once_with("bc-2-island-1", None)
    body = json.loads(result.output[result.output.index("{") :])
    assert body["chain_id"] == "bc-2-island-1"
    assert body["total"] == 2
    assert [v["address"] for v in body["validators"]] == ["0xHub1", "0xNode1"]


def test_validators_epoch_passthrough(runner):
    client = _client(return_value={**VSET, "epoch": 3})
    with mock.patch.object(bridge_pkg, "_get_bridge_client", return_value=client):
        result = runner.invoke(
            validators,
            args=["--chain-id", "bc-2", "--epoch", "3", "--rpc-url", "http://prod:8202/rpc"],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output
    client.get_validator_set.assert_awaited_once_with("bc-2", 3)


def test_validators_empty_set_is_still_success(runner):
    """A chain with no registered set answers total=0 + message — the
    node's positive empty answer, printed as data (exit 0)."""
    empty = {
        "success": True,
        "chain_id": "bc-2",
        "epoch": 0,
        "threshold": 3,
        "total": 0,
        "validators": [],
        "message": "No validators registered for this chain",
    }
    client = _client(return_value=empty)
    with mock.patch.object(bridge_pkg, "_get_bridge_client", return_value=client):
        result = runner.invoke(
            validators,
            args=["--chain-id", "bc-2", "--rpc-url", "http://prod:8202/rpc"],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output[result.output.index("{") :])
    assert body["total"] == 0
    assert body["validators"] == []


def test_validators_ops_error_aborts(runner):
    request = httpx.Request("GET", "http://prod:8202/rpc/bridge/validators/bc-2")
    response = httpx.Response(503, request=request, json={"detail": "bridge module not available"})
    client = _client(exc=httpx.HTTPStatusError("Server error", request=request, response=response))
    with mock.patch.object(bridge_pkg, "_get_bridge_client", return_value=client):
        result = runner.invoke(
            validators,
            args=["--chain-id", "bc-2", "--rpc-url", "http://prod:8202/rpc"],
        )
    assert result.exit_code != 0
    assert "Failed to get bridge validator set" in result.output
