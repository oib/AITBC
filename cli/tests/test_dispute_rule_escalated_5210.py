"""CLI rule-escalated — the owner's ruling on an escalated node dispute (#5210).

The node exposes ``POST /rpc/disputes/resolve-escalated`` for the owner's
ruling once arbitration has failed (#5186), but no ``aitbc`` command called
it: an escalated dispute could not be closed with our tools at all.
``aitbc dispute resolve`` only looks similar — it rules on disputed *job
payments* through the coordinator and never touches the node's disputes.

The pins: the command posts the ruling to the node's resolve-escalated route,
the wallet signature verifies over the exact posted payload bound to the
resolve-escalated action, and ``dispute resolve``'s own help names its
job-payment-only scope.
"""

import json

import pytest
from click.testing import CliRunner
from eth_keys import keys

import aitbc_cli.commands.dispute as dispute_mod
from aitbc_cli.commands.dispute import dispute

_PRIVATE_KEY = "11" * 32
_PRIVATE_KEY_OBJ = keys.PrivateKey(bytes.fromhex(_PRIVATE_KEY))
ADDRESS = _PRIVATE_KEY_OBJ.public_key.to_checksum_address()


@pytest.fixture
def runner():
    return CliRunner()


class _RecordingClient:
    instances: list["_RecordingClient"] = []

    def __init__(self, base_url, timeout=10, **kwargs):
        self.base_url = base_url
        self.kwargs = kwargs
        self.posts: list[tuple[str, dict]] = []
        _RecordingClient.instances.append(self)

    def post(self, path, json=None, **kwargs):
        self.posts.append((path, json or {}))
        return {"success": True, "status": "Resolved", "winner": "plaintiff", "message": "ruled"}

    def get(self, path, params=None):
        # /rpc/info is probed for the chain id the signature binds (#3073).
        return {"chain_id": "test-chain", "success": True}

    def get_json(self, path, params=None, headers=None):
        return []

    def close(self):
        pass


@pytest.fixture
def recording_client(monkeypatch):
    _RecordingClient.instances = []
    monkeypatch.setattr(dispute_mod, "AITBCHTTPClient", _RecordingClient)
    return _RecordingClient


@pytest.fixture
def wallet_dir(tmp_path, monkeypatch):
    (tmp_path / "mywallet.json").write_text(json.dumps({"address": ADDRESS, "private_key": _PRIVATE_KEY}))
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    monkeypatch.delenv("AITBC_DEFAULT_WALLET", raising=False)
    return tmp_path


def _invoke(runner, args, **kwargs):
    return runner.invoke(dispute, obj={"output_format": "table"}, args=args, **kwargs)


def test_rule_escalated_posts_to_the_node_route(runner, recording_client, wallet_dir):
    """ATTACK — pre-fix there was no command at all; the node's escalated
    dispute 8 (a tie, named in the audit) could not be closed with our tools."""
    result = _invoke(
        runner,
        ["rule-escalated", "8", "--winner", "plaintiff", "--reason", "tie broken by the owner", "--wallet", "mywallet"],
    )
    assert result.exit_code == 0, result.output
    client = recording_client.instances[-1]
    assert client.kwargs["headers"] == {"X-Wallet-Address": ADDRESS}
    path, body = client.posts[-1]
    assert path == "/rpc/disputes/resolve-escalated"
    assert body["dispute_id"] == 8
    assert body["winner"] == "plaintiff"
    assert body["resolution_reason"] == "tie broken by the owner"


def test_rule_escalated_signature_verifies_over_exact_payload(runner, recording_client, wallet_dir):
    """The signed fields: the proof must verify over exactly the posted
    business payload, bound to the resolve-escalated action — a proof minted
    for another dispute route must not replay here."""
    result = _invoke(
        runner,
        ["rule-escalated", "8", "--winner", "defendant", "--reason", "the respondent delivered", "--wallet", "mywallet"],
    )
    assert result.exit_code == 0, result.output
    _, body = recording_client.instances[-1].posts[-1]

    from aitbc.blockchain.dispute_auth import dispute_sign_data
    from aitbc.crypto.signature_recovery import verify_signature
    from eth_utils import keccak

    payload = {k: v for k, v in body.items() if k not in ("signature", "issued_at", "nonce")}
    assert payload == {"dispute_id": 8, "winner": "defendant", "resolution_reason": "the respondent delivered"}
    sign_data = dispute_sign_data(
        action="rpc/disputes/resolve-escalated",
        address=ADDRESS,
        payload=payload,
        issued_at=body["issued_at"],
        nonce=body["nonce"],
        chain_id="test-chain",
    )
    msg = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
    assert verify_signature(keccak(msg), body["signature"], ADDRESS)
    # And the same proof must NOT verify under a sibling route's action.
    foreign = dispute_sign_data(
        action="rpc/disputes/vote",
        address=ADDRESS,
        payload=payload,
        issued_at=body["issued_at"],
        nonce=body["nonce"],
        chain_id="test-chain",
    )
    foreign_msg = json.dumps(foreign, sort_keys=True, separators=(",", ":")).encode()
    assert foreign_msg != msg


def test_rule_escalated_rejects_unknown_winner_before_any_call(runner, recording_client, wallet_dir):
    result = _invoke(
        runner,
        ["rule-escalated", "8", "--winner", "the-owner", "--reason", "r", "--wallet", "mywallet"],
    )
    assert result.exit_code != 0
    assert not recording_client.instances or not recording_client.instances[-1].posts


def test_resolve_help_names_its_job_payment_scope(runner):
    """``dispute resolve`` looks like the escalated-ruling command but rules on
    disputed job payments through the coordinator — its help must say so."""
    result = runner.invoke(dispute, obj={"output_format": "table"}, args=["resolve", "--help"])
    assert result.exit_code == 0
    assert "job payment" in result.output
    assert "rule-escalated" in result.output


def test_vote_command_unchanged(runner, recording_client, wallet_dir):
    """CONTROL — the arbitrator vote path keeps working exactly as before."""
    result = _invoke(
        runner,
        ["vote", "--dispute-id", "3", "--vote", "plaintiff", "--reasoning", "clear", "--wallet", "mywallet"],
    )
    assert result.exit_code == 0, result.output
    path, body = recording_client.instances[-1].posts[-1]
    assert path == "/rpc/disputes/vote"
    assert body["signature"]
