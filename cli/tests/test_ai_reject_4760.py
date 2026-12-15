"""CLI-AI-REJECT-MISSING-1 (#4760): ``aitbc ai reject`` must POST the
customer's refusal to ``/v1/jobs/{job_id}/reject`` so a delivered result can
reach ``payment_status=disputed`` — the only CLI path that makes
``aitbc dispute resolve`` reachable.
"""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


_JOB_VIEW: dict[str, Any] = {
    "job_id": "job-123",
    "state": "COMPLETED",
    "payment_status": "disputed",
    "payment_amount": "0.5",
    "payment_token": "AITBC",
}


def _mock_client(post_result=None, post_exc=None):
    client = MagicMock()
    if post_exc is not None:
        client.post.side_effect = post_exc
    else:
        client.post.return_value = post_result if post_result is not None else _JOB_VIEW
    config = MagicMock()
    config.coordinator_api_url = "http://localhost:8203"
    config.api_key = "test-key"
    return client, config


def _invoke(runner, args, client, config, output_format="json"):
    from aitbc_cli.commands.ai import ai

    with (
        patch("aitbc_cli.commands.ai.AITBCHTTPClient", return_value=client),
        patch("aitbc_cli.commands.ai.get_config", return_value=config),
    ):
        return runner.invoke(ai, args, obj={"output_format": output_format, "api_key": "test-key"})


def _text(result) -> str:
    return str(result.stdout) + str(result.stderr)


def test_ai_reject_posts_reason_to_reject_endpoint(runner):
    client, config = _mock_client()
    result = _invoke(
        runner,
        ["reject", "--job-id", "job-123", "--reason", "result does not match the prompt"],
        client,
        config,
    )
    assert result.exit_code == 0, _text(result)
    client.post.assert_called_once_with(
        "/v1/jobs/job-123/reject",
        json={"reason": "result does not match the prompt"},
    )
    assert "dispute" in result.stderr.lower()


def test_ai_reject_json_output_returns_job_view(runner):
    client, config = _mock_client()
    result = _invoke(
        runner,
        ["reject", "--job-id", "job-123", "--reason", "bad output", "--format", "json"],
        client,
        config,
    )
    assert result.exit_code == 0, _text(result)
    data = cast(Any, json.loads(result.stdout))
    assert data["payment_status"] == "disputed"


def test_ai_reject_requires_job_id(runner):
    client, config = _mock_client()
    result = _invoke(runner, ["reject", "--reason", "x"], client, config)
    assert result.exit_code != 0
    client.post.assert_not_called()


def test_ai_reject_requires_reason(runner):
    client, config = _mock_client()
    result = _invoke(runner, ["reject", "--job-id", "job-123"], client, config)
    assert result.exit_code != 0
    client.post.assert_not_called()


def test_ai_reject_server_conflict_aborts_with_detail(runner):
    """A payment not awaiting acceptance (already settled/disputed) must
    surface the server's 409 detail, not a traceback."""
    from aitbc_cli.utils.error_handling import NetworkError

    client, config = _mock_client(
        post_exc=NetworkError("POST request failed: 409 Client Error: job has no payment awaiting acceptance")
    )
    result = _invoke(runner, ["reject", "--job-id", "job-123", "--reason", "x"], client, config)
    assert result.exit_code != 0
    assert "no payment awaiting acceptance" in _text(result)
