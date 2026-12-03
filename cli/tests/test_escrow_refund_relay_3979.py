"""#3979: market escrow refund prefers the coordinator /v1/escrow/refund relay.

The relay is the only path a customer node can settle — direct chain RPC
dies 503 (no settlement signing key locally) then 403 (no fleet settlement
key on the hub). The CLI must try the relay before the direct-RPC fallback.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from aitbc_cli.commands.market import escrow as escrow_module


def _ctx():
    ctx = MagicMock()
    ctx.obj = {"output_format": "table"}
    return ctx


def test_relay_result_short_circuits_direct_rpc(monkeypatch):
    monkeypatch.setattr(escrow_module, "_coordinator_refund", lambda ctx, j, r: None)
    monkeypatch.setattr(
        escrow_module, "_coordinator_escrow_refund_relay", lambda ctx, j, r: {"success": True, "refund_tx_hash": "0xrelay"}
    )

    def _direct(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("direct RPC fallback must not run when the relay answered")

    monkeypatch.setattr(escrow_module, "_post_escrow_rpc", _direct)
    monkeypatch.setattr(escrow_module, "get_config", lambda: MagicMock())
    result = escrow_module.refund_escrow(_ctx(), "sw_job_x", "buyer_requested")
    assert result == {"success": True, "refund_tx_hash": "0xrelay"}


def test_relay_unavailable_falls_through_to_direct_rpc(monkeypatch):
    monkeypatch.setattr(escrow_module, "_coordinator_refund", lambda ctx, j, r: None)
    monkeypatch.setattr(escrow_module, "_coordinator_escrow_refund_relay", lambda ctx, j, r: None)
    monkeypatch.setattr(escrow_module, "_post_escrow_rpc", lambda *a, **k: ({"success": True}, []))
    monkeypatch.setattr(escrow_module, "get_config", lambda: MagicMock())
    result = escrow_module.refund_escrow(_ctx(), "sw_job_x", "buyer_requested")
    assert result == {"success": True}


def test_relay_domain_refusal_propagates(monkeypatch):
    """A 409 (live hire, not expired) is the relay's authoritative answer —
    it must surface, not fall through to a confusing direct-RPC retry."""

    class _HttpError(Exception):
        pass

    def _refusing_relay(ctx, j, r):
        raise _HttpError("409 escrow is still within its hire window")

    monkeypatch.setattr(escrow_module, "_coordinator_refund", lambda ctx, j, r: None)
    monkeypatch.setattr(escrow_module, "_coordinator_escrow_refund_relay", _refusing_relay)
    monkeypatch.setattr(escrow_module, "_ESCROW_CLI_ERRORS", (_HttpError,))
    monkeypatch.setattr(escrow_module, "get_config", lambda: MagicMock())

    def _direct(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("direct RPC fallback must not run after a domain refusal")

    monkeypatch.setattr(escrow_module, "_post_escrow_rpc", _direct)
    import click

    with pytest.raises(click.Abort):
        escrow_module.refund_escrow(_ctx(), "sw_job_x", "buyer_requested")


def test_relay_404_returns_none_for_fallback(monkeypatch):
    """Endpoint missing on an old coordinator (404) → None so the caller
    falls back; transport failure (no status) → None likewise."""
    import httpx

    from aitbc.exceptions import NetworkError

    monkeypatch.setattr(escrow_module, "_client_auth_kwargs", lambda ctx: {"api_key": "k"})
    monkeypatch.setattr(escrow_module, "_coordinator_base_url", lambda ctx: "http://coord.invalid")

    request = httpx.Request("POST", "http://coord.invalid/v1/escrow/refund")
    response = httpx.Response(404, json={"detail": "not found"}, request=request)
    http_error = httpx.HTTPStatusError("404", request=request, response=response)
    wrapped = NetworkError("POST request failed")
    wrapped.__cause__ = http_error

    class _Client:
        def __init__(self, **kwargs):
            pass

        def post(self, path, json=None):
            raise wrapped

    monkeypatch.setattr(escrow_module, "AITBCHTTPClient", _Client)
    assert escrow_module._coordinator_escrow_refund_relay(_ctx(), "sw_job_x", "buyer_requested") is None
