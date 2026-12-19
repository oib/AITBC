"""CLI-TX-STATUS-UNITS-1 (#4895): ``transactions status`` dumped the RPC /
explorer / pending JSON unchanged, so ``value``/``fee``/``payload.amount``
printed as raw compute-units while ``transactions search`` shows AIT strings
with ``*_units`` twins. Status output now normalizes the same way on all
three paths.
"""

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

import aitbc_cli.commands.transactions as tx_cmd

# 36,000,000 units per AIT — 0.5 AIT transfer, 0.01 AIT fee (S02 evidence shape).
SEALED_TX = {
    "tx_hash": "0xabc",
    "type": "TRANSFER",
    "value": 18_000_000,
    "fee": 360_000,
    "payload": {"amount": 18_000_000, "memo": "hi"},
    "status": "sealed",
}


class _HTTP:
    def __init__(self, base_url="", **kw):
        self.base_url = base_url

    def get(self, endpoint, **kw):
        if endpoint.startswith("/rpc/transaction/"):
            return dict(SEALED_TX)
        if endpoint.startswith("/rpc/pending") or endpoint.startswith("/rpc/mempool"):
            return {"success": True, "transactions": []}
        raise AssertionError(f"unexpected GET {endpoint}")


def _config():
    return MagicMock(
        blockchain_rpc_url="http://node0.local:8202",
        hub_blockchain_rpc_url="http://hub.local:8202",
        hub_discovery_url="hub.local",
        explorer_api_url="http://explorer.local",
    )


def _assert_ait(payload: dict) -> None:
    assert payload["value"] == "0.5 AIT"
    assert payload["value_units"] == 18_000_000
    assert payload["fee"] == "0.01 AIT"
    assert payload["fee_units"] == 360_000
    assert payload["payload"]["amount"] == "0.5 AIT"
    assert payload["payload"]["amount_units"] == 18_000_000
    # non-money fields untouched
    assert payload["payload"]["memo"] == "hi"
    assert payload["status"] == "sealed"


def test_status_rpc_path_formats_amounts_as_ait():
    runner = CliRunner()
    with (
        patch.object(tx_cmd, "get_config", return_value=_config()),
        patch.object(tx_cmd, "AITBCHTTPClient", _HTTP),
    ):
        result = runner.invoke(tx_cmd.status, ["--tx-hash", "0xabc", "--rpc-url", "http://node0.local:8202"])
    assert result.exit_code == 0, result.output
    _assert_ait(json.loads(result.output[result.output.index("{") :]))


def test_status_explorer_path_formats_amounts_as_ait():
    runner = CliRunner()

    class _ExplorerHTTP(_HTTP):
        def get(self, endpoint, **kw):
            if endpoint.startswith("/api/transactions/by-hash/"):
                return dict(SEALED_TX)
            return super().get(endpoint, **kw)

    with (
        patch.object(tx_cmd, "get_config", return_value=_config()),
        patch.object(tx_cmd, "AITBCHTTPClient", _ExplorerHTTP),
    ):
        result = runner.invoke(tx_cmd.status, ["--tx-hash", "0xabc", "--use-explorer"])
    assert result.exit_code == 0, result.output
    _assert_ait(json.loads(result.output[result.output.index("{") :]))


def test_normalize_status_tx_leaves_ait_strings_and_non_money_alone():
    already = {"value": "1 AIT", "note": "value-ish", "nested": [{"fee": "soon"}]}
    out = tx_cmd._normalize_status_tx(already)
    assert out["value"] == "1 AIT"
    assert "value_units" not in out
    # non-numeric strings under money keys pass through untouched
    assert out["nested"][0]["fee"] == "soon"
    assert "fee_units" not in out["nested"][0]
