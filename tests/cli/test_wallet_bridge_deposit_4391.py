"""Pin for AUDIT-VAR-CLI-BRIDGE-DEPOSIT-TRUSTS-SERVER-AMOUNT-NO-CONFIRM-1 (#4391).

``aitbc wallet bridge deposit --amount X`` used to take the wallet
service's ``instructions.amount_eth`` and ``instructions.send_eth_to`` on
faith, sign and broadcast immediately, derive the signing chain from
``ETH_NETWORK`` while defaulting the RPC to a mainnet endpoint, and never
compare the RPC's own ``eth_chainId``. A wrong server answer — or the
mainnet-RPC/sepolia-signing default — moved real funds somewhere the
deposit monitor was not watching.

Now: the command is a dry run by default (``--confirm`` signs once), the
server's amount must equal ``--amount``, ``send_eth_to`` must be a valid
non-empty address, ``instructions.network`` must agree with the signing
chain, and the RPC's ``eth_chainId`` must equal it.
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

pytest.importorskip("click")

from aitbc_cli.commands.wallet import bridge as bridge_mod  # noqa: E402
from aitbc_cli.commands.wallet.bridge import bridge  # noqa: E402

ADDR = "0x" + "ab" * 20
BRIDGE_ADDR = "0x" + "cd" * 20
RPC = "http://rpc.test"


def _instructions(**over):
    inst = {
        "status": "ready",
        "instructions": {
            "send_eth_to": BRIDGE_ADDR,
            "network": "sepolia",
            "amount_eth": "0.005",
            "transaction_data_hex": "0x" + "11" * 20,
        },
        "estimate": {"estimated_ait_amount": "12.5"},
    }
    for key, value in over.items():
        if key in ("send_eth_to", "network", "amount_eth", "transaction_data_hex"):
            inst["instructions"][key] = value
        else:
            inst[key] = value
    return inst


@pytest.fixture
def wallet_file(tmp_path):
    path = tmp_path / "w1.json"
    path.write_text(json.dumps({"address": ADDR, "private_key": "0x" + "11" * 32}))
    return path


@pytest.fixture
def wired(monkeypatch, wallet_file):
    """Real wallet file + stubbed service/RPC/signing legs."""
    monkeypatch.setenv("ETH_NETWORK", "sepolia")
    monkeypatch.setattr(bridge_mod, "resolve_wallet_path", lambda ctx, name: wallet_file)
    monkeypatch.setattr(bridge_mod, "resolve_rpc_url", lambda ctx, override, network="Sepolia": RPC)
    rpc = MagicMock(return_value="0xaa36a7")  # eth_chainId → 11155111 (Sepolia)
    monkeypatch.setattr(bridge_mod, "rpc_call", rpc)
    send = MagicMock(return_value="0x" + "ef" * 32)
    monkeypatch.setattr(bridge_mod, "_send_eth_deposit_tx", send)
    state = {"instructions": _instructions()}
    fetch = MagicMock(side_effect=lambda amount, ait_address: state["instructions"])
    monkeypatch.setattr(bridge_mod, "_fetch_deposit_instructions", fetch)
    monkeypatch.setattr(bridge_mod, "resolve_wallet_password", lambda *a, **k: "pw")
    monkeypatch.setattr(
        bridge_mod,
        "_load_wallet",
        lambda *a, **k: {"address": ADDR, "private_key": "0x" + "11" * 32},
    )
    return state, rpc, send, fetch


def _run(*args):
    return CliRunner().invoke(
        bridge,
        ["deposit", "--amount", "0.005", "--wallet-name", "w1", "--eth-rpc-url", RPC, *args],
        obj={"wallet_name": "w1", "output_format": "table"},
    )


def test_dry_run_default_prints_plan_and_never_signs(wired) -> None:
    state, rpc, send, fetch = wired
    result = _run()
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "0.005" in result.output
    send.assert_not_called()
    # The plan still shows the verified chain id.
    assert "11155111" in result.output or "chain_id" in result.output


def test_amount_mismatch_refuses(wired) -> None:
    state, rpc, send, fetch = wired
    state["instructions"] = _instructions(amount_eth="0.05")
    result = _run()
    assert result.exit_code != 0
    assert "amount_eth" in result.output
    send.assert_not_called()


def test_empty_recipient_refuses(wired) -> None:
    state, rpc, send, fetch = wired
    state["instructions"] = _instructions(send_eth_to="")
    result = _run()
    assert result.exit_code != 0
    assert "send_eth_to" in result.output
    send.assert_not_called()


def test_malformed_recipient_refuses(wired) -> None:
    state, rpc, send, fetch = wired
    state["instructions"] = _instructions(send_eth_to="0xZZZnotanaddress")
    result = _run()
    assert result.exit_code != 0
    send.assert_not_called()


def test_server_network_mismatch_refuses(wired, monkeypatch) -> None:
    """Server says mainnet while ETH_NETWORK signs Sepolia — the monitor
    would never see a mainnet-signed... rather, the chains disagree."""
    state, rpc, send, fetch = wired
    monkeypatch.setenv("ETH_NETWORK", "sepolia")
    state["instructions"] = _instructions(network="mainnet")
    result = _run()
    assert result.exit_code != 0
    assert "chain id" in result.output or "network" in result.output
    send.assert_not_called()


def test_rpc_chain_mismatch_refuses(wired) -> None:
    """RPC reports mainnet (1) while ETH_NETWORK=sepolia expects 11155111 —
    the exact default-RPC/sepolia-signing mismatch the row cites."""
    state, rpc, send, fetch = wired
    rpc.return_value = "0x1"
    result = _run()
    assert result.exit_code != 0
    assert "chain id" in result.output
    send.assert_not_called()


def test_confirm_submits_requested_amount_and_verified_chain(wired) -> None:
    state, rpc, send, fetch = wired
    result = _run("--confirm")
    assert result.exit_code == 0, result.output
    send.assert_called_once()
    kwargs = send.call_args.kwargs
    assert kwargs["eth_amount"] == Decimal("0.005")
    assert kwargs["bridge_eth_address"] == BRIDGE_ADDR
    assert kwargs["chain_id"] == 11155111
    assert kwargs["rpc_url"] == RPC


def test_confirm_still_refuses_on_amount_mismatch(wired) -> None:
    state, rpc, send, fetch = wired
    state["instructions"] = _instructions(amount_eth="0.5")
    result = _run("--confirm")
    assert result.exit_code != 0
    send.assert_not_called()
