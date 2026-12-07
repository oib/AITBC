"""Unit tests for the `aitbc agent-task` command group (paid A2A delegation)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

pytest.importorskip("eth_account", reason="envelope signing tests need eth-account")

from eth_account import Account  # noqa: E402

_TEST_KEY = "0x" + "42" * 32


def _real_wallet():
    """A real secp256k1 account so hire's envelope signing genuinely runs."""
    return Account.from_key(_TEST_KEY)


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def mock_client():
    """Mock AITBCHTTPClient for agent-task commands."""
    client = MagicMock()
    client.get.return_value = {
        "status": "success",
        "agent": {"agent_id": "aitbc-miner-1", "metadata": {"wallet": "0xProv"}},
    }
    client.post.return_value = {"status": "success", "message_id": "msg-1"}
    with patch("aitbc_cli.commands.agent_task.AITBCHTTPClient", return_value=client):
        with patch(
            "aitbc_cli.commands.agent_task.get_config",
            return_value=MagicMock(agent_coordinator_url="http://coord.local", blockchain_rpc_url="http://rpc.local:8202"),
        ):
            yield client


def test_agent_task_group_help(runner):
    from aitbc_cli.commands.agent_task import agent_task

    result = runner.invoke(agent_task, ["--help"], obj={"output_format": "table"})
    assert result.exit_code == 0
    for cmd in ["hire", "status", "result"]:
        assert cmd in result.output, f"Missing {cmd} in help output"


def test_hire_help(runner):
    from aitbc_cli.commands.agent_task import agent_task

    result = runner.invoke(agent_task, ["hire", "--help"], obj={"output_format": "table"})
    assert result.exit_code == 0
    for opt in ["--to-agent", "--service-type", "--payload", "--max-price", "--wallet"]:
        assert opt in result.output


def test_status_outputs_escrow_and_negotiation(runner, mock_client):
    from aitbc_cli.commands.agent_task import agent_task

    def fake_get(path, params=None, headers=None):
        if path == "/v1/tasks/t-1/escrow":
            return {"status": "success", "escrow": {"task_id": "t-1", "escrow_status": "locked"}}
        if path == "/api/v1/agent/messages/inbox":
            return {
                "messages": [
                    {
                        "message_id": "m1",
                        "message_type": "task_quote",
                        "content": '{"task_id": "t-1", "price": "0.02"}',
                    }
                ]
            }
        return {}

    mock_client.get.side_effect = fake_get
    result = runner.invoke(
        agent_task,
        ["status", "--task-id", "t-1", "--coordinator-url", "http://coord.local"],
        obj={"output_format": "json"},
    )
    assert result.exit_code == 0, result.output
    assert '"escrow_status": "locked"' in result.output
    assert "task_quote" in result.output


def test_result_fetches_cid(runner, mock_client, tmp_path):
    import hashlib

    payload = b'{"text": "hello world"}'
    result_ref = "bafyResult1234567890" + "a" * 45  # CIDv1-looking

    from aitbc_cli.commands.agent_task import agent_task

    def fake_get(path, params=None, headers=None):
        if path == "/api/v1/agent/messages/inbox":
            return {
                "messages": [
                    {
                        "message_id": "m9",
                        "message_type": "task_result",
                        "content": (
                            '{"task_id": "t-1", "status": "success", '
                            f'"result_ref": "{result_ref}", "result_hash": "{hashlib.sha256(payload).hexdigest()}"'
                            "}"
                        ),
                    }
                ]
            }
        return {}

    mock_client.get.side_effect = fake_get

    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.iter_content.return_value = [payload]
    fake_resp.raise_for_status = MagicMock()

    out_file = tmp_path / "out.json"
    with patch("aitbc_cli.commands.agent_task._daemon_available", return_value=True):
        with patch("requests.post", return_value=fake_resp) as mock_post:
            result = runner.invoke(
                agent_task,
                [
                    "result",
                    "--task-id",
                    "t-1",
                    "--coordinator-url",
                    "http://coord.local",
                    "--out",
                    str(out_file),
                ],
                obj={"output_format": "json"},
            )
    assert result.exit_code == 0, result.output
    assert out_file.read_bytes() == payload
    # result CID went to the local daemon's cat endpoint
    assert mock_post.call_args.kwargs["params"]["arg"] == result_ref


def test_hire_submits_signed_escrow(runner, mock_client):
    """hire: uploads payload, signs lock, submits task+payment, sends TaskRequest."""
    from aitbc_cli.commands.agent_task import agent_task

    wallet = _real_wallet()

    def fake_get(path, params=None, headers=None):
        if path.startswith("/v1/agents/"):
            return {"agent": {"metadata": {"wallet": "0xProvider"}}}
        if path == "/v1/tasks/escrow-config":
            return {"status": "success", "settlement_wallet": "0xSettleNode"}
        return {"messages": []}

    def fake_post(path, json=None, headers=None):
        if path == "/v1/tasks/submit":
            return {"status": "success", "escrow_id": "esc-9", "task_id": json["task_data"]["task_id"]}
        return {"status": "success", "message_id": "m-1"}

    mock_client.get.side_effect = fake_get
    mock_client.post.side_effect = fake_post

    with (
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", return_value=({"type": "ESCROW_LOCK"}, "sig")) as mock_lock,
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
        patch("aitbc_cli.commands.market.jobs._register_paid_market_job", return_value=("ak", "sec")),
    ):
        result = runner.invoke(
            agent_task,
            [
                "hire",
                "--to-agent",
                "aitbc-miner-1",
                "--service-type",
                "whisper",
                "--payload",
                "QmCID",
                "--max-price",
                "0.05",
                "--no-wait",
                "--coordinator-url",
                "http://coord.local",
            ],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output

    # Task submit carried the signed lock tx + payment fields
    submit = next(c for c in mock_client.post.call_args_list if c.args[0] == "/v1/tasks/submit")
    body = submit.kwargs["json"]
    assert body["payment"]["lock_tx"] == {"type": "ESCROW_LOCK", "signature": "sig"}
    assert body["payment"]["lock_signature"] == "sig"
    assert body["payment"]["agent"] == "0xProvider"
    assert body["payment"]["requester"] == wallet.address
    assert body["payment"]["amount"] == 1_800_000  # 0.05 AIT

    # TaskRequest went to the provider agent as a signed envelope (Phase B2 §4)
    send = next(c for c in mock_client.post.call_args_list if c.args[0] == "/api/v1/agent/messages/send")
    msg = dict(send.kwargs["json"])
    assert msg["message_type"] == "task_request"
    assert msg["recipient"] == "aitbc-miner-1"
    assert msg["content"]["payload_ref"] == "QmCID"
    assert msg["content"]["escrow_id"] == "esc-9"
    assert msg["encrypt"] is False

    from aitbc.crypto.agent_envelope import AGENT_MSG_SIGNATURE_VERSION, verify_agent_envelope

    assert msg["signer"] == wallet.address
    assert msg["signature_version"] == AGENT_MSG_SIGNATURE_VERSION
    assert msg["timestamp"] and msg["nonce"]
    signature = msg.pop("signature")
    assert verify_agent_envelope(msg, signature, wallet.address)

    # The lock tx was signed to the coordinator's settlement wallet,
    # not the buyer's local node wallet.
    assert mock_lock.call_args.kwargs["node_wallet"] == "0xSettleNode"
    assert mock_lock.call_args.kwargs["payload_ref"] == "QmCID"


def _hire_kwargs(mock_client, wallet):
    def fake_get(path, params=None, headers=None):
        if path.startswith("/v1/agents/"):
            return {"agent": {"metadata": {"wallet": "0xProvider"}}}
        if path == "/v1/tasks/escrow-config":
            return {"status": "success", "settlement_wallet": "0xSettleNode"}
        return {"messages": []}

    def fake_post(path, json=None, headers=None):
        if path == "/v1/tasks/submit":
            return {"status": "success", "escrow_id": "esc-9", "task_id": json["task_data"]["task_id"]}
        return {"status": "success", "message_id": "m-1"}

    mock_client.get.side_effect = fake_get
    mock_client.post.side_effect = fake_post
    return wallet


def _invoke_hire(runner, service_type):
    from aitbc_cli.commands.agent_task import agent_task

    return runner.invoke(
        agent_task,
        [
            "hire",
            "--to-agent",
            "aitbc-miner-1",
            "--service-type",
            service_type,
            "--payload",
            "QmCID",
            "--max-price",
            "0.05",
            "--no-wait",
            "--coordinator-url",
            "http://coord.local",
        ],
        obj={"output_format": "json"},
    )


def test_hire_gated_service_carries_shop_access(runner, mock_client):
    """#2743: whisper/ffmpeg TaskRequests must carry the shop-gate triple —
    the provider's gated endpoint 401s without it. The market token registers
    bound to the task's on-chain escrow (payload.escrow_job_id=task_id), and
    the market job id must be minted before the ESCROW_LOCK is signed so the
    lock payload can name it (payload.market_job_id — the #2326 alias binding
    the access-token verify enforces; without it the token 404s live)."""

    wallet = _hire_kwargs(mock_client, _real_wallet())
    register = MagicMock(return_value=("ak", "sec"))
    lock = MagicMock(return_value=({"type": "ESCROW_LOCK"}, "sig"))

    with (
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", lock),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
        patch("aitbc_cli.commands.market.jobs._register_paid_market_job", register),
    ):
        result = _invoke_hire(runner, "whisper")

    assert result.exit_code == 0, result.output
    register.assert_called_once()
    call = register.call_args
    market_job_id = call.args[1]
    assert market_job_id.startswith("ataskmkt_")
    assert call.kwargs["access_key"] and call.kwargs["access_secret"]
    # The on-chain ESCROW_LOCK is keyed by task_id — the token binds to it.
    assert call.kwargs["escrow_job_id"].startswith("atask_")
    # #3968: the atask escrow settles on its own rail — the market job is a
    # token record only, so its payment must never be adopted/settled.
    assert call.kwargs["token_only"] is True
    assert call.args[5] == "whisper"  # service_type positional

    # The signed lock payload must name the market job — the market service's
    # alias-claim check (_alias_lock_binds_market_job) reads it back from the
    # lock tx and denies the token when it is absent.
    lock.assert_called_once()
    assert lock.call_args.kwargs["market_job_id"] == market_job_id

    send = next(c for c in mock_client.post.call_args_list if c.args[0] == "/api/v1/agent/messages/send")
    content = send.kwargs["json"]["content"]
    assert content["access_key"] == call.kwargs["access_key"]
    assert content["access_secret"] == call.kwargs["access_secret"]
    assert content["access_job_id"] == market_job_id


def test_hire_ungated_service_skips_shop_access(runner, mock_client):
    """#2743: ollama/ipfs tasks are not shop-gated — no token, no registration."""
    wallet = _hire_kwargs(mock_client, _real_wallet())
    register = MagicMock(return_value=("ak", "sec"))
    lock = MagicMock(return_value=({"type": "ESCROW_LOCK"}, "sig"))

    with (
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", lock),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
        patch("aitbc_cli.commands.market.jobs._register_paid_market_job", register),
    ):
        result = _invoke_hire(runner, "ollama")

    assert result.exit_code == 0, result.output
    register.assert_not_called()
    # Ungated types sign the lock exactly as before — no market_job_id binding.
    assert lock.call_args.kwargs["market_job_id"] is None
    send = next(c for c in mock_client.post.call_args_list if c.args[0] == "/api/v1/agent/messages/send")
    content = send.kwargs["json"]["content"]
    assert "access_key" not in content
    assert "access_secret" not in content
    assert "access_job_id" not in content


def test_hire_provider_lookup_sends_signed_headers(runner, mock_client):
    """#2431: GET /v1/agents/{provider} is principal-gated — hire must sign
    the read as the buyer agent or every wallet-bound buyer gets 401 before
    the escrow lock is built."""
    import os

    from aitbc_cli.commands.agent_task import agent_task

    wallet = _real_wallet()

    def fake_get(path, params=None, headers=None):
        if path.startswith("/v1/agents/"):
            return {"agent": {"metadata": {"wallet": "0xProvider"}}}
        if path == "/v1/tasks/escrow-config":
            return {"status": "success", "settlement_wallet": "0xSettleNode"}
        return {"messages": []}

    def fake_post(path, json=None, headers=None):
        if path == "/v1/tasks/submit":
            return {"status": "success", "escrow_id": "esc-9", "task_id": json["task_data"]["task_id"]}
        return {"status": "success", "message_id": "m-1"}

    mock_client.get.side_effect = fake_get
    mock_client.post.side_effect = fake_post

    with (
        patch.dict("os.environ", {}, clear=False),
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", return_value=({"type": "ESCROW_LOCK"}, "sig")),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
    ):
        os.environ.pop("AGENT_ID", None)
        result = runner.invoke(
            agent_task,
            [
                "hire",
                "--to-agent",
                "aitbc-miner-1",
                "--service-type",
                "ollama",
                "--payload",
                "QmCID",
                "--max-price",
                "0.05",
                "--no-wait",
                "--coordinator-url",
                "http://coord.local",
            ],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output

    lookup = next(c for c in mock_client.get.call_args_list if c.args[0] == "/v1/agents/aitbc-miner-1")
    headers = lookup.kwargs.get("headers") or {}
    assert headers.get("X-Agent-Id") == f"buyer-{os.uname().nodename}"
    assert headers.get("X-Agent-Signature")
    assert headers.get("X-Agent-Timestamp")
    assert headers.get("X-Agent-Nonce")


# --- ESCROW-TO-2 (#455): settlement wallet order --------------------------
#
# The escrow lock `to` must be the settlement node's node wallet (custody
# address), not the consensus proposer id. _settlement_wallet order:
# coordinator /v1/tasks/escrow-config -> RPC /health node_wallet ->
# warned HUB_PROPOSER_ID.


def test_settlement_wallet_prefers_health_over_hub_proposer():
    """hub_proposer_id set but /health answers: the /health wallet wins."""
    from types import SimpleNamespace

    from aitbc_cli.commands.agent_task import _settlement_wallet

    client = MagicMock()
    client.get.return_value = {}  # coordinator names no settlement_wallet
    config = SimpleNamespace(hub_proposer_id="0xPROP")
    with patch("aitbc_cli.utils.escrow.get_node_wallet", return_value="0xHEALTH") as g:
        assert _settlement_wallet(client, config, SimpleNamespace(), "http://rpc:8202") == "0xHEALTH"
    g.assert_called_once()


def test_settlement_wallet_warned_hub_proposer_fallback(capsys):
    """No coordinator answer and no /health: HUB_PROPOSER_ID is the warned
    last resort."""
    from types import SimpleNamespace

    from aitbc_cli.commands.agent_task import _settlement_wallet

    client = MagicMock()
    client.get.side_effect = Exception("no endpoint")
    config = SimpleNamespace(hub_proposer_id="0xPROP")
    with patch("aitbc_cli.utils.escrow.get_node_wallet", side_effect=Exception("no health")):
        assert _settlement_wallet(client, config, SimpleNamespace(), "http://rpc:8202") == "0xPROP"
    assert "consensus proposer" in capsys.readouterr().out


def test_settlement_wallet_coordinator_wins():
    """The coordinator's escrow-config still outranks everything else."""
    from types import SimpleNamespace

    from aitbc_cli.commands.agent_task import _settlement_wallet

    client = MagicMock()
    client.get.return_value = {"settlement_wallet": "0xCOORD"}
    config = SimpleNamespace(hub_proposer_id="0xPROP")
    with patch("aitbc_cli.utils.escrow.get_node_wallet", side_effect=AssertionError("must not be called")):
        assert _settlement_wallet(client, config, SimpleNamespace(), "http://rpc:8202") == "0xCOORD"


def _discover_client(bound_agent_id):
    """Client whose /v1/agents/discover scan returns one wallet-bound agent."""
    client = MagicMock()
    client.post.return_value = {"agents": [{"agent_id": bound_agent_id, "identity_address": "0xBound"}]}
    return client


def test_resolve_buyer_agent_explicit_wins():
    """--from-agent beats wallet binding and $AGENT_ID."""
    from aitbc_cli.commands.agent_task import _resolve_buyer_agent

    client = _discover_client("bound-agent")
    with patch.dict("os.environ", {"AGENT_ID": "env-agent"}):
        assert _resolve_buyer_agent(client, "flag-agent", "0xBound") == "flag-agent"
    client.post.assert_not_called()


def test_resolve_buyer_agent_env_wins_over_wallet():
    from aitbc_cli.commands.agent_task import _resolve_buyer_agent

    client = _discover_client("bound-agent")
    with patch.dict("os.environ", {"AGENT_ID": "env-agent"}):
        assert _resolve_buyer_agent(client, None, "0xBound") == "env-agent"
    client.post.assert_not_called()


def test_resolve_buyer_agent_wallet_binding_used():
    """No explicit agent: the wallet-bound agent replaces buyer-<hostname>."""
    import os

    from aitbc_cli.commands import agent_task as mod

    client = _discover_client("scenario-agent")
    # scan_agents_for_identity canonicalizes addresses; match whatever the
    # registry scan returns by agent_id regardless of address compare —
    # patch the helper to isolate resolution order.
    with patch.object(mod, "scan_agents_for_identity", return_value=("scenario-agent", None)) as m:
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("AGENT_ID", None)
            assert mod._resolve_buyer_agent(client, None, "0xWALLET") == "scenario-agent"
    m.assert_called_once_with(client, "0xWALLET")


def test_resolve_buyer_agent_hostname_fallback():
    """No explicit agent and no wallet binding: buyer-<hostname> as before."""
    import os

    from aitbc_cli.commands import agent_task as mod

    client = MagicMock()
    client.post.side_effect = Exception("registry down")
    with patch.dict("os.environ", {}, clear=False):
        os.environ.pop("AGENT_ID", None)
        result = mod._resolve_buyer_agent(client, None, "0xWALLET")
    assert result == f"buyer-{os.uname().nodename}"


def test_resolve_buyer_agent_no_wallet_hostname_fallback():
    """--no-sign path: no wallet address, so no registry lookup at all."""
    from aitbc_cli.commands import agent_task as mod

    client = MagicMock()
    with patch.object(mod, "scan_agents_for_identity", side_effect=AssertionError("must not scan")):
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("AGENT_ID", None)
            assert mod._resolve_buyer_agent(client, None, None) == f"buyer-{os.uname().nodename}"


def test_resolve_buyer_agent_warns_on_scan_failure(capsys):
    """#2732: a failed registry scan must not silently fall back — the
    hostname default produces a guaranteed 401 at the provider lookup."""
    import os

    from aitbc_cli.commands import agent_task as mod

    client = MagicMock()
    client.post.side_effect = RuntimeError("401 unauthorized")
    with patch.dict("os.environ", {}, clear=False):
        os.environ.pop("AGENT_ID", None)
        result = mod._resolve_buyer_agent(client, None, "0xWALLET")
    assert result == f"buyer-{os.uname().nodename}"
    captured = capsys.readouterr()
    assert "registry scan failed" in (captured.out + captured.err).lower()


def test_resolve_provider_wallet_401_is_actionable():
    """#2732: a principal-gate 401 on the provider lookup aborts with
    registration/--from-agent guidance instead of a bare 'could not look up'."""
    from types import SimpleNamespace

    import pytest

    from aitbc_cli.commands.agent_task import _resolve_provider_wallet
    from aitbc_cli.utils.error_handling import CLIError

    exc = RuntimeError("401 Unauthorized")
    exc.response = SimpleNamespace(status_code=401)  # type: ignore[attr-defined]
    client = MagicMock()
    client.get.side_effect = exc
    wallet = _real_wallet()

    with pytest.raises(CLIError, match="registered and bound"):
        _resolve_provider_wallet(client, "aitbc-miner-1", signing_agent_id="buyer-x", signing_key=wallet.key.hex())


def test_resolve_provider_wallet_public_projection_identity_address():
    """#3929: the #3424 public projection omits metadata.wallet/endpoints for
    non-owner callers but carries identity_address — the bound payout wallet.
    hire must fall back to it instead of aborting 'no wallet in registry'."""
    from aitbc_cli.commands.agent_task import _resolve_provider_wallet

    client = MagicMock()
    client.get.return_value = {
        "status": "success",
        "agent": {
            "agent_id": "aitbc-miner-1",
            "identity_address": "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2",
            "identity_verified": True,
        },
    }
    assert _resolve_provider_wallet(client, "aitbc-miner-1") == "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"


def test_resolve_provider_wallet_metadata_still_wins():
    """Full-record callers keep precedence: metadata.wallet beats identity_address."""
    from aitbc_cli.commands.agent_task import _resolve_provider_wallet

    client = MagicMock()
    client.get.return_value = {
        "status": "success",
        "agent": {
            "agent_id": "aitbc-miner-1",
            "metadata": {"wallet": "0xMeta"},
            "identity_address": "0xIdentity",
        },
    }
    assert _resolve_provider_wallet(client, "aitbc-miner-1") == "0xMeta"


# --- #2983/#2979: implicit buyer agent self-registration ------------------
#
# Under advisory/enforce agent auth every registry read is principal-gated,
# so hire's implicit ``buyer-<host>`` principal must be registered +
# wallet-bound or every signed read 401s before escrow. Hire now
# self-registers the implicit agent; explicit --from-agent identities are
# never auto-registered.


def _http_exc(status: int) -> RuntimeError:
    from types import SimpleNamespace

    exc = RuntimeError(f"HTTP {status}")
    exc.response = SimpleNamespace(status_code=status)  # type: ignore[attr-defined]
    return exc


def test_ensure_buyer_agent_binding_auto_registers_implicit():
    """#2983: an implicit buyer agent that cannot authenticate self-registers
    bound to the signing wallet (identity attestation over a nonce)."""
    import os

    # kept for parity with _http_exc
    from types import SimpleNamespace  # noqa: F401

    from aitbc_cli.commands import agent_task as mod

    wallet = _real_wallet()
    buyer = f"buyer-{os.uname().nodename}"
    client = MagicMock()

    def fake_get(path, params=None, headers=None):
        if path == f"/v1/agents/{buyer}":
            raise _http_exc(401)
        if path == "/v1/agents/nonce":
            return {"status": "success", "nonce": "n-1", "chain_id": "ait-mainnet"}
        return {}

    client.get.side_effect = fake_get
    client.post.return_value = {"status": "success", "agent_id": buyer}

    with patch.dict("os.environ", {}, clear=False):
        os.environ.pop("AGENT_ID", None)
        note = mod._ensure_buyer_agent_binding(client, buyer, wallet.address, wallet.key.hex(), auto_register=True)
    assert note is None

    register = next(c for c in client.post.call_args_list if c.args[0] == "/v1/agents/register")
    payload = register.kwargs["json"]
    assert payload["agent_id"] == buyer
    assert payload["identity_address"].lower() == wallet.address.lower()
    assert payload["identity_nonce"] == "n-1"
    assert payload["identity_proof"]
    assert payload["metadata"]["wallet"].lower() == wallet.address.lower()


def test_ensure_buyer_agent_binding_explicit_never_auto_registers():
    """#2983: --from-agent identities are operator-named — a 404 surfaces
    registration guidance, never a silent registration POST."""
    from aitbc_cli.commands import agent_task as mod

    wallet = _real_wallet()
    client = MagicMock()
    client.get.side_effect = _http_exc(404)

    note = mod._ensure_buyer_agent_binding(client, "operator-agent", wallet.address, wallet.key.hex(), auto_register=False)
    assert note is not None and "not registered" in note
    client.post.assert_not_called()


def test_ensure_buyer_agent_binding_foreign_binding_no_register():
    """A wallet-bound agent that resolves OK but names a different identity
    gets the mismatch note — auto-register must not attempt a rebind."""
    from aitbc_cli.commands import agent_task as mod

    wallet = _real_wallet()
    client = MagicMock()
    client.get.return_value = {"agent": {"identity_address": "0x" + "99" * 20}}

    note = mod._ensure_buyer_agent_binding(client, "agent-x", wallet.address, wallet.key.hex(), auto_register=True)
    assert note is not None and "bound to identity" in note
    client.post.assert_not_called()


def test_ensure_buyer_agent_binding_already_bound_ok():
    """Registered + bound to the signing wallet: no register POST at all."""
    from aitbc_cli.commands import agent_task as mod

    wallet = _real_wallet()
    client = MagicMock()
    client.get.return_value = {"agent": {"identity_address": wallet.address}}

    note = mod._ensure_buyer_agent_binding(client, "buyer-x", wallet.address, wallet.key.hex(), auto_register=True)
    assert note is None
    client.post.assert_not_called()


def test_hire_auto_registers_buyer_then_submits(runner, mock_client):
    """#2983 end-to-end: implicit hire whose buyer-agent read 401s
    self-registers, then the provider lookup and task submit proceed signed."""
    import os

    from aitbc_cli.commands.agent_task import agent_task

    wallet = _real_wallet()
    buyer = f"buyer-{os.uname().nodename}"

    def fake_get(path, params=None, headers=None):
        if path == f"/v1/agents/{buyer}":
            raise _http_exc(401)
        if path == "/v1/agents/nonce":
            return {"status": "success", "nonce": "n-1", "chain_id": "ait-mainnet"}
        if path.startswith("/v1/agents/"):
            return {"agent": {"metadata": {"wallet": "0xProvider"}}}
        if path == "/v1/tasks/escrow-config":
            return {"status": "success", "settlement_wallet": "0xSettleNode"}
        return {"messages": []}

    def fake_post(path, json=None, headers=None):
        if path == "/v1/tasks/submit":
            return {"status": "success", "escrow_id": "esc-9", "task_id": json["task_data"]["task_id"]}
        if path == "/v1/agents/register":
            return {"status": "success", "agent_id": (json or {}).get("agent_id")}
        return {"status": "success", "message_id": "m-1"}

    mock_client.get.side_effect = fake_get
    mock_client.post.side_effect = fake_post

    with (
        patch.dict("os.environ", {}, clear=False),
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", return_value=({"type": "ESCROW_LOCK"}, "sig")),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
    ):
        os.environ.pop("AGENT_ID", None)
        result = runner.invoke(
            agent_task,
            [
                "hire",
                "--to-agent",
                "aitbc-miner-1",
                "--service-type",
                "ollama",
                "--payload",
                "QmCID",
                "--max-price",
                "0.05",
                "--no-wait",
                "--coordinator-url",
                "http://coord.local",
            ],
            obj={"output_format": "json"},
        )
    assert result.exit_code == 0, result.output

    register = next(c for c in mock_client.post.call_args_list if c.args[0] == "/v1/agents/register")
    assert register.kwargs["json"]["agent_id"] == buyer
    assert register.kwargs["json"]["identity_address"].lower() == wallet.address.lower()

    submit = next(c for c in mock_client.post.call_args_list if c.args[0] == "/v1/tasks/submit")
    assert submit.kwargs["json"]["task_data"]["buyer_agent"] == buyer
    submit_headers = submit.kwargs.get("headers") or {}
    assert submit_headers.get("X-Agent-Id") == buyer


def _shop_gate_offer_patches(register):
    """#4450: offer-resolution + registration patches for gated hire pins."""
    offer = {
        "service_type": "whisper",
        "model": "whisper-1",
        "offer_id": "sw_offer_whisper",
        "plugin_id": "whisper-whisper-1",
        "provider_address": "0xProvider",
        "status": "active",
    }
    fake_market = MagicMock()
    fake_market.get.return_value = {"offers": [offer]}
    from types import SimpleNamespace

    return (
        patch("aitbc_cli.commands.market.jobs._register_paid_market_job", register),
        patch("aitbc_cli.commands.market.jobs.AITBCHTTPClient", return_value=fake_market),
        patch(
            "aitbc_cli.commands.market.jobs.get_config",
            return_value=SimpleNamespace(hub_discovery_url="http://hub.local"),
        ),
    )


def test_hire_gated_service_registers_with_resolved_offer(runner, mock_client):
    """#4450: the shop token must name the provider's whisper offer — verify
    answers provider/service_type/model from the offer's service row."""
    wallet = _hire_kwargs(mock_client, _real_wallet())
    register = MagicMock(return_value=("ak", "sec"))
    lock = MagicMock(return_value=({"type": "ESCROW_LOCK"}, "sig"))
    p_reg, p_client, p_cfg = _shop_gate_offer_patches(register)

    with (
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", lock),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
        p_reg,
        p_client,
        p_cfg,
    ):
        result = _invoke_hire(runner, "whisper")

    assert result.exit_code == 0, result.output
    offer_arg = register.call_args.args[2]
    assert offer_arg["offer_id"] == "sw_offer_whisper"
    assert offer_arg["plugin_id"] == "whisper-whisper-1"
    assert offer_arg["model"] == "whisper-1"


def test_hire_gated_service_aborts_when_token_registration_fails(runner, mock_client):
    """#4450: registration now precedes the escrow lock — a failed token mint
    must abort before any lock is signed (no paid work without access)."""
    wallet = _hire_kwargs(mock_client, _real_wallet())
    register = MagicMock(return_value=None)
    lock = MagicMock(return_value=({"type": "ESCROW_LOCK"}, "sig"))

    with (
        patch("aitbc_cli.commands.agent_task._resolve_payload_ref", return_value="QmCID"),
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.utils.escrow.create_signed_escrow_lock", lock),
        patch("aitbc_cli.commands.agent_task._get_blockchain_rpc_url", return_value="http://rpc.local:8202"),
        patch("aitbc_cli.commands.market.jobs._register_paid_market_job", register),
    ):
        result = _invoke_hire(runner, "whisper")

    assert result.exit_code != 0, result.output
    lock.assert_not_called()
    assert not any(c.args[0] == "/v1/tasks/submit" for c in mock_client.post.call_args_list)
