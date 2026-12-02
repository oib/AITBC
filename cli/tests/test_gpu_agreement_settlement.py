"""Tests for `aitbc market gpu agreement-settle|agreement-dispute|agreement-cancel` (#3070 CRIT-2).

These are the participant-side settlement commands for the EVM rental lane:
the coordinator never calls completeRental/disputeRental/cancelRental — the
provider or consumer wallet does, via these commands. Pins cover the
onlyParticipant preflight, the per-command status gates, and the tx builders.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.gpu as gpu_mod
from aitbc_cli.core.main import cli
from aitbc_cli.utils.evm_contract import _AIPOWER_RENTAL_ABI, EVMContractClient


BUYER = "0x1111111111111111111111111111111111111111"
PROVIDER = "0x2222222222222222222222222222222222222222"
OTHER = "0x3333333333333333333333333333333333333333"


# getRentalAgreement flat layout: idx 1 provider, 2 consumer, 6 endTime, 8 status.
def _agreement(status: int, *, end_time: int | None = None) -> list:
    return [
        7,  # agreementId
        PROVIDER,  # provider
        BUYER,  # consumer
        3600,  # duration
        10**18,  # price
        0,  # startTime
        end_time if end_time is not None else int(time.time()) - 10,  # endTime (past => settleable)
        0,  # platformFee
        status,  # status
        "model-a",  # gpuModel
        1,  # computeUnits
        b"\x00" * 32,  # performanceProof
    ]


def _dispute(exists: bool = False, resolved: bool = False) -> dict:
    return {"exists": exists, "initiator": BUYER, "reason": "", "disputeTime": 0, "resolved": resolved, "resolutionAmount": 0}


def _result(status=1, tx_hash="0xabc"):
    return SimpleNamespace(status=status, tx_hash=tx_hash, block_number=123, gas_used=21000)


def _evm_stub(agreement_status: int = 1, dispute_exists: bool = False, **overrides):
    evm = MagicMock()
    evm.get_rental_agreement.return_value = _agreement(agreement_status, end_time=int(time.time()) - 10)
    evm.get_dispute_info.return_value = _dispute(exists=dispute_exists)
    evm.submit_and_wait.return_value = _result()
    evm.build_complete_rental_tx.return_value = {"to": "0xcontract", "data": "0x", "nonce": 3}
    evm.build_dispute_rental_tx.return_value = {"to": "0xcontract", "data": "0x", "nonce": 3}
    evm.build_cancel_rental_tx.return_value = {"to": "0xcontract", "data": "0x", "nonce": 3}
    evm.rpc._get_web3.return_value.eth.get_transaction_count.return_value = 3
    for k, v in overrides.items():
        getattr(evm, k).return_value = v
    return evm


@pytest.fixture
def runner():
    return CliRunner()


def _patch(monkeypatch, evm, signer=BUYER):
    for name, fn in {
        "_evm_contract_client": lambda config: evm,
        "load_wallet_for_payment": lambda ctx, **kw: (signer, "0xdeadbeef", "w1"),
        "get_config": lambda: SimpleNamespace(
            evm_rpc_url="http://evm.test",
            energy_rental_contract_address="0xRENTAL",
            energy_token_contract_address="0xTOKEN",
            energy_pricing_chain_id=11155111,
        ),
    }.items():
        monkeypatch.setattr(gpu_mod, name, fn)


# --- agreement-settle -------------------------------------------------------


def test_agreement_settle_happy_path(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1)
    _patch(monkeypatch, evm)
    result = runner.invoke(cli, ["market", "gpu", "agreement-settle", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code == 0, result.output
    evm.build_complete_rental_tx.assert_called_once()
    kwargs = evm.build_complete_rental_tx.call_args.kwargs
    assert kwargs["agreement_id"] == 7
    assert kwargs["from_address"] == BUYER
    evm.submit_and_wait.assert_called_once()


def test_agreement_settle_refuses_non_active(runner, monkeypatch):
    evm = _evm_stub(agreement_status=2)  # Completed
    _patch(monkeypatch, evm)
    result = runner.invoke(cli, ["market", "gpu", "agreement-settle", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code != 0
    assert "not Active" in result.output
    evm.submit_and_wait.assert_not_called()


def test_agreement_settle_refuses_before_end_time(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1)
    evm.get_rental_agreement.return_value = _agreement(1, end_time=int(time.time()) + 3600)
    _patch(monkeypatch, evm)
    result = runner.invoke(cli, ["market", "gpu", "agreement-settle", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code != 0
    assert "has not ended" in result.output
    evm.submit_and_wait.assert_not_called()


def test_agreement_settle_refuses_non_participant(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1)
    _patch(monkeypatch, evm, signer=OTHER)
    result = runner.invoke(cli, ["market", "gpu", "agreement-settle", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code != 0
    assert "not a participant" in result.output
    evm.submit_and_wait.assert_not_called()


# --- agreement-dispute -----------------------------------------------------


def test_agreement_dispute_happy_path(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1)
    _patch(monkeypatch, evm)
    result = runner.invoke(
        cli,
        ["market", "gpu", "agreement-dispute", "--agreement-id", "7", "--reason", "sla breach", "--yes"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    evm.build_dispute_rental_tx.assert_called_once()
    kwargs = evm.build_dispute_rental_tx.call_args.kwargs
    assert kwargs["agreement_id"] == 7
    assert kwargs["reason"] == "sla breach"
    evm.submit_and_wait.assert_called_once()


def test_agreement_dispute_refuses_second_dispute(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1, dispute_exists=True)
    _patch(monkeypatch, evm)
    result = runner.invoke(
        cli,
        ["market", "gpu", "agreement-dispute", "--agreement-id", "7", "--reason", "again", "--yes"],
        obj={},
    )
    assert result.exit_code != 0
    assert "already has a dispute" in result.output
    evm.submit_and_wait.assert_not_called()


def test_agreement_dispute_refuses_non_active(runner, monkeypatch):
    evm = _evm_stub(agreement_status=3)  # already Disputed
    _patch(monkeypatch, evm)
    result = runner.invoke(
        cli,
        ["market", "gpu", "agreement-dispute", "--agreement-id", "7", "--reason", "x", "--yes"],
        obj={},
    )
    assert result.exit_code != 0
    assert "not Active" in result.output
    evm.submit_and_wait.assert_not_called()


# --- agreement-cancel ------------------------------------------------------


def test_agreement_cancel_happy_path(runner, monkeypatch):
    evm = _evm_stub(agreement_status=0)  # Created — never funded
    _patch(monkeypatch, evm)
    result = runner.invoke(cli, ["market", "gpu", "agreement-cancel", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code == 0, result.output
    evm.build_cancel_rental_tx.assert_called_once()
    assert evm.build_cancel_rental_tx.call_args.kwargs["agreement_id"] == 7
    evm.submit_and_wait.assert_called_once()


def test_agreement_cancel_refuses_active(runner, monkeypatch):
    evm = _evm_stub(agreement_status=1)
    _patch(monkeypatch, evm)
    result = runner.invoke(cli, ["market", "gpu", "agreement-cancel", "--agreement-id", "7", "--yes"], obj={})
    assert result.exit_code != 0
    assert "not Created" in result.output
    evm.submit_and_wait.assert_not_called()


# --- ABI / builder pins ----------------------------------------------------


def _func_abi(name: str) -> dict:
    for entry in _AIPOWER_RENTAL_ABI:
        if entry.get("type") == "function" and entry.get("name") == name:
            return entry
    raise AssertionError(f"{name} not in _AIPOWER_RENTAL_ABI")


def test_settlement_functions_present_in_abi() -> None:
    dispute = _func_abi("disputeRental")
    assert [(i["name"], i["type"]) for i in dispute["inputs"]] == [
        ("_agreementId", "uint256"),
        ("_reason", "string"),
    ]
    assert dispute["stateMutability"] == "nonpayable"

    cancel = _func_abi("cancelRental")
    assert [(i["name"], i["type"]) for i in cancel["inputs"]] == [("_agreementId", "uint256")]

    info = _func_abi("getDisputeInfo")
    out = info["outputs"][0]
    assert out["type"] == "tuple"
    assert [c["name"] for c in out["components"]] == [
        "exists",
        "initiator",
        "reason",
        "disputeTime",
        "resolved",
        "resolutionAmount",
    ]


def test_builders_encode_expected_calls() -> None:
    """The tx builders route through encode_function_call with the right fn+args."""
    client = EVMContractClient(
        rpc_url="http://evm.test",
        chain_id=11155111,
        rental_contract_address="0xRENTAL",
        token_contract_address="0xTOKEN",
    )
    rpc = MagicMock()
    rpc.get_gas_price.return_value = {"wei": 1}
    rpc.estimate_gas.return_value = 100000
    rpc.encode_function_call.side_effect = lambda abi, function_name, args=None: f"0x{function_name}"
    client.rpc = rpc

    tx = client.build_dispute_rental_tx(7, "bad sla", "0xABC", 3)
    assert tx["to"] == "0xRENTAL"
    assert tx["nonce"] == 3
    rpc.encode_function_call.assert_called_with(abi=_AIPOWER_RENTAL_ABI, function_name="disputeRental", args=[7, "bad sla"])

    tx = client.build_cancel_rental_tx(9, "0xABC", 4)
    rpc.encode_function_call.assert_called_with(abi=_AIPOWER_RENTAL_ABI, function_name="cancelRental", args=[9])
    assert tx["nonce"] == 4
