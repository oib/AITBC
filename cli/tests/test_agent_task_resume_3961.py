"""#3961 pins — `agent-task resume` for `hire --no-wait` tasks.

``--no-wait`` returns after TaskRequest; the quote→accept→attest loop only
runs under ``--wait``. ``resume`` recovers the negotiation: resolves the
escrow's escrow_id/amount cap, discovers the provider from the inbox (or
``--to-agent``), short-circuits on terminal escrows, then delegates to the
same ``_wait_for_task_result`` loop hire uses.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

pytest.importorskip("eth_account", reason="envelope signing tests need eth-account")

from eth_account import Account  # noqa: E402

_TEST_KEY = "0x" + "42" * 32


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.get.return_value = {"status": "success"}
    client.post.return_value = {"status": "success", "message_id": "msg-1"}
    with patch("aitbc_cli.commands.agent_task.AITBCHTTPClient", return_value=client):
        with patch(
            "aitbc_cli.commands.agent_task.get_config",
            return_value=MagicMock(agent_coordinator_url="http://coord.local", blockchain_rpc_url="http://rpc.local:8202"),
        ):
            yield client


def _wallet():
    return Account.from_key(_TEST_KEY)


def _escrow(**overrides):
    row = {
        "task_id": "t-1",
        "escrow_id": "esc-9",
        "escrow_status": "locked",
        "amount": 1_080_000,  # 0.03 AIT
        "agent": "0xProvider",
    }
    row.update(overrides)
    return row


def _wire(mock_client, escrow=None, inbox_messages=None, provider_wallet="0xProvider"):
    """Route GETs for escrow + inbox + provider registry."""
    escrow = _escrow() if escrow is None else escrow
    inbox_messages = inbox_messages if inbox_messages is not None else []

    def fake_get(path, params=None, headers=None):
        if path == "/v1/tasks/t-1/escrow":
            return {"status": "success", "escrow": escrow}
        if path == "/api/v1/agent/messages/inbox":
            return {"messages": inbox_messages}
        if path.startswith("/v1/agents/"):
            return {"agent": {"agent_id": "aitbc-miner-1", "metadata": {"wallet": provider_wallet}}}
        return {"status": "success"}

    mock_client.get.side_effect = fake_get


def _quote_message(sender="aitbc-miner-1", price="0.02"):
    return {
        "message_id": "m-q",
        "message_type": "task_quote",
        "sender": sender,
        "content": f'{{"task_id": "t-1", "price": "{price}", "offer_id": "whisper-base"}}',
    }


def _invoke_resume(runner, extra_args=None, wait_seconds="30"):
    from aitbc_cli.commands.agent_task import agent_task

    args = [
        "resume",
        "--task-id",
        "t-1",
        "--from-agent",
        "buyer-x",
        "--wait-seconds",
        wait_seconds,
        "--coordinator-url",
        "http://coord.local",
    ]
    args += extra_args or []
    return runner.invoke(agent_task, args, obj={"output_format": "json"})


def _patch_wallet_and_wait(mock_wait):
    wallet = _wallet()
    return (
        patch(
            "aitbc_cli.commands.agent_task.load_wallet_for_payment",
            return_value=(wallet.address, wallet.key.hex(), "w1"),
        ),
        patch("aitbc_cli.commands.agent_task._ensure_buyer_agent_binding", return_value=None),
        patch("aitbc_cli.commands.agent_task._wait_for_task_result", mock_wait),
    )


def test_resume_in_group_help(runner):
    from aitbc_cli.commands.agent_task import agent_task

    result = runner.invoke(agent_task, ["--help"], obj={"output_format": "table"})
    assert result.exit_code == 0
    assert "resume" in result.output


def test_resume_terminal_escrow_short_circuits(runner, mock_client):
    _wire(mock_client, escrow=_escrow(escrow_status="released"))
    wait = MagicMock()
    p1, p2, p3 = _patch_wallet_and_wait(wait)
    with p1, p2, p3:
        result = _invoke_resume(runner)
    assert result.exit_code == 0, result.output
    assert "already released" in result.output
    wait.assert_not_called()


def test_resume_missing_escrow_aborts(runner, mock_client):
    def fake_get(path, params=None, headers=None):
        if path == "/v1/tasks/t-1/escrow":
            return {"status": "success", "escrow": None}
        return {"status": "success"}

    mock_client.get.side_effect = fake_get
    p1, p2, p3 = _patch_wallet_and_wait(MagicMock())
    with p1, p2, p3:
        result = _invoke_resume(runner)
    assert result.exit_code != 0
    assert "No escrow found" in result.output


def test_resume_accepts_quote_via_wait_loop(runner, mock_client):
    """Locked escrow + pending quote → provider discovered from inbox, wait
    loop invoked with the escrow's own id/amount cap."""
    _wire(mock_client, inbox_messages=[_quote_message()])
    wait = MagicMock()
    p1, p2, p3 = _patch_wallet_and_wait(wait)
    with p1, p2, p3:
        result = _invoke_resume(runner)
    assert result.exit_code == 0, result.output
    wait.assert_called_once()
    args = wait.call_args.args
    # (ctx, client, config, buyer_agent, to_agent, task_id, escrow_id,
    #  max_price_ait, signing, signing_key, wait_seconds, provider_wallet,
    #  buyer_address, private_key)
    assert args[4] == "aitbc-miner-1"  # provider discovered from quote sender
    assert args[5] == "t-1"
    assert args[6] == "esc-9"
    assert args[7] == Decimal("0.03")
    assert args[11] == "0xProvider"


def test_resume_to_agent_skips_inbox_discovery(runner, mock_client):
    _wire(mock_client, inbox_messages=[])
    wait = MagicMock()
    p1, p2, p3 = _patch_wallet_and_wait(wait)
    with p1, p2, p3:
        result = _invoke_resume(runner, extra_args=["--to-agent", "aitbc-miner-1"], wait_seconds="5")
    assert result.exit_code == 0, result.output
    wait.assert_called_once()
    assert wait.call_args.args[4] == "aitbc-miner-1"


def test_resume_no_counterparty_aborts(runner, mock_client):
    _wire(mock_client, inbox_messages=[])
    wait = MagicMock()
    p1, p2, p3 = _patch_wallet_and_wait(wait)
    with p1, p2, p3, patch("time.sleep", lambda *_: None):
        result = _invoke_resume(runner, wait_seconds="0.2")
    assert result.exit_code != 0
    assert "No task_quote/task_result" in result.output
    wait.assert_not_called()


def test_resume_result_sender_used_when_no_quote(runner, mock_client):
    """A task_result without a quote still names the provider."""
    result_msg = {
        "message_id": "m-r",
        "message_type": "task_result",
        "sender": "aitbc-miner-1",
        "content": '{"task_id": "t-1", "status": "success", "result_ref": "QmX", "result_hash": "ab"}',
    }
    _wire(mock_client, inbox_messages=[result_msg])
    wait = MagicMock()
    p1, p2, p3 = _patch_wallet_and_wait(wait)
    with p1, p2, p3:
        result = _invoke_resume(runner)
    assert result.exit_code == 0, result.output
    assert wait.call_args.args[4] == "aitbc-miner-1"
