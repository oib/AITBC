"""#3974: ``aitbc market payment --job-id sw_job_*`` falls back to the chain escrow.

Market-native jobs never exist on the coordinator, so the payment read 403s
(the ownership probe refuses nonexistent jobs with 403, not 404). The money
for those jobs is the on-chain escrow; the command must serve that instead
of a misleading "not authorized" error.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.market import payments as payments_module
from aitbc_cli.commands.market.payments import payment


@pytest.fixture
def runner():
    return CliRunner()


def _stub_auth(monkeypatch):
    monkeypatch.setattr(payments_module, "_client_auth_kwargs", lambda ctx: {"api_key": "k"})
    monkeypatch.setattr(payments_module, "_coordinator_base_url", lambda ctx: "http://coord.test")


class _FakeCoordinatorClient:
    """Stands in for the coordinator client; serves a canned status."""

    def __init__(self, status_code: int, detail: str = "not authorized"):
        self.status_code = status_code
        self.detail = detail

    def get(self, path):
        if self.status_code == 200:
            return {"id": "pay-1", "status": "released", "amount": "1.0"}
        exc = RuntimeError(f"HTTP {self.status_code}")
        raise exc

    def close(self):
        pass


def _patch_coordinator(monkeypatch, client):
    monkeypatch.setattr(payments_module, "AITBCHTTPClient", lambda **kwargs: client)
    # http_response_status / http_error_detail read attributes off the
    # exception chain; patch them to read our canned status instead.
    monkeypatch.setattr(payments_module, "http_response_status", lambda exc: client.status_code)
    monkeypatch.setattr(payments_module, "http_error_detail", lambda exc: client.detail)


_ESCROW_ROW = {
    "job_id": "sw_job_x",
    "state": "released",
    "amount": "0.02",
    "released_amount": "0.0195",
    "refunded_amount": "0",
    "release_tx_hash": "0xabc",
    "lock_tx_hash": "0xdef",
}


def test_sw_job_403_falls_back_to_chain_escrow(runner, monkeypatch):
    _stub_auth(monkeypatch)
    _patch_coordinator(monkeypatch, _FakeCoordinatorClient(403))
    monkeypatch.setattr(payments_module, "_chain_escrow_row", lambda job_id: dict(_ESCROW_ROW))
    result = runner.invoke(payment, ["--job-id", "sw_job_x"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["source"] == "chain_escrow"
    assert payload["state"] == "released"
    assert payload["release_tx_hash"] == "0xabc"
    assert "market-native" in payload["note"]


def test_sw_job_404_also_falls_back(runner, monkeypatch):
    _stub_auth(monkeypatch)
    _patch_coordinator(monkeypatch, _FakeCoordinatorClient(404, "not found"))
    monkeypatch.setattr(payments_module, "_chain_escrow_row", lambda job_id: dict(_ESCROW_ROW))
    result = runner.invoke(payment, ["--job-id", "sw_job_x"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["source"] == "chain_escrow"


def test_403_without_escrow_still_errors(runner, monkeypatch):
    _stub_auth(monkeypatch)
    _patch_coordinator(monkeypatch, _FakeCoordinatorClient(403))
    monkeypatch.setattr(payments_module, "_chain_escrow_row", lambda job_id: None)
    result = runner.invoke(payment, ["--job-id", "sw_job_x"], obj={"output_format": "json"})
    assert result.exit_code != 0
    assert "no on-chain escrow" in result.output


def test_payment_id_403_does_not_fall_back(runner, monkeypatch):
    """The fallback is job-scoped: --payment-id reads keep the plain 403."""
    _stub_auth(monkeypatch)
    _patch_coordinator(monkeypatch, _FakeCoordinatorClient(403))
    called = []

    def _spy(job_id: str):
        called.append(job_id)
        return dict(_ESCROW_ROW)

    monkeypatch.setattr(payments_module, "_chain_escrow_row", _spy)
    result = runner.invoke(payment, ["--payment-id", "pay-1"], obj={"output_format": "json"})
    assert result.exit_code != 0
    assert not called


def test_successful_coordinator_read_untouched(runner, monkeypatch):
    _stub_auth(monkeypatch)
    _patch_coordinator(monkeypatch, _FakeCoordinatorClient(200))
    called = []
    monkeypatch.setattr(payments_module, "_chain_escrow_row", lambda job_id: called.append(job_id))
    result = runner.invoke(payment, ["--job-id", "job-1"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "released"
    assert "source" not in payload
    assert not called


class _RpcProbeClient:
    def __init__(self, behavior):
        self.behavior = behavior

    def get(self, path):
        if self.behavior == "raise":
            raise RuntimeError("connection refused")
        if self.behavior == "empty":
            return None
        return dict(_ESCROW_ROW)

    def close(self):
        pass


def test_chain_escrow_row_falls_back_to_hub(monkeypatch):
    """Local RPC failure must not hide a row the hub knows."""
    calls: list[str] = []

    def _client(config, base, timeout=10):
        calls.append(base)
        return _RpcProbeClient("raise" if "8202" in base else "row")

    monkeypatch.setattr(payments_module, "_get_rpc_client", _client)
    monkeypatch.setattr(payments_module, "_get_blockchain_rpc_url", lambda config: "http://127.0.0.1:8202")
    monkeypatch.setattr(payments_module, "_hub_base_url", lambda config: "https://hub.test")
    monkeypatch.setattr(payments_module, "get_config", lambda: object())
    row = payments_module._chain_escrow_row("sw_job_x")
    assert row is not None and row["state"] == "released"
    assert calls == ["http://127.0.0.1:8202", "https://hub.test"]


def test_chain_escrow_row_none_when_unknown(monkeypatch):
    monkeypatch.setattr(payments_module, "_get_rpc_client", lambda config, base, timeout=10: _RpcProbeClient("empty"))
    monkeypatch.setattr(payments_module, "_get_blockchain_rpc_url", lambda config: "http://127.0.0.1:8202")
    monkeypatch.setattr(payments_module, "_hub_base_url", lambda config: "https://hub.test")
    monkeypatch.setattr(payments_module, "get_config", lambda: object())
    assert payments_module._chain_escrow_row("sw_job_x") is None
