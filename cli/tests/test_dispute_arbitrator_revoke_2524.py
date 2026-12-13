"""AUDIT-DISPUTE-REVOKE-FLAG-1 (#2524) + #4632: `dispute arbitrator authorize`.

``--revoke`` must route to /rpc/disputes/arbitrators/revoke — posting
``authorized=false`` to /authorize used to be ignored and the node granted
anyway. Since #4632 both routes also carry the #3052 wallet-signature proof
(and the contract ``owner_signature``, minted from the same ``--wallet``
key unless ``--signature`` overrides it), so every invocation needs a
signing wallet.
"""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from eth_keys import keys
from eth_utils import keccak

import aitbc_cli.commands.dispute as dispute_mod
from aitbc_cli.commands.dispute import dispute
from aitbc.crypto.signature_recovery import verify_signature

# A real secp256k1 key so wallet loading and both signatures are real.
_PRIVATE_KEY = "11" * 32
PRIVATE_KEY_OBJ = keys.PrivateKey(bytes.fromhex(_PRIVATE_KEY))
ADDRESS = PRIVATE_KEY_OBJ.public_key.to_checksum_address()

ARB = "0x" + "ab" * 20


class _RecordingClient:
    instances: list["_RecordingClient"] = []

    def __init__(self, base_url, timeout=10, **kwargs):
        self.base_url = base_url
        self.kwargs = kwargs
        self.posts: list[tuple[str, dict]] = []
        _RecordingClient.instances.append(self)

    def get(self, path, params=None):
        # /rpc/info is probed for the chain id the signature binds (#3073).
        return {"chain_id": "test-chain", "success": True}

    def post(self, path, json=None, **kwargs):
        self.posts.append((path, json or {}))
        return {"success": True, "status": "ok", "message": "done"}

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def wallet_dir(tmp_path, monkeypatch):
    """AITBC_WALLET_DIR holding 'operator' — the dispute owner key."""
    (tmp_path / "operator.json").write_text(json.dumps({"address": ADDRESS, "private_key": _PRIVATE_KEY}))
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    monkeypatch.delenv("AITBC_DEFAULT_WALLET", raising=False)
    return tmp_path


@pytest.fixture
def client(monkeypatch):
    _RecordingClient.instances = []
    monkeypatch.setattr(dispute_mod, "AITBCHTTPClient", _RecordingClient)
    monkeypatch.setattr(
        dispute_mod,
        "get_config",
        lambda *a, **kw: SimpleNamespace(
            blockchain_rpc_url="http://rpc",
            blockchain_rpc_api_key=None,
            timeout=10,
            wallet_address=None,
        ),
    )
    return _RecordingClient.instances


def _invoke(runner, args):
    return runner.invoke(dispute, obj={"output_format": "table"}, args=args)


def _owner_sig_verifies(owner_signature: str, *, action: str, arbitrator_address: str) -> bool:
    """Replay the contract's owner-signature check client-side."""
    sign_data: dict = {"action": action, "arbitrator_address": arbitrator_address}
    if action == "authorize_arbitrator":
        sign_data["reputation_score"] = 1
    message = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
    return verify_signature(keccak(message), owner_signature, ADDRESS)


def test_authorize_grant_posts_signed_authorize_route(runner, client, wallet_dir):
    result = _invoke(runner, ["arbitrator", "authorize", ARB, "--wallet", "operator", "--format", "json"])
    assert result.exit_code == 0, result.output
    inst = client[-1]
    assert inst.kwargs["headers"] == {"X-Wallet-Address": ADDRESS}
    path, body = inst.posts[-1]
    assert path == "/rpc/disputes/arbitrators/authorize"
    assert body["arbitrator_address"] == ARB
    assert body["authorized"] is True
    # #4632: the contract owner proof is minted from the wallet key.
    assert _owner_sig_verifies(body["owner_signature"], action="authorize_arbitrator", arbitrator_address=ARB)
    # #3052: the request itself is wallet-signed.
    assert body["signature"] and body["issued_at"] and body["nonce"]
    assert json.loads(result.output)["success"] is True


def test_authorize_revoke_posts_signed_revoke_route(runner, client, wallet_dir):
    result = _invoke(runner, ["arbitrator", "authorize", ARB, "--revoke", "--wallet", "operator", "--format", "json"])
    assert result.exit_code == 0, result.output
    inst = client[-1]
    path, body = inst.posts[-1]
    assert path == "/rpc/disputes/arbitrators/revoke"
    # The revoke route's request model carries no `authorized` flag.
    assert "authorized" not in body
    assert _owner_sig_verifies(body["owner_signature"], action="revoke_arbitrator", arbitrator_address=ARB)
    assert body["signature"] and body["issued_at"] and body["nonce"]


def test_explicit_signature_overrides_wallet_minted(runner, client, wallet_dir):
    result = _invoke(
        runner,
        ["arbitrator", "authorize", ARB, "--revoke", "--wallet", "operator", "--signature", "0xsig", "--format", "json"],
    )
    assert result.exit_code == 0, result.output
    _, body = client[-1].posts[-1]
    assert body["owner_signature"] == "0xsig"
    # The request proof is still wallet-signed even with an external owner sig.
    assert body["signature"] and body["nonce"]


def test_no_wallet_aborts_with_signing_hint(runner, client, wallet_dir):
    result = _invoke(runner, ["arbitrator", "authorize", ARB])
    assert result.exit_code != 0
    assert "--wallet" in result.output or "signing wallet" in result.output.lower()
    assert client == []
