"""#4773 CLI-WALLET-NOTFOUND-EXIT-CLASS-1: wallet-not-found is exit 2.

A missing wallet is a missing *resource* — ``NotFoundError``/exit 2, the
same code bridge ``status``/``proof`` report for a missing transfer
(#2445), ordered ahead of validation keywords by #2438 and pinned on the
wallet gates by #2450. S81/S82 playbooks claimed exit 4 (and 1 on the
liquidity/bridge legs); the docs now match.

Exit codes only materialize at ``main()``'s error boundary — ``abort()``
raises ``CLIError(exit_code=2)`` which leaf-level ``CliRunner`` invokes
cannot observe — so these pins drive the real entry point.

One deliberate exception stays exit 1: ``transactions send --from nosuch``
goes through ``_send_transaction_impl``'s per-entry sentinel (#2592) — the
command boundary aborts generically so ``batch`` can skip just that entry
instead of dying. Pinned here so nobody "fixes" it later.
"""

import os
import tempfile

os.environ.setdefault(
    "API_KEY_STORAGE_PATH",
    os.path.join(tempfile.mkdtemp(prefix="aitbc-apikeys-"), "api_keys.json"),
)
os.environ.setdefault("COORDINATOR_API_KEY", "test-coordinator-key")

import pytest

from aitbc_cli.core.main import main

pytest.importorskip("yaml", reason="cli output helpers import yaml")


def _combined(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


@pytest.fixture
def empty_wallet_dir(tmp_path, monkeypatch):
    """Scope wallet resolution to an empty dir — every name is absent.
    CHAIN_ID pins the wallet group's auto-detection so no RPC probe runs."""
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("CHAIN_ID", "ait-test")
    monkeypatch.delenv("AITBC_DEFAULT_WALLET", raising=False)
    return tmp_path


def test_wallet_address_name_not_found_exits_2(empty_wallet_dir, capsys):
    rc = main(["wallet", "address", "--name", "nosuch-4773"])
    assert rc == 2
    assert "not found" in _combined(capsys)


def test_eth_balance_wallet_name_not_found_exits_2(empty_wallet_dir, capsys):
    """The #4773 straggler: resolve_wallet_path used error()+Abort (exit 1),
    defeating the #2450 abort() gates built on top of it."""
    rc = main(
        [
            "wallet",
            "eth-balance",
            "--wallet",
            "nosuch-4773",
            "--eth-rpc-url",
            "http://127.0.0.1:9",
        ]
    )
    assert rc == 2
    assert "not found" in _combined(capsys)


def test_bridge_sell_quote_wallet_name_not_found_exits_2(empty_wallet_dir, capsys):
    rc = main(
        [
            "wallet",
            "bridge",
            "sell",
            "quote",
            "--amount",
            "1",
            "--eth-address",
            "0x0000000000000000000000000000000000000001",
            "--wallet-name",
            "nosuch-4773",
            "--hub-url",
            "http://127.0.0.1:9",
        ]
    )
    assert rc == 2
    assert "not found" in _combined(capsys)


def test_transactions_send_from_not_found_stays_exit_1(empty_wallet_dir, capsys):
    """Deliberate exception (#2592): the send impl reports per-entry and the
    boundary aborts generically — batch skips the entry, it does not die."""
    rc = main(
        [
            "transactions",
            "send",
            "--from",
            "nosuch-4773",
            "--to",
            "0x0000000000000000000000000000000000000001",
            "--amount",
            "1",
            "--rpc-url",
            "http://127.0.0.1:9",
        ]
    )
    assert rc == 1
    assert "not found" in _combined(capsys)
