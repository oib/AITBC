"""#4674: `market escrow refund` must send a relay-valid --reason and surface 422s.

The coordinator ``/v1/escrow/refund`` relay declares
``reason: Literal["buyer_requested", "job_failed", "timeout", "expired"]`` —
anything else dies at FastAPI validation (422) before the chain is reached,
and the CLI used to accept free text and then print the wrapped error
without the response body, so the refusal was undiagnosable.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import click
import httpx
import pytest
from click.testing import CliRunner

from aitbc.exceptions import NetworkError
from aitbc_cli.commands.market import escrow as escrow_module
from aitbc_cli.commands.market.escrow import ESCROW_REFUND_REASONS, escrow_refund


def _ctx():
    ctx = MagicMock()
    ctx.obj = {"output_format": "table"}
    return ctx


def test_reason_enum_matches_relay_literal():
    """Pin the CLI contract to the coordinator relay's Literal set."""
    assert ESCROW_REFUND_REASONS == ("buyer_requested", "job_failed", "timeout", "expired")


def test_reason_option_rejects_values_outside_relay_enum():
    """Click refuses a non-enum reason at parse time — no request is burned."""
    result = CliRunner().invoke(escrow_refund, ["--job-id", "j1", "--reason", "customer changed their mind"])
    assert result.exit_code == 2
    assert "Invalid value" in result.output


def test_reason_option_accepts_each_enum_value(monkeypatch):
    seen = []
    monkeypatch.setattr(escrow_module, "refund_escrow", lambda ctx, job_id, reason: seen.append(reason))
    for reason in ESCROW_REFUND_REASONS:
        result = CliRunner().invoke(escrow_refund, ["--job-id", "j1", "--reason", reason])
        assert result.exit_code == 0, reason
    assert seen == list(ESCROW_REFUND_REASONS)


def test_422_validation_detail_is_surfaced(monkeypatch, capsys):
    """A relay 422 must print the FastAPI field error, not bare 'HTTP 422'."""

    class _HttpError(Exception):
        pass

    request = httpx.Request("POST", "http://coord.invalid/v1/escrow/refund")
    response = httpx.Response(
        422,
        json={
            "detail": [
                {
                    "loc": ["body", "reason"],
                    "msg": "Input should be 'buyer_requested', 'job_failed', 'timeout' or 'expired'",
                    "type": "literal_error",
                }
            ]
        },
        request=request,
    )
    http_error = httpx.HTTPStatusError("422", request=request, response=response)
    wrapped = NetworkError("POST request failed")
    wrapped.__cause__ = http_error

    def _refusing_relay(ctx, j, r):
        raise _HttpError("relay refused") from wrapped

    monkeypatch.setattr(escrow_module, "_coordinator_refund", lambda ctx, j, r: None)
    monkeypatch.setattr(escrow_module, "_coordinator_escrow_refund_relay", _refusing_relay)
    monkeypatch.setattr(escrow_module, "_ESCROW_CLI_ERRORS", (_HttpError,))
    monkeypatch.setattr(escrow_module, "get_config", lambda: MagicMock())

    def _direct(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("direct RPC fallback must not run after a domain refusal")

    monkeypatch.setattr(escrow_module, "_post_escrow_rpc", _direct)

    with pytest.raises(click.Abort):
        escrow_module.refund_escrow(_ctx(), "s60-edge-1", "customer changed their mind")

    out = capsys.readouterr().out
    assert "reason" in out
    assert "literal_error" in out or "Input should be" in out
