"""#4876 CLI-AGENTSTAKE-RAW-UNITS-1 pins — agent-staking amounts display in AIT.

The node returns stake amounts in base units (36,000,000 = 1 AIT); the CLI
must render AIT for humans (``5 AIT``) and plain AIT decimals for ``--json``
while the signed wire body stays in base units. Covers ``stake`` and ``add``
(the row's done_when) plus the shared transform used by ``unbond``/
``complete``.
"""

import json

import pytest
from click.testing import CliRunner
from eth_account import Account

from aitbc_cli.commands import agent_staking as agent_staking_mod
from aitbc_cli.utils import signed_rpc


@pytest.fixture
def operator_wallet():
    account = Account.create()
    return account.address, "0x" + account.key.hex(), "test-wallet"


class _FakeClient:
    """Returns a canned node result for the signed POST."""

    result: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    def post(self, path, json=None):
        return dict(self.result)


def _invoke(command, args, operator_wallet, monkeypatch, result):
    monkeypatch.setenv("CHAIN_ID", "ait-test")
    _FakeClient.result = result
    monkeypatch.setattr(signed_rpc, "load_wallet_for_payment", lambda *a, **k: operator_wallet)
    monkeypatch.setattr(signed_rpc, "AITBCHTTPClient", _FakeClient)
    return CliRunner().invoke(command, args + ["--json"], obj={"output_format": "json"})


def test_stake_prints_ait_not_base_units(operator_wallet, monkeypatch):
    result = _invoke(
        agent_staking_mod.stake,
        [
            "--stake-id",
            "s1",
            "--agent-wallet",
            "0x" + "11" * 20,
            "--amount",
            "5",
            "--lock-days",
            "30",
            "--rpc-url",
            "http://node:8202",
        ],
        operator_wallet,
        monkeypatch,
        {"success": True, "stake_id": "s1", "amount": 180_000_000, "status": "active"},
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["amount"] == "5"


def test_add_prints_ait_fields(operator_wallet, monkeypatch):
    result = _invoke(
        agent_staking_mod.add,
        [
            "--stake-id",
            "s1",
            "--amount",
            "2",
            "--rpc-url",
            "http://node:8202",
        ],
        operator_wallet,
        monkeypatch,
        {
            "success": True,
            "stake_id": "s1",
            "amount": 72_000_000,
            "added_amount": 72_000_000,
            "new_total": 252_000_000,
        },
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["amount"] == "2"
    assert body["added_amount"] == "2"
    assert body["new_total"] == "7"


def test_transform_text_format_uses_ait_suffix():
    shown = agent_staking_mod._stake_amounts_ait(
        {"amount": 180_000_000, "added_amount": 72_000_000, "new_total": 252_000_000, "note": "x"},
        "rich",
    )
    assert shown["amount"] == "5 AIT"
    assert shown["added_amount"] == "2 AIT"
    assert shown["new_total"] == "7 AIT"
    assert shown["note"] == "x"


def test_transform_leaves_non_amount_and_non_int_fields():
    shown = agent_staking_mod._stake_amounts_ait(
        {"amount": "already-text", "transaction_hash": None, "stake_id": "s1"},
        "json",
    )
    assert shown["amount"] == "already-text"
    assert shown["transaction_hash"] is None
