"""#4771 CLI-MARKET-CANCEL-EMPTY-ESCROW-MSG-1: ``market cancel`` must not
emit failure-looking warnings when there is simply nothing to refund.

Two empty states used to read like failures:

* no escrow was ever bound on-chain — both ``/rpc/escrow/{key}/refund``
  probes 404 'No escrow contract found', and the CLI warned 'Escrow refund
  failed locally and on the hub (sweeper will retry)' plus a second
  'did not return a tx_hash' warning for a nothing-to-do case;
* the chain refund sealed but the market payment was still ``pending``
  (lock proven on-chain, adoption sweep not yet run) — the doomed
  ``POST /v1/market/jobs/{id}/refund`` 400'd 'has no refundable escrowed
  payment' and surfaced as 'Could not sync market refund'.

Both are now informational: the first names the absent escrow, the second
skips the sync the route would refuse and says the sweeper reconciles the
mirror. Real failures (unreachable endpoints, mixed absent/unreachable
answers, results without a tx_hash) keep their warnings.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.ipfs as ipfs_mod
import aitbc_cli.commands.market._signing as signing_mod
import aitbc_cli.commands.market.host as host_mod
import aitbc_cli.commands.market.jobs as jobs_mod
from aitbc_cli.commands.market import market

_JOB_ID = "job-empty-escrow-1"
_TX = "0x" + "cd" * 32

_BASE_JOB: dict[str, Any] = {
    "job_id": _JOB_ID,
    "state": "RUNNING",
    "service_type": "ipfs",
    "payload": {"cid": "bafyExample"},
    "payment_status": "pending",
}

_NO_ESCROW_FAILURES = [
    f"http://127.0.0.1:8545: HTTP 404 No escrow contract found for job_id={_JOB_ID}",
    f"http://hub:8545: HTTP 404 No escrow contract found for job_id={_JOB_ID}",
]


class _CancelClient:
    """Answers the cancel POST with the job record; records every POST."""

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


def _invoke_cancel(runner, monkeypatch, job, refund_result, refund_failures):
    client = _CancelClient(job)
    escrow_calls: list[str] = []

    def fake_post_escrow(config, path, payload, **kwargs):
        escrow_calls.append(path)
        return refund_result, refund_failures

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


def _refund_sync_posts(client):
    return [p for p, _ in client.posts if p.endswith("/refund")]


class TestCancelEmptyEscrow:
    def test_no_escrow_on_chain_is_informational(self, runner, monkeypatch):
        """HEADLINE PIN: unanimous 'no escrow' 404s -> info, no warnings,
        and no doomed market refund sync."""
        result, _, client = _invoke_cancel(runner, monkeypatch, _BASE_JOB, None, _NO_ESCROW_FAILURES)
        assert result.exit_code == 0, result.output
        assert "No escrow found on-chain" in result.output
        assert "sweeper will retry" not in result.output
        assert "did not return a tx_hash" not in result.output
        assert _refund_sync_posts(client) == []

    def test_mixed_absent_and_unreachable_still_warns(self, runner, monkeypatch):
        """One endpoint unreachable means absence is unproven — warn."""
        failures = [*_NO_ESCROW_FAILURES[:1], "http://hub:8545: timeout"]
        result, _, _ = _invoke_cancel(runner, monkeypatch, _BASE_JOB, None, failures)
        assert result.exit_code == 0, result.output
        assert "sweeper will retry" in result.output
        assert "No escrow found on-chain" not in result.output

    def test_real_rpc_failure_still_warns(self, runner, monkeypatch):
        result, _, _ = _invoke_cancel(runner, monkeypatch, _BASE_JOB, None, ["http://node: connection refused"])
        assert result.exit_code == 0, result.output
        assert "sweeper will retry" in result.output

    def test_pending_payment_skips_doomed_sync(self, runner, monkeypatch):
        """HEADLINE PIN: chain refund sealed but payment still pending —
        the /refund route would 400 'no refundable escrowed payment', so
        the CLI skips it and says so instead of warning."""
        job = dict(_BASE_JOB, payment_status="pending")
        refund_result = {"success": True, "refund_tx_hash": _TX, "refunded_amount": "0.02"}
        result, _, client = _invoke_cancel(runner, monkeypatch, job, refund_result, [])
        assert result.exit_code == 0, result.output
        assert _refund_sync_posts(client) == []
        assert "Could not sync market refund" not in result.output
        assert "no escrowed market payment to sync" in result.output
        assert "payment_status=pending" in result.output

    def test_paymentless_job_skips_doomed_sync(self, runner, monkeypatch):
        job = dict(_BASE_JOB, payment_status=None, payment_id=None)
        refund_result = {"success": True, "tx_hash": _TX}
        result, _, client = _invoke_cancel(runner, monkeypatch, job, refund_result, [])
        assert result.exit_code == 0, result.output
        assert _refund_sync_posts(client) == []
        assert "payment_status=none" in result.output

    def test_refund_pending_payment_still_syncs(self, runner, monkeypatch):
        """The gate must not over-skip: refund_pending is exactly the state
        the cancel CAS produces for a real escrowed payment."""
        job = dict(_BASE_JOB, payment_status="refund_pending")
        refund_result = {"success": True, "refund_tx_hash": _TX}
        result, _, client = _invoke_cancel(runner, monkeypatch, job, refund_result, [])
        assert result.exit_code == 0, result.output
        assert _refund_sync_posts(client) == [f"/v1/market/jobs/{_JOB_ID}/refund"]
        assert "no escrowed market payment" not in result.output

    def test_result_without_payment_status_keeps_legacy_attempt(self, runner, monkeypatch):
        """A non-standard cancel response without the field must not lose
        the sync — the gate only skips on a known non-refundable state."""
        job = {k: v for k, v in _BASE_JOB.items() if k != "payment_status"}
        refund_result = {"success": True, "refund_tx_hash": _TX}
        result, _, client = _invoke_cancel(runner, monkeypatch, job, refund_result, [])
        assert result.exit_code == 0, result.output
        assert _refund_sync_posts(client) == [f"/v1/market/jobs/{_JOB_ID}/refund"]

    def test_result_without_tx_hash_warns_once(self, runner, monkeypatch):
        """A refund RPC answer lacking a tx_hash still warns — but the
        'failed locally and on the hub' warning no longer doubles it."""
        refund_result = {"success": True, "state": "pending_seal"}
        result, _, _ = _invoke_cancel(runner, monkeypatch, _BASE_JOB, refund_result, [])
        assert result.exit_code == 0, result.output
        assert "did not return a tx_hash" in result.output
        assert "failed locally and on the hub" not in result.output


class _OrphanClient:
    """Cancel-POST answer + recorded market posts for the orphan path."""

    def __init__(self, job):
        self._job = job
        self.posts: list[tuple[str, Any]] = []

    def post(self, path, json=None):
        self.posts.append((path, json))
        if path.endswith("/cancel"):
            return dict(self._job)
        return {"success": True}

    def close(self):
        pass


def _invoke_orphan_refund(monkeypatch, job, refund_result, refund_failures, capsys):
    client = _OrphanClient(job)

    monkeypatch.setattr(jobs_mod, "get_market_wallet", lambda *a, **kw: ("0xabc", None, None))
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(jobs_mod, "get_config", lambda: MagicMock())
    monkeypatch.setattr(jobs_mod, "_market_api_key", lambda ctx: "k")
    monkeypatch.setattr(jobs_mod, "_post_escrow_rpc", lambda *a, **kw: (refund_result, refund_failures))
    monkeypatch.setattr(ipfs_mod, "_hub_market_client", lambda *a, **kw: client)
    monkeypatch.setattr(signing_mod, "signed_job_request_fields", lambda ctx, route: {})

    ok = jobs_mod._refund_registered_market_job(MagicMock(), _JOB_ID, "job_failed")
    return ok, client, capsys.readouterr()


class TestOrphanRefundEmptyPayment:
    def test_pending_payment_skips_doomed_sync(self, monkeypatch, capsys):
        """Sibling path: the orphan refund hits the identical pending-payment
        race (escrow locked seconds ago, adoption sweep not yet run) — same
        doomed /refund POST, same confusing warning. Now informational."""
        job = dict(_BASE_JOB, payment_status="pending")
        refund_result = {"success": True, "refund_tx_hash": _TX}
        ok, client, captured = _invoke_orphan_refund(monkeypatch, job, refund_result, [], capsys)
        assert ok is True
        assert [p for p, _ in client.posts if p.endswith("/refund")] == []
        assert "no escrowed market payment to sync" in captured.out
        assert "Could not sync market refund state" not in captured.out

    def test_escrowed_payment_still_syncs(self, monkeypatch, capsys):
        job = dict(_BASE_JOB, payment_status="escrowed")
        refund_result = {"success": True, "refund_tx_hash": _TX}
        ok, client, _ = _invoke_orphan_refund(monkeypatch, job, refund_result, [], capsys)
        assert ok is True
        assert [p for p, _ in client.posts if p.endswith("/refund")] == [f"/v1/market/jobs/{_JOB_ID}/refund"]
