"""#4980: business 403 on dispute writes must not read as an auth failure."""

import json

import pytest
import requests
from click.testing import CliRunner
from eth_keys import keys

import aitbc_cli.commands.dispute as dispute_mod
from aitbc_cli.commands.dispute import dispute
from aitbc_cli.utils.http_client import NetworkError

_PRIVATE_KEY = "22" * 32
_ADDRESS = keys.PrivateKey(bytes.fromhex(_PRIVATE_KEY)).public_key.to_checksum_address()
_PARTICIPANT_MSG = "Filer is not a participant of the agreement"


def _detail_error(status_code: int, detail: str, url: str) -> NetworkError:
    response = requests.models.Response()
    response.status_code = status_code
    response.url = url
    response._content = json.dumps({"detail": detail}).encode()
    response.headers["Content-Type"] = "application/json"
    http_error = requests.HTTPError(f"{status_code} Client Error", response=response)
    err = NetworkError(f"POST request failed: {http_error}")
    err.__cause__ = http_error
    return err


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def wallet_dir(tmp_path, monkeypatch):
    (tmp_path / "default.json").write_text(json.dumps({"address": _ADDRESS, "private_key": _PRIVATE_KEY}))
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    monkeypatch.delenv("AITBC_DEFAULT_WALLET", raising=False)
    return tmp_path


def test_file_business_403_relays_server_detail_only(runner, wallet_dir, monkeypatch):
    """Repro from scenarios/evidence/55/legs-rerun-after-4978.log."""

    class C:
        def __init__(self, base_url, timeout=10, **kwargs):
            self.base_url = base_url

        def get(self, path, params=None):
            return {"chain_id": "test-chain"}

        def post(self, path, json=None, **kwargs):
            raise _detail_error(
                403,
                _PARTICIPANT_MSG,
                "http://127.0.0.1:8202/rpc/disputes/file",
            )

        def close(self):
            pass

    monkeypatch.setattr(dispute_mod, "AITBCHTTPClient", C)
    result = runner.invoke(
        dispute,
        obj={"output_format": "table"},
        args=[
            "file",
            "--agreement-id",
            "5",
            "--respondent",
            "0x000000000000000000000000000000000000dEaD",
            "--dispute-type",
            "Payment",
            "--reason",
            "x",
            "--evidence-hash",
            "0xh",
            "--wallet",
            "default",
        ],
    )
    assert result.exit_code != 0
    assert _PARTICIPANT_MSG in result.output
    assert "Authentication failed" not in result.output
    assert "--wallet" not in result.output
    assert _ADDRESS not in result.output


def test_file_invalid_signature_keeps_auth_hint(runner, wallet_dir, monkeypatch):
    class C:
        def __init__(self, base_url, timeout=10, **kwargs):
            self.base_url = base_url

        def get(self, path, params=None):
            return {"chain_id": "test-chain"}

        def post(self, path, json=None, **kwargs):
            raise _detail_error(403, "Invalid wallet signature", "http://node/rpc/disputes/file")

        def close(self):
            pass

    monkeypatch.setattr(dispute_mod, "AITBCHTTPClient", C)
    result = runner.invoke(
        dispute,
        obj={"output_format": "table"},
        args=[
            "file",
            "--agreement-id",
            "5",
            "--respondent",
            "0xdead",
            "--dispute-type",
            "Payment",
            "--reason",
            "x",
            "--evidence-hash",
            "0xh",
            "--wallet",
            "default",
        ],
    )
    assert result.exit_code != 0
    assert "Authentication failed" in result.output
    assert "Invalid wallet signature" in result.output
    assert "--wallet" in result.output
