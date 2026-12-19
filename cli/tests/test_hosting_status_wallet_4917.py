"""#4917 PLAYER-G3-HOSTING-STATUS-NO-WALLET-1: hosting-status must be runnable
with a named wallet, and its failure must say which id and which credential
to use.

Game 3 S11: ``market host`` output showed ``escrow_job_id`` prominently, the
player fed it to ``hosting-status --rental-id`` and got a bare "use the job
access credential or a buyer/provider wallet" — no mention that
``--rental-id`` wants the *market* job id, and no hint that the wallet is a
*group-level* option (``aitbc market --wallet <name> hosting-status``).
"""

from __future__ import annotations


import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.host as host_mod
from aitbc_cli.commands.market import market


class _JobClient:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def get(self, url, params=None, headers=None):
        self.calls.append({"url": url, "params": params, "headers": headers})
        if self.fail:
            from aitbc_cli.utils.http_client import NetworkError

            raise NetworkError("GET request failed: 404 Client Error: Not Found")
        return {
            "job_id": "job-1",
            "state": "RUNNING",
            "payload": {"cid": "QmX", "provider_confirmed": True},
        }


@pytest.fixture
def runner():
    return CliRunner()


def _patch(monkeypatch, client):
    monkeypatch.setattr(host_mod, "_market_client", lambda: client)
    monkeypatch.setattr(host_mod, "signed_job_request_fields", lambda *a, **k: {"signed": "yes"})
    monkeypatch.setattr(
        host_mod,
        "get_market_wallet",
        lambda ctx, require_private_key=False: ("0xbuyer", "0xkey", (ctx.obj or {}).get("market_wallet")),
    )


def test_named_wallet_via_group_option_signs_the_request(runner, monkeypatch):
    """`aitbc market --wallet <name> hosting-status` resolves the named wallet
    and signs the job read — the done_when of #4917."""
    client = _JobClient()
    _patch(monkeypatch, client)
    result = runner.invoke(
        market,
        ["--wallet", "user2", "hosting-status", "--rental-id", "job-1"],
        obj={"output_format": "json"},
    )
    assert result.exit_code == 0, result.output
    read = [c for c in client.calls if c["url"] == "/v1/market/jobs/job-1"][0]
    assert read["params"] == {"signed": "yes"}


def test_failure_names_market_job_id_and_wallet_path(runner, monkeypatch):
    client = _JobClient(fail=True)
    _patch(monkeypatch, client)
    result = runner.invoke(
        market,
        ["hosting-status", "--rental-id", "64ef900d-not-the-market-id"],
        obj={"output_format": "json"},
    )
    assert result.exit_code != 0
    assert "market job id" in result.output
    assert "escrow job id" in result.output
    assert "--wallet" in result.output


def test_market_host_output_names_market_job_id():
    """Pin: the host record carries an explicit market_job_id field so JSON
    consumers cannot confuse it with escrow_job_id (#4917)."""
    src = open(host_mod.__file__).read()
    assert 'output_record["market_job_id"] = job_id' in src
