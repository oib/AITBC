"""PLAYER-G3-PLAYER-G3-AGREEMENT-CREATE-BLOCK-ZERO-1 (#4929):
``market gpu agreement-create --json-output`` reported ``block_number: 0``
for a transaction the hub had mined at block 0xd46b.

Root cause: ``EVMContractClient.wait_for_receipt`` read camelCase keys
(``blockNumber``/``gasUsed``) off the dict returned by
``EthereumRPCClient.get_transaction_receipt`` — which normalizes to
snake_case (``block_number``/``gas_used``). Every mined tx therefore
reported block 0, gas 0 and an empty sender. The receipt dict now also
carries ``from`` (sourced from the already-fetched transaction).
"""

from __future__ import annotations

from unittest.mock import MagicMock

from aitbc_cli.utils.evm_contract import EVMContractClient

RENTAL = "0xRENTAL0000000000000000000000000000"
TOKEN = "0xTOKEN000000000000000000000000000000"
TX_HASH = "0x4768c4c8c63903801037979715c3b87d4a0ed3742183b2913fecf5e37467f74b"
MINED_BLOCK = 0xD46B  # 53867 — the player's observed blockNumber


def _client_with_receipt(receipt: dict) -> EVMContractClient:
    client = EVMContractClient(
        rpc_url="http://evm.test",
        chain_id=11155111,
        rental_contract_address=RENTAL,
        token_contract_address=TOKEN,
    )
    rpc = MagicMock()
    rpc.get_transaction_receipt.return_value = receipt
    client.rpc = rpc
    return client


def _normalized_receipt(**overrides) -> dict:
    """The exact shape EthereumRPCClient.get_transaction_receipt emits."""
    receipt = {
        "hash": TX_HASH,
        "block_number": MINED_BLOCK,
        "status": 1,
        "confirmed": True,
        "gas_used": 187_654,
        "contract_address": None,
        "from": "0xBuyer00000000000000000000000000000001",
        "to": "0xRENTAL0000000000000000000000000000",
        "chainId": 11155111,
        "log_entries": [],
        "logs": 0,
    }
    receipt.update(overrides)
    return receipt


def test_wait_for_receipt_reads_normalized_block_and_gas():
    """done_when: the mined block number reaches EVMTransactionResult."""
    client = _client_with_receipt(_normalized_receipt())

    result = client.wait_for_receipt(TX_HASH, timeout_seconds=5, poll_interval=0)

    assert result.block_number == MINED_BLOCK
    assert result.gas_used == 187_654
    assert result.status == 1
    assert result.tx_hash == TX_HASH


def test_wait_for_receipt_reads_from_and_to():
    client = _client_with_receipt(_normalized_receipt())

    result = client.wait_for_receipt(TX_HASH, timeout_seconds=5, poll_interval=0)

    assert result.from_address == "0xBuyer00000000000000000000000000000001".lower()
    assert result.to_address == RENTAL.lower()


def test_wait_for_receipt_tolerates_missing_optional_fields():
    """A receipt without from/to (contract creation, older node) still
    maps — empty strings, not a crash."""
    receipt = _normalized_receipt()
    receipt["from"] = None
    receipt["to"] = None
    client = _client_with_receipt(receipt)

    result = client.wait_for_receipt(TX_HASH, timeout_seconds=5, poll_interval=0)

    assert result.block_number == MINED_BLOCK
    assert result.from_address == ""
    assert result.to_address == ""
