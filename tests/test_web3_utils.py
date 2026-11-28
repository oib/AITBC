"""Tests for aitbc.network.web3_utils (fallback paths without web3)"""

from unittest.mock import patch

import pytest

from aitbc.network.web3_utils import Web3Client


class TestWeb3Client:
    def test_web3_not_available(self):
        with patch("aitbc.network.web3_utils.WEB3_AVAILABLE", False):
            with pytest.raises(ImportError):
                Web3Client("https://rpc.example.com")


# --- #3105: hexbytes 2.x .hex() is bare; hashes/symbols must not lose bytes ---

from types import SimpleNamespace

from hexbytes import HexBytes

from aitbc.network.web3_utils import _prefixed_hex


def _client_with(fake_eth) -> Web3Client:
    client = Web3Client.__new__(Web3Client)
    client.w3 = SimpleNamespace(eth=fake_eth)
    return client


class TestPrefixedHex:
    def test_hexbytes_gets_prefix(self):
        assert _prefixed_hex(HexBytes(b"\x12\xab")) == "0x12ab"

    def test_bytes_get_prefix(self):
        assert _prefixed_hex(b"\x00\xff") == "0x00ff"

    def test_prefixed_str_unchanged(self):
        assert _prefixed_hex("0x12ab") == "0x12ab"

    def test_bare_str_gets_prefix(self):
        assert _prefixed_hex("12ab") == "0x12ab"


class TestHashAndSymbolEncoding:
    def test_send_raw_transaction_returns_prefixed_hash(self):
        raw = HexBytes(b"\x12" * 32)
        eth = SimpleNamespace(send_raw_transaction=lambda tx: raw)
        assert _client_with(eth).send_raw_transaction("0xdead") == "0x" + "12" * 32

    def test_receipt_blockhash_prefixed(self):
        block_hash = HexBytes(b"\x77" * 32)
        receipt = {
            "status": 1,
            "blockNumber": 5,
            "blockHash": block_hash,
            "gasUsed": 21000,
            "effectiveGasPrice": 1,
            "logs": [],
        }
        eth = SimpleNamespace(get_transaction_receipt=lambda h: receipt)
        out = _client_with(eth).get_transaction_receipt("0x" + "aa" * 32)
        assert out is not None
        assert out["blockHash"] == "0x" + "77" * 32

    def test_tx_data_prefixed(self):
        tx = {
            "from": "0xfrom",
            "to": "0xto",
            "value": 1,
            "input": HexBytes(b"\xde\xad\xbe\xef"),
            "nonce": 0,
            "gas": 21000,
            "gasPrice": 1,
            "blockNumber": 9,
        }
        eth = SimpleNamespace(get_transaction=lambda h: tx)
        out = _client_with(eth).get_transaction_by_hash("0x" + "bb" * 32)
        assert out["data"] == "0xdeadbeef"

    def test_token_symbol_keeps_first_byte(self):
        # symbol() payload whose first byte matters: bare-hex slicing ate it.
        symbol_payload = HexBytes(b"TKN" + b"\x00" * 29)
        calls = iter(
            [
                HexBytes((5).to_bytes(32, "big")),  # balanceOf
                HexBytes((18).to_bytes(32, "big")),  # decimals
                symbol_payload,  # symbol
            ]
        )
        eth = SimpleNamespace(call=lambda req: next(calls))
        out = _client_with(eth).get_token_balance("0x" + "11" * 20, "0x" + "22" * 20)
        assert out["symbol"] == "TKN"
        assert out["decimals"] == 18

    def test_wallet_transactions_hash_is_hex_not_bytes_repr(self):
        tx_hash = HexBytes(b"\x42" * 32)
        tx = {
            "hash": tx_hash,
            "from": "0xFrom",
            "to": "0xto",
            "value": 1,
            "blockNumber": 3,
            "gas": 21000,
        }
        block = {"timestamp": 1700000000, "transactions": [tx]}
        eth = SimpleNamespace(
            block_number=10,
            get_block=lambda n, full_transactions=False: block,
        )
        out = _client_with(eth).get_wallet_transactions("0xfrom")
        assert out[0]["hash"] == "0x" + "42" * 32
