"""#4658: ``wallet stake`` must not fabricate ``remaining_balance: "0"``.

The node queues a STAKE_LOCK applied in the next block and no longer returns
a post-stake balance, so the CLI's ``result.get("remaining_balance") or 0``
printed a made-up zero that read as a drained wallet. The key is emitted
only when the node actually returns one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from unittest.mock import patch

import aitbc_cli.utils.chain_id as chain_id_mod
from aitbc_cli.commands.wallet import wallet


def _write_wallet(tmp_path: Path) -> Path:
    wallet_file = tmp_path / "stakewallet.json"
    wallet_file.write_text(
        json.dumps(
            {
                "address": "0x08aB1234567890abcdef1234567890abcdef1234",
                "private_key": "0x" + "11" * 32,
                "encrypted": False,
            }
        )
    )
    return wallet_file


def _fake_client(post_data):
    class _FakeClient:
        def __init__(self, base_url: str = "", **kwargs):
            self.base_url = base_url

        def get(self, endpoint: str, **kwargs):
            return {"nonce": 7}

        def post(self, endpoint: str, json=None, **kwargs):
            return post_data

    return _FakeClient


_STAKE_RESULT = {
    "success": True,
    "stake_id": "stk-1",
    "address": "0x08ab1234567890abcdef1234567890abcdef1234",
    "amount": 100000000,
    "chain_id": "ait-test",
    "locked_until": "2027-01-01T00:00:00+00:00",
    "status": "active",
    "transaction_hash": "0xabc123",
    "message": "Stake lock submitted to mempool",
}


@pytest.fixture
def runner():
    return CliRunner()


def _invoke_stake(runner, tmp_path, monkeypatch, post_data):
    wallet_path = _write_wallet(tmp_path)
    monkeypatch.setenv("CHAIN_ID", "ait-test")
    with (
        patch_chain_lookup(),
        patch("aitbc_cli.commands.wallet.staking.AITBCHTTPClient", _fake_client(post_data)),
    ):
        return runner.invoke(
            wallet,
            [
                "--wallet-path",
                str(wallet_path),
                "stake",
                "--amount",
                "1",
                "--duration",
                "1",
                "--rpc-url",
                "http://node:8202",
            ],
            obj={"output_format": "json"},
        )


def patch_chain_lookup():
    return patch.object(chain_id_mod, "get_chain_id", side_effect=lambda *a, **k: "ait-test")


def test_stake_omits_remaining_balance_when_node_returns_none(runner, tmp_path, monkeypatch):
    """No fabricated '0': the wallet still holds its balance."""
    result = _invoke_stake(runner, tmp_path, monkeypatch, dict(_STAKE_RESULT))
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert "remaining_balance" not in body
    assert body["transaction_hash"] == "0xabc123"


def test_stake_reports_remaining_balance_when_node_returns_one(runner, tmp_path, monkeypatch):
    """A real node-supplied value still flows through unchanged."""
    data = dict(_STAKE_RESULT, remaining_balance=125360819)
    result = _invoke_stake(runner, tmp_path, monkeypatch, data)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    from aitbc.utils.units import units_to_ait

    assert body["remaining_balance"] == str(units_to_ait(125360819))
