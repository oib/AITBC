"""#4634: ``aitbc ai refund --payment-id`` is the operator path — it skips the
client-owned ``GET /v1/jobs/{id}`` lookup that 404s for an admin refunding
another client's payment, and posts ``/v1/payments/{id}/refund`` directly.
The service still validates ``payment.job_id == job_id`` and enforces
ownership for non-admin callers, so the bypass is auth-safe."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


def _invoke(runner, args, client):
    from aitbc_cli.commands.ai import ai

    config = MagicMock()
    config.coordinator_api_url = "http://localhost:8203"
    config.api_key = "k"
    with (
        patch("aitbc_cli.commands.ai.get_config", return_value=config),
        patch("aitbc_cli.commands.ai.AITBCHTTPClient", return_value=client),
    ):
        return runner.invoke(ai, args, obj={"output_format": "table", "api_key": "k"})


def test_payment_id_skips_job_lookup(runner):
    """Admin path: --payment-id goes straight to the refund POST; the
    ownership-scoped jobs GET is never called."""
    client = MagicMock()
    client.post.return_value = {"status": "refunded", "payment_id": "pay-1"}

    result = _invoke(runner, ["refund", "--job-id", "j1", "--payment-id", "pay-1"], client)

    assert result.exit_code == 0, result.output
    client.get.assert_not_called()
    client.post.assert_called_once()
    args, kwargs = client.post.call_args
    assert args[0] == "/v1/payments/pay-1/refund"
    assert kwargs["json"] == {"job_id": "j1", "payment_id": "pay-1", "reason": "buyer_requested"}
    assert kwargs["idempotency_key"].startswith("ai-refund-pay-1")


def test_payment_id_respects_reason(runner):
    client = MagicMock()
    client.post.return_value = {"status": "refunded", "payment_id": "pay-1"}

    result = _invoke(
        runner,
        ["refund", "--job-id", "j1", "--payment-id", "pay-1", "--reason", "job_failed"],
        client,
    )

    assert result.exit_code == 0, result.output
    _, kwargs = client.post.call_args
    assert kwargs["json"]["reason"] == "job_failed"


def test_lookup_path_unchanged_without_payment_id(runner):
    """The default flow still resolves payment_id via GET /v1/jobs/{id}."""
    client = MagicMock()
    client.get.return_value = {"job_id": "j1", "payment_id": "pay-9", "payment_status": "escrowed"}
    client.post.return_value = {"status": "refunded", "payment_id": "pay-9"}

    result = _invoke(runner, ["refund", "--job-id", "j1"], client)

    assert result.exit_code == 0, result.output
    client.get.assert_called_once_with("/v1/jobs/j1")
    args, kwargs = client.post.call_args
    assert args[0] == "/v1/payments/pay-9/refund"
    assert kwargs["json"]["payment_id"] == "pay-9"


def test_lookup_path_failed_payment_still_aborts(runner):
    """#2358 guard preserved: a failed payment with no lock aborts before POST."""
    client = MagicMock()
    client.get.return_value = {
        "job_id": "j1",
        "payment_id": "pay-9",
        "payment_status": "failed",
        "payment_error": "lock rejected",
    }

    result = _invoke(runner, ["refund", "--job-id", "j1"], client)

    assert result.exit_code != 0
    client.post.assert_not_called()
    assert "nothing was escrowed" in result.output
