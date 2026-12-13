"""#4624 pins — hire --wait attestation retry and ``attest --from-agent``.

The S54 replay showed ``hire --wait`` print ``status: success`` while the
escrow stayed ``locked``: the one-shot result verification ran before the
result CID finished propagating, attestation was skipped silently, and the
buyer had to seal by hand — but ``agent-task attest`` had no ``--from-agent``
to act as the buyer agent.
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


def _maybe_attest(**overrides):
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
        "verify_retry_seconds": 0,
    }
    kwargs.update(overrides)
    return _maybe_attest_task_result(**cast(Any, kwargs))


class TestAttestVerifyRetry:
    def test_retries_until_bytes_propagate(self):
        """HEADLINE PIN: a fetch that fails while the CID propagates must not
        end attestation — the second attempt verifies and seals."""
        with (
            patch(
                "aitbc_cli.commands.agent_task._result_verified_for_attestation",
                side_effect=[(False, "fetch failed"), (True, "")],
            ) as verify_mock,
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            assert _maybe_attest(verify_attempts=3) is True
        assert verify_mock.call_count == 2
        attest_mock.assert_called_once()

    def test_all_attempts_failing_never_attests(self):
        with (
            patch(
                "aitbc_cli.commands.agent_task._result_verified_for_attestation",
                return_value=(False, "fetch failed"),
            ) as verify_mock,
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            assert _maybe_attest(verify_attempts=3) is False
        assert verify_mock.call_count == 3
        attest_mock.assert_not_called()

    def test_single_attempt_is_still_the_default(self):
        """Guard: callers that do not opt into retries keep one-shot behaviour."""
        with (
            patch(
                "aitbc_cli.commands.agent_task._result_verified_for_attestation",
                return_value=(False, "fetch failed"),
            ) as verify_mock,
            patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True) as attest_mock,
        ):
            assert _maybe_attest() is False
        assert verify_mock.call_count == 1
        attest_mock.assert_not_called()

    def test_non_success_result_returns_false_without_fetch(self):
        with (
            patch("aitbc_cli.commands.agent_task._result_verified_for_attestation") as verify_mock,
            patch("aitbc_cli.commands.agent_task._attest_task_result") as attest_mock,
        ):
            assert _maybe_attest(result={"task_id": "t-1", "status": "failed"}, verify_attempts=3) is False
        verify_mock.assert_not_called()
        attest_mock.assert_not_called()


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


def _attest_invoke(runner, mock_client, extra_args=()):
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
        patch("aitbc_cli.commands.agent_task._resolve_buyer_agent", return_value="buyer-1") as resolve_mock,
        patch("aitbc_cli.commands.agent_task._task_escrow", return_value={"agent": "0xProvWallet"}),
        patch(
            "aitbc_cli.commands.agent_task._result_verified_for_attestation",
            return_value=(True, ""),
        ),
        patch("aitbc_cli.commands.agent_task._attest_task_result", return_value=True),
    ):
        result = runner.invoke(
            agent_task,
            ["attest", "--task-id", "t-1", "--coordinator-url", "http://coord.local", *extra_args],
            obj={"output_format": "json"},
        )
    return result, resolve_mock


class TestAttestFromAgent:
    def test_from_agent_reaches_buyer_resolution(self, runner, mock_client):
        """HEADLINE PIN: `attest --from-agent` must select the buyer inbox —
        without it the command could not act as the escrow's buyer agent."""
        result, resolve_mock = _attest_invoke(runner, mock_client, extra_args=["--from-agent", "buyer-hub"])
        assert result.exit_code == 0, result.output
        resolve_mock.assert_called_once()
        assert resolve_mock.call_args.args[1] == "buyer-hub"

    def test_default_resolution_unchanged(self, runner, mock_client):
        result, resolve_mock = _attest_invoke(runner, mock_client)
        assert result.exit_code == 0, result.output
        resolve_mock.assert_called_once()
        assert resolve_mock.call_args.args[1] is None
