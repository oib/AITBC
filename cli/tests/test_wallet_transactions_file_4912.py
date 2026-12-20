"""``aitbc wallet transactions`` resolves file wallets, not just daemon ones (#4912).

On a follower the wallet daemon only knows service wallets — ``wallet list``
and ``wallet balance`` still show file wallets, but ``transactions`` looked
the name up exclusively in ``GET /v1/wallets`` and aborted "not found". The
command now resolves the address through ``_resolve_wallet_address`` — the
same daemon→file search ``balance`` uses.
"""

import json
from unittest import mock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.wallet.basic as basic_mod
from aitbc_cli.commands.wallet.basic import wallet

pytest.importorskip("yaml", reason="cli output helpers import yaml")

_ADDR = "0xce6c422fe31fc3bc0299cfad0070125ebc306dff"
_ADDR2 = "0x" + "11" * 20
_OBJ = {"output_format": "json", "wallet_name": "default"}


@pytest.fixture
def runner():
    return CliRunner()


def _obj(tmp_path, wallet_name="default"):
    return {
        "output_format": "json",
        "wallet_name": wallet_name,
        "wallet_dir": tmp_path,
        "wallet_sign_path": tmp_path / f"{wallet_name}.json",
    }


class _DaemonClient:
    """Wallet-daemon stub: ``/v1/wallets`` returns whatever ``items`` holds."""

    def __init__(self, items):
        self._items = items

    def get(self, path):
        assert path == "/v1/wallets"
        return {"items": self._items}


class _RpcClient:
    """Blockchain-RPC stub: ``get_json`` returns the canned tx list."""

    def __init__(self, transactions):
        self._transactions = transactions
        self.requested = None

    def get_json(self, path):
        self.requested = path
        return self._transactions


_TXS = [
    {
        "transaction_id": "tx-1",
        "tx_hash": "0x" + "ab" * 32,
        "sender": _ADDR,
        "recipient": _ADDR2,
        "value": 1000,
        "fee": 5,
        "status": "confirmed",
        "created_at": "2026-12-19T10:00:00",
    }
]


def _invoke(runner, obj, args, daemon_items, rpc_txs, search_dirs):
    rpc = _RpcClient(rpc_txs)
    with (
        mock.patch.object(basic_mod, "get_wallet_client", return_value=_DaemonClient(daemon_items)),
        mock.patch.object(basic_mod, "wallet_search_dirs", return_value=search_dirs),
        mock.patch.object(basic_mod, "AITBCHTTPClient", return_value=rpc),
    ):
        result = runner.invoke(wallet, obj=obj, args=["transactions", *args])
    return result, rpc


def test_file_wallet_resolves_when_daemon_empty(runner, tmp_path):
    """The player repro: daemon alive but empty, wallet is a file → works."""
    (tmp_path / "cust.json").write_text(json.dumps({"wallet_id": "cust", "address": _ADDR}))
    result, rpc = _invoke(runner, _obj(tmp_path, "default"), ["--name", "cust"], [], _TXS, [tmp_path])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output[result.output.index("{") :])
    assert body["wallet"] == "cust"
    assert body["count"] == 1
    assert body["transactions"][0]["tx_id"] == "tx-1"
    assert rpc.requested.startswith("/rpc/transactions?address=")
    assert "limit=10" in rpc.requested


def test_daemon_wallet_still_resolves(runner, tmp_path):
    """Regression: a daemon-listed wallet keeps working with no file present."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    daemon_items = [{"wallet_id": "svc", "metadata": {"address": _ADDR}}]
    result, _ = _invoke(runner, _obj(tmp_path), ["--name", "svc"], daemon_items, _TXS, [empty_dir])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output[result.output.index("{") :])
    assert body["wallet"] == "svc"
    assert body["count"] == 1


def test_wallet_in_neither_aborts(runner, tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    result, _ = _invoke(runner, _obj(tmp_path), ["--name", "ghost"], [], _TXS, [empty_dir])
    assert result.exit_code != 0
    assert "not found in daemon or file wallets" in result.output
