"""CLI mining auth — wallet-signed requests (#4761).

``CLI-MINING-STATUS-UNTRUSTED-WALLET-HEADER-1``: ``aitbc mining`` sent a bare
``X-Wallet-Address`` header that hardened nodes (``TRUST_X_WALLET_ADDRESS``
unset, #3052) refuse with 401. The commands now sign each request with the
wallet's private key — ``signature``/``issued_at``/``nonce`` in the POST
body (dispute-write style) or ``X-Wallet-Signature``/``X-Wallet-Issued-At``/
``X-Wallet-Nonce`` headers on the GETs — over
``aitbc.blockchain.mining_auth.mining_sign_data``.
"""

import json

import pytest
import requests
from click.testing import CliRunner
from eth_keys import keys

import aitbc_cli.commands.mining as mining_mod
from aitbc_cli.commands.mining import mining
from aitbc_cli.utils.http_client import NetworkError

# A real secp256k1 key so load_wallet_for_payment's derived-address check and
# the signature itself are exercised end to end.
_PRIVATE_KEY = "11" * 32
_PRIVATE_KEY_OBJ = keys.PrivateKey(bytes.fromhex(_PRIVATE_KEY))
ADDRESS = _PRIVATE_KEY_OBJ.public_key.to_checksum_address()


@pytest.fixture
def runner():
    return CliRunner()


def _network_error(status_code: int) -> NetworkError:
    response = requests.models.Response()
    response.status_code = status_code
    response.url = "http://node.test/rpc/mining/status"
    http_error = requests.HTTPError(f"{status_code} Client Error", response=response)
    err = NetworkError(f"GET request failed: {http_error}")
    err.__cause__ = http_error
    return err


class _RecordingClient:
    """Captures constructor kwargs, posts and GET headers; canned replies."""

    instances: list["_RecordingClient"] = []

    def __init__(self, base_url, timeout=10, **kwargs):
        self.base_url = base_url
        self.kwargs = kwargs
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[tuple[str, dict | None]] = []
        _RecordingClient.instances.append(self)

    def post(self, path, json=None, **kwargs):
        self.posts.append((path, json or {}))
        return {"status": "ok"}

    def get(self, path, params=None, headers=None):
        self.gets.append((path, headers))
        if path == "/rpc/info":
            return {"chain_id": "test-chain"}
        return {"status": "mining", "miners": []}

    def get_json(self, path, params=None, headers=None):
        return []

    def close(self):
        pass


@pytest.fixture
def recording_client(monkeypatch):
    _RecordingClient.instances = []
    monkeypatch.setattr(mining_mod, "AITBCHTTPClient", _RecordingClient)
    return _RecordingClient


@pytest.fixture
def wallet_dir(tmp_path, monkeypatch):
    """AITBC_WALLET_DIR holding 'mywallet' with a usable private key."""
    (tmp_path / "mywallet.json").write_text(json.dumps({"address": ADDRESS, "private_key": _PRIVATE_KEY}))
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    monkeypatch.delenv("AITBC_DEFAULT_WALLET", raising=False)
    return tmp_path


def _verify_signature(signature: str, *, action: str, address: str, payload: dict, issued_at: int, nonce: str) -> bool:
    from aitbc.blockchain.mining_auth import mining_sign_data
    from aitbc.crypto.signature_recovery import verify_signature
    from eth_utils import keccak

    sign_data = mining_sign_data(
        action=action,
        address=address,
        payload=payload,
        issued_at=issued_at,
        nonce=nonce,
        chain_id="test-chain",
    )
    msg = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
    return verify_signature(keccak(msg), signature, address)


class TestSignedPosts:
    def test_start_sends_header_and_signed_body(self, runner, recording_client, wallet_dir):
        result = runner.invoke(
            mining,
            ["start", "--wallet-name", "mywallet", "--threads", "2"],
            obj={"output_format": "table"},
        )
        assert result.exit_code == 0, result.output
        client = recording_client.instances[-1]
        assert client.kwargs["headers"] == {"X-Wallet-Address": ADDRESS}
        path, body = client.posts[-1]
        assert path == "/rpc/mining/start"
        payload = {k: v for k, v in body.items() if k not in ("signature", "issued_at", "nonce")}
        assert payload == {"miner_address": ADDRESS, "threads": 2, "enabled": True}
        assert body["signature"] and isinstance(body["issued_at"], int) and body["nonce"]
        assert _verify_signature(
            body["signature"],
            action="rpc/mining/start",
            address=ADDRESS,
            payload=payload,
            issued_at=body["issued_at"],
            nonce=body["nonce"],
        )

    def test_stop_sends_signed_body(self, runner, recording_client, wallet_dir):
        result = runner.invoke(mining, ["stop", "--wallet", "mywallet"], obj={"output_format": "table"})
        assert result.exit_code == 0, result.output
        client = recording_client.instances[-1]
        path, body = client.posts[-1]
        assert path == "/rpc/mining/stop"
        payload = {k: v for k, v in body.items() if k not in ("signature", "issued_at", "nonce")}
        assert payload == {"miner_address": ADDRESS}
        assert _verify_signature(
            body["signature"],
            action="rpc/mining/stop",
            address=ADDRESS,
            payload=payload,
            issued_at=body["issued_at"],
            nonce=body["nonce"],
        )


class TestSignedGets:
    @pytest.mark.parametrize(
        "argv,path,action",
        [
            (["status", "--wallet", "mywallet"], "/rpc/mining/status", "rpc/mining/status"),
            (["list", "--wallet", "mywallet"], "/rpc/mining/miners", "rpc/mining/miners"),
        ],
    )
    def test_get_carries_proof_headers(self, runner, recording_client, wallet_dir, argv, path, action):
        result = runner.invoke(mining, argv, obj={"output_format": "table"})
        assert result.exit_code == 0, result.output
        client = recording_client.instances[-1]
        assert client.kwargs["headers"] == {"X-Wallet-Address": ADDRESS}
        called = dict(client.gets)
        assert path in called
        headers = called[path]
        assert headers is not None
        assert headers["X-Wallet-Address"] == ADDRESS
        assert headers["X-Wallet-Signature"]
        issued_at = int(headers["X-Wallet-Issued-At"])
        nonce = headers["X-Wallet-Nonce"]
        assert _verify_signature(
            headers["X-Wallet-Signature"],
            action=action,
            address=ADDRESS,
            payload={},
            issued_at=issued_at,
            nonce=nonce,
        )


class TestWalletResolution:
    def test_default_wallet_env_used(self, runner, recording_client, wallet_dir, monkeypatch):
        monkeypatch.setenv("AITBC_DEFAULT_WALLET", "mywallet")
        result = runner.invoke(mining, ["status"], obj={"output_format": "table"})
        assert result.exit_code == 0, result.output
        client = recording_client.instances[-1]
        assert client.kwargs["headers"] == {"X-Wallet-Address": ADDRESS}

    def test_no_wallet_aborts_with_signing_hint(self, runner, recording_client, wallet_dir, monkeypatch):
        monkeypatch.setattr(mining_mod, "_default_wallet_name", lambda: "mywallet")
        # Empty every wallet search dir so name resolution finds nothing —
        # _find_wallet_path (mining's own scan) and wallet_search_dirs (the
        # shared loader's scan) both come back empty.
        monkeypatch.setattr(mining_mod, "_keystore_dirs", lambda: [])
        monkeypatch.setattr("aitbc_cli.utils.wallet_paths.wallet_search_dirs", lambda: [])
        result = runner.invoke(mining, ["status"], obj={"output_format": "table"})
        assert result.exit_code != 0
        assert recording_client.instances == []

    def test_401_surfaces_signing_hint(self, runner, recording_client, wallet_dir, monkeypatch):
        class _RejectingClient(_RecordingClient):
            def get(self, path, params=None, headers=None):
                if path == "/rpc/info":
                    return {"chain_id": "test-chain"}
                raise _network_error(401)

        monkeypatch.setattr(mining_mod, "AITBCHTTPClient", _RejectingClient)
        result = runner.invoke(mining, ["status", "--wallet", "mywallet"], obj={"output_format": "table"})
        assert result.exit_code != 0
        assert "signature" in result.output.lower() or "signing" in result.output.lower()
