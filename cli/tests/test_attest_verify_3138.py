"""#3138 AUDIT-IPFS-1 — the buyer-review gate must verify before attesting.

CRIT: ``hire --wait`` auto-attested ``result_hash`` straight from the
provider's message — no fetch, no recompute — so a provider could claim any
self-consistent hash and collect payment through the buyer's own automated
attestation. Manual ``agent-task attest`` was equally blind. These pins
drive the real verification helper and both attestation entry points; every
headline pin dies on the unfixed code.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

pytest.importorskip("eth_account", reason="envelope signing tests need eth-account")

from eth_account import Account  # noqa: E402

PAYLOAD = b'{"text": "the reviewed transcript"}'
PAYLOAD_HASH = hashlib.sha256(PAYLOAD).hexdigest()
RESULT_REF = "bafyResult" + "c" * 48
TASK_RESULT = {
    "task_id": "t-1",
    "status": "success",
    "result_ref": RESULT_REF,
    "result_hash": PAYLOAD_HASH,
}


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.base_url = "http://coord.local"
    client.headers = {}
    with patch("aitbc_cli.commands.agent_task.AITBCHTTPClient", return_value=client):
        with patch(
            "aitbc_cli.commands.agent_task.get_config",
            return_value=MagicMock(agent_coordinator_url="http://coord.local", blockchain_rpc_url="http://rpc.local:8202"),
        ):
            yield client


def _maybe_attest(**overrides):
    """Call the real ``_maybe_attest_task_result`` with fetch stubbed."""
    from aitbc_cli.commands.agent_task import _maybe_attest_task_result

    kwargs = {
        "client": MagicMock(),
        "config": MagicMock(),
        "buyer_agent": "buyer-1",
        "provider_agent": "prov-1",
        "task_id": "t-1",
        "result": dict(TASK_RESULT),
        "accepted_price": None,
        "max_price_ait": Decimal("0.05"),
        "offer_id": "o1",
        "buyer_address": "0xBuyer",
        "provider_wallet": "0xProv",
        "private_key": "0x" + "42" * 32,
        "signing": None,
        "signing_key": None,
    }
    kwargs.update(overrides)
    return _maybe_attest_task_result(**cast(Any, kwargs))


class TestResultVerifiedForAttestation:
    def test_matching_bytes_verify(self):
        from aitbc_cli.commands.agent_task import _result_verified_for_attestation

        with patch(
            "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
            return_value=(PAYLOAD, "local-swarm", None),
        ):
            ok, reason = _result_verified_for_attestation(MagicMock(), "t-1", "buyer-1", None, dict(TASK_RESULT))
        assert ok, reason

    def test_hash_mismatch_fails(self):
        from aitbc_cli.commands.agent_task import _result_verified_for_attestation

        with patch(
            "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
            return_value=(b"substituted bytes", "coordinator-proxy", None),
        ):
            ok, reason = _result_verified_for_attestation(MagicMock(), "t-1", "buyer-1", None, dict(TASK_RESULT))
        assert not ok
        assert "mismatch" in reason

    def test_fetch_failure_fails(self):
        from aitbc_cli.commands.agent_task import _result_verified_for_attestation

        with patch(
            "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
            return_value=(None, "", "local swarm failed; proxy failed"),
        ):
            ok, reason = _result_verified_for_attestation(MagicMock(), "t-1", "buyer-1", None, dict(TASK_RESULT))
        assert not ok
        assert "fetch failed" in reason

    def test_missing_ref_or_hash_fails(self):
        from aitbc_cli.commands.agent_task import _result_verified_for_attestation

        ok, _ = _result_verified_for_attestation(MagicMock(), "t-1", "buyer-1", None, {"task_id": "t-1", "status": "success"})
        assert not ok


class TestAutoAttestGate:
    """``hire --wait`` must not attest bytes it never fetched."""

    def test_verified_result_attests(self):
        with (
            patch(
                "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
                return_value=(PAYLOAD, "local-swarm", None),
            ),
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            _maybe_attest()
        attest_mock.assert_called_once()

    def test_mismatched_result_does_not_attest(self):
        """HEADLINE PIN: provider-claimed hash + substituted bytes → no attest."""
        with (
            patch(
                "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
                return_value=(b"garbage the provider actually served", "coordinator-proxy", None),
            ),
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            _maybe_attest()
        attest_mock.assert_not_called()

    def test_unfetchable_result_does_not_attest(self):
        """HEADLINE PIN: content gone → no blind attestation, escrow refunds."""
        with (
            patch(
                "aitbc_cli.commands.agent_task._try_retrieve_result_bytes",
                return_value=(None, "", "proxy failed (HTTP 502)"),
            ),
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            _maybe_attest()
        attest_mock.assert_not_called()

    def test_missing_private_key_still_skips(self):
        """Guard: the no-key path is unchanged — warn and return before fetch."""
        with (
            patch("aitbc_cli.commands.agent_task._try_retrieve_result_bytes") as fetch_mock,
            patch("aitbc_cli.commands.agent_task._attest_task_result") as attest_mock,
        ):
            _maybe_attest(private_key=None)
        fetch_mock.assert_not_called()
        attest_mock.assert_not_called()


def _attest_invoke(runner, mock_client, extra_args=()):
    """Drive the real ``attest`` command with inbox + escrow stubbed."""
    from aitbc_cli.commands.agent_task import agent_task

    wallet = Account.from_key("0x" + "42" * 32)
    inbox = [
        {
            "message_type": "task_quote",
            "content": {"task_id": "t-1", "price": "0.02", "offer_id": "o1"},
        },
        {
            "message_type": "task_result",
            "sender": "prov-1",
            "content": dict(TASK_RESULT),
        },
    ]
    mock_client.get.side_effect = lambda path, params=None, headers=None: (
        {"messages": inbox} if path == "/api/v1/agent/messages/inbox" else {}
    )
    with (
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.commands.agent_task._resolve_buyer_agent", return_value="buyer-1"),
        patch("aitbc_cli.commands.agent_task._task_escrow", return_value={"agent": "0xProvWallet"}),
        patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
    ):
        result = runner.invoke(
            agent_task,
            ["attest", "--task-id", "t-1", "--coordinator-url", "http://coord.local", *extra_args],
            obj={"output_format": "json"},
        )
    return result, attest_mock


class TestManualAttestGate:
    def test_failed_verification_aborts(self, runner, mock_client):
        """HEADLINE PIN: manual attest refuses unverified bytes by default."""
        with patch(
            "aitbc_cli.commands.agent_task._result_verified_for_attestation",
            return_value=(False, "sha256 mismatch"),
        ):
            result, attest_mock = _attest_invoke(runner, mock_client)
        assert result.exit_code != 0
        attest_mock.assert_not_called()

    def test_verified_result_attests(self, runner, mock_client):
        with patch(
            "aitbc_cli.commands.agent_task._result_verified_for_attestation",
            return_value=(True, ""),
        ):
            result, attest_mock = _attest_invoke(runner, mock_client)
        assert result.exit_code == 0, result.output
        attest_mock.assert_called_once()

    def test_allow_unverified_is_explicit_escape(self, runner, mock_client):
        """--allow-unverified attests anyway — the out-of-band review escape."""
        with patch(
            "aitbc_cli.commands.agent_task._result_verified_for_attestation",
            return_value=(False, "sha256 mismatch"),
        ):
            result, attest_mock = _attest_invoke(runner, mock_client, extra_args=["--allow-unverified"])
        assert result.exit_code == 0, result.output
        attest_mock.assert_called_once()


def _stream_response(content: bytes):
    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.iter_content.return_value = [content]
    resp.raise_for_status = MagicMock()
    resp.headers = {}
    return resp


class TestResultCommandEnforcesHash:
    def test_mismatched_fetch_aborts_without_writing(self, runner, mock_client, tmp_path):
        """#3138 MEDIUM: detection without enforcement → substituted bytes
        must not be presented as the result."""
        mock_client.get.side_effect = lambda path, params=None, headers=None: (
            {
                "messages": [
                    {
                        "message_id": "m9",
                        "message_type": "task_result",
                        "content": (
                            '{"task_id": "t-1", "status": "success", '
                            f'"result_ref": "{RESULT_REF}", "result_hash": "{PAYLOAD_HASH}"'
                            "}"
                        ),
                    }
                ]
            }
            if path == "/api/v1/agent/messages/inbox"
            else {}
        )
        out_file = tmp_path / "out.json"
        from aitbc_cli.commands.agent_task import agent_task

        with patch("aitbc_cli.commands.agent_task._daemon_available", return_value=False):
            with patch("requests.get", return_value=_stream_response(b"attacker bytes")):
                result = runner.invoke(
                    agent_task,
                    ["result", "--task-id", "t-1", "--coordinator-url", "http://coord.local", "--out", str(out_file)],
                    obj={"output_format": "json"},
                )
        assert result.exit_code != 0
        assert not out_file.exists()
