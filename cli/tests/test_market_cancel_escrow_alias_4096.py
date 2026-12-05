"""#4096 SANDBOX-IPFS-EXECUTOR-1: ``market cancel`` must key the direct
chain refund on the escrow alias, not the market job id.

Coordinator-rail host payments (``sw_job_ipfs_*``) lock the escrow under
the coordinator job id and declare the alias in ``payload.escrow_job_id``.
The market's own refund paths resolve that alias (``resolve_escrow_key``,
#2851), but ``market cancel`` fired ``POST /rpc/escrow/{job_id}/refund``
with the raw market job id — every alias escrow 404'd "No escrow contract
found" and the immediate refund never ran (the sweeper still retries).
These pins drive ``cancel`` through CliRunner and assert the escrow RPC
key.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.host as host_mod
from aitbc_cli.commands.market import market

_ESCROW_JOB_ID = "880f1f87-coord-escrow-id"

_JOB: dict[str, Any] = {
    "job_id": "sw_job_ipfs_20261205093640_62ba31da",
    "state": "RUNNING",
    "service_type": "ipfs",
    "payload": {"escrow_job_id": _ESCROW_JOB_ID, "cid": "bafyExample"},
    "payment_status": "escrowed",
}


class _CancelClient:
    """Answers the cancel POST with the job record carrying the alias."""

    def __init__(self, job):
        self._job = job
        self.posts: list[tuple[str, Any]] = []

    def post(self, path, json=None):
        self.posts.append((path, json))
        if path.endswith("/cancel"):
            return dict(self._job)
        return {"success": True}

    def get(self, path, params=None):
        return dict(self._job)

    def get_json(self, path, params=None):
        return [dict(self._job)]

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


def _invoke_cancel(runner, monkeypatch, job):
    client = _CancelClient(job)
    escrow_calls: list[str] = []

    def fake_post_escrow(config, path, payload, **kwargs):
        escrow_calls.append(path)
        return {"success": True, "refund_tx_hash": "0x" + "ab" * 32}, []

    monkeypatch.setattr(host_mod, "_hub_market_client", lambda *a, **kw: client)
    monkeypatch.setattr(host_mod, "get_market_wallet", lambda *a, **kw: ("0xabc", None, None))
    monkeypatch.setattr(host_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(host_mod, "get_config", lambda: MagicMock())
    monkeypatch.setattr(host_mod, "_post_escrow_rpc", fake_post_escrow)

    result = runner.invoke(
        market,
        ["cancel", "--job-id", job["job_id"], "--output", "json"],
        obj={"output_format": "json"},
    )
    return result, escrow_calls, client


class TestCancelEscrowAlias:
    def test_alias_escrow_refund_uses_escrow_job_id(self, runner, monkeypatch):
        """HEADLINE PIN: payload.escrow_job_id must key the chain refund."""
        result, escrow_calls, _ = _invoke_cancel(runner, monkeypatch, _JOB)
        assert result.exit_code == 0, result.output
        assert escrow_calls == [f"/rpc/escrow/{_ESCROW_JOB_ID}/refund"]

    def test_plain_job_still_uses_job_id(self, runner, monkeypatch):
        """No alias → the market job id IS the escrow key (unchanged)."""
        job = dict(_JOB)
        job["payload"] = {"cid": "bafyExample"}
        result, escrow_calls, _ = _invoke_cancel(runner, monkeypatch, job)
        assert result.exit_code == 0, result.output
        assert escrow_calls == [f"/rpc/escrow/{job['job_id']}/refund"]

    def test_missing_payload_falls_back_to_job_id(self, runner, monkeypatch):
        job = dict(_JOB)
        job["payload"] = None
        result, escrow_calls, _ = _invoke_cancel(runner, monkeypatch, job)
        assert result.exit_code == 0, result.output
        assert escrow_calls == [f"/rpc/escrow/{job['job_id']}/refund"]

    def test_market_refund_sync_still_uses_job_id(self, runner, monkeypatch):
        """The /v1/market/jobs/{id}/refund call stays job-keyed — the
        market service resolves the alias server-side itself."""
        result, _, client = _invoke_cancel(runner, monkeypatch, _JOB)
        assert result.exit_code == 0, result.output
        refund_posts = [p for p, _ in client.posts if p.endswith("/refund")]
        assert refund_posts == [f"/v1/market/jobs/{_JOB['job_id']}/refund"]
