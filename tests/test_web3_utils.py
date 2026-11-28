"""Tests for aitbc.network.web3_utils (fallback paths without web3)"""

from unittest.mock import patch

import pytest

import aitbc.network.web3_utils as web3_utils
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
class _FakeProvider:
    def __init__(self, endpoint: str, **kwargs):
        self.endpoint = endpoint
        self.kwargs = kwargs


class _FakeOnion:
    def inject(self, *args, **kwargs):
        pass


class _FakeWeb3:
    """Stand-in for web3.Web3 — no network, driven by class flags."""

    connected = True
    raise_in_init = False

    @staticmethod
    def HTTPProvider(endpoint: str, **kwargs):
        return _FakeProvider(endpoint, **kwargs)

    def __init__(self, provider: _FakeProvider):
        if type(self).raise_in_init:
            # Mimic web3/httpx surfacing the request URL inside the error.
            raise RuntimeError(f"endpoint unreachable: {provider.endpoint}")
        self.provider = provider
        self.middleware_onion = _FakeOnion()

    def is_connected(self) -> bool:
        return type(self).connected


@pytest.fixture
def fake_web3(monkeypatch):
    monkeypatch.setattr(web3_utils, "WEB3_AVAILABLE", True)
    monkeypatch.setattr(web3_utils, "Web3", _FakeWeb3, raising=False)
    monkeypatch.setattr(web3_utils, "geth_poa_middleware", lambda *a, **k: object(), raising=False)
    _FakeWeb3.connected = True
    _FakeWeb3.raise_in_init = False
    return _FakeWeb3


class TestWeb3ClientUrlRedaction:
    """#3107 — ConnectionError must never embed provider-key material."""

    @pytest.mark.parametrize(
        "rpc_url",
        [
            # userinfo-embedded key (https://key@host / user:pass@host)
            "https://SECRETUSER:SECRETPASS@mainnet.infura.io/v3/",
            # query-embedded key
            "https://rpc.example.com:8545/eth?api-key=SECRETQUERY",
            # infura/alchemy path-embedded key
            "https://mainnet.infura.io/v3/SECRETpathkey",
            "https://eth-mainnet.g.alchemy.com/v2/SECRETpathkey",
        ],
    )
    def test_connection_error_redacts_provider_key(self, fake_web3, rpc_url):
        _FakeWeb3.connected = False
        with pytest.raises(ConnectionError) as excinfo:
            Web3Client(rpc_url)
        msg = str(excinfo.value)
        for secret in ("SECRETUSER", "SECRETPASS", "SECRETQUERY", "SECRETpathkey"):
            assert secret not in msg
        # host survives so the failure is still debuggable
        assert "https://" in msg
        host = rpc_url.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("@")[-1]
        host = host.split(":")[0]
        assert host in msg

    def test_connection_error_keeps_port(self, fake_web3):
        _FakeWeb3.connected = False
        with pytest.raises(ConnectionError) as excinfo:
            Web3Client("https://user:pw@rpc.example.com:8545/v3/key")
        assert "https://rpc.example.com:8545" in str(excinfo.value)
        assert "pw" not in str(excinfo.value).replace("example", "")

    def test_wrapped_exception_text_is_redacted(self, fake_web3):
        # web3 constructor/provider raising an error that embeds the raw URL
        _FakeWeb3.raise_in_init = True
        rpc_url = "https://user:SECRETWRAP@mainnet.infura.io/v3/SECRETWRAPKEY"
        with pytest.raises(ConnectionError) as excinfo:
            Web3Client(rpc_url)
        msg = str(excinfo.value)
        assert "SECRETWRAP" not in msg
        assert "SECRETWRAPKEY" not in msg
        assert "https://mainnet.infura.io" in msg

    def test_ws_scheme_url_is_redacted(self, fake_web3):
        _FakeWeb3.connected = False
        with pytest.raises(ConnectionError) as excinfo:
            Web3Client("ws://user:SECRETWS@node.example.com/ws/SECRETWSKEY")
        msg = str(excinfo.value)
        assert "SECRETWS" not in msg
        assert "SECRETWSKEY" not in msg
        assert "ws://node.example.com" in msg
