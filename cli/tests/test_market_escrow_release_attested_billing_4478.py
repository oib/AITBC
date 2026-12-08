"""#4478: manual market escrow release must use the market service for market jobs.

The chain/coordinator release path treats an omitted amount as "release the
whole lock". Metered market jobs instead settle through the market service,
which resolves provider-attested billing before release. These tests pin the
manual CLI path so a recognized market job can never fall through to the
full-lock release path after the market service has answered.
"""

from types import SimpleNamespace
from typing import Any

from click.testing import CliRunner

import aitbc_cli.commands.market.escrow as esc_mod


class _Resp:
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self._detail = detail
        self.headers: dict[str, str] = {}

    def json(self):
        return {"detail": self._detail}


class _StatusError(RuntimeError):
    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.response = _Resp(status_code, detail)


class _MarketClient:
    def __init__(self, job: dict[str, Any] | None = None):
        self.job = job if job is not None else {"job_id": "sw_job_1", "state": "COMPLETED"}
        self.lookup_exc: Exception | None = None
        self.post_exc: Exception | None = None
        self.post_result: dict[str, Any] = {
            "job_id": "sw_job_1",
            "state": "RELEASED",
            "payment_status": "released",
            "tx_hash": "0xattested",
        }
        self.gets: list[str] = []
        self.posts: list[dict[str, Any]] = []

    def get(self, endpoint: str):
        self.gets.append(endpoint)
        if self.lookup_exc is not None:
            raise self.lookup_exc
        return self.job

    def post(self, endpoint: str, json=None):
        self.posts.append({"endpoint": endpoint, "json": dict(json or {})})
        if self.post_exc is not None:
            raise self.post_exc
        return self.post_result


def _config():
    return SimpleNamespace(
        market_service_url="http://market.example",
        hub_discovery_url="https://hub.example.net",
        api_key=None,
    )


def _wire(monkeypatch, client: _MarketClient):
    monkeypatch.setattr(esc_mod, "get_config", _config)
    monkeypatch.setattr(esc_mod, "_market_job_client", lambda ctx, config, timeout=10: client)
    import aitbc_cli.commands.market._signing as signing_mod

    monkeypatch.setattr(
        signing_mod,
        "signed_job_request_fields",
        lambda ctx, route: {
            "signer_address": "0xBUYER",
            "chain_id": "ait-test",
            "issued_at": 1,
            "signature": "sig",
        },
    )


def _legacy_spy(monkeypatch, result=None):
    calls: list[str] = []

    def _post(ctx, config, job_id):
        calls.append(job_id)
        return result, []

    monkeypatch.setattr(esc_mod, "_post_escrow_release", _post)
    return calls


def test_market_job_release_uses_market_service_and_never_legacy_release(monkeypatch):
    """A recognized market job goes only to the party-gated market release
    route; the coordinator/chain full-lock release helpers are not called."""
    client = _MarketClient()
    _wire(monkeypatch, client)
    legacy_calls = _legacy_spy(monkeypatch, result={"tx_hash": "0xlegacy"})

    result = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "sw_job_1"], obj={"output_format": "json"})

    assert result.exit_code == 0, result.output
    assert client.gets == ["/v1/market/jobs/sw_job_1"]
    assert client.posts == [
        {
            "endpoint": "/v1/market/jobs/sw_job_1/release",
            "json": {
                "signer_address": "0xBUYER",
                "chain_id": "ait-test",
                "issued_at": 1,
                "signature": "sig",
            },
        }
    ]
    assert legacy_calls == []
    assert "market-service" in result.output
    assert "0xattested" in result.output


def test_market_job_release_refusal_is_terminal_no_full_lock_fallback(monkeypatch):
    """Once the market service owns the job, its refusal is authoritative.

    Falling back after a 4xx/5xx answer would be precisely the manual bypass:
    the chain path cannot see attested metered billing and releases the full
    lock when no amount is supplied.
    """
    client = _MarketClient()
    client.post_exc = _StatusError(400, "job must be COMPLETED before release")
    _wire(monkeypatch, client)
    legacy_calls = _legacy_spy(monkeypatch, result={"tx_hash": "0xlegacy"})

    result = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "sw_job_1"], obj={"output_format": "json"})

    assert result.exit_code != 0
    assert client.posts
    assert legacy_calls == []
    assert "not falling back to the full-lock chain release path" in result.output


def test_nonmarket_job_404_still_uses_legacy_release(monkeypatch):
    """The legacy coordinator/chain path remains for raw coordinator escrows:
    a market-service 404 is proof this id is not a market job."""
    client = _MarketClient()
    client.lookup_exc = _StatusError(404, "not found")
    _wire(monkeypatch, client)
    legacy_calls = _legacy_spy(monkeypatch, result={"tx_hash": "0xlegacy"})

    result = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "raw-job"], obj={"output_format": "json"})

    assert result.exit_code == 0, result.output
    assert client.posts == []
    assert legacy_calls == ["raw-job"]


def test_malformed_market_lookup_refuses_full_lock_fallback(monkeypatch):
    """Only a clean 404 is proof of non-market ownership; a malformed 200 is
    inconclusive and must fail closed as strictly as a transport outage."""
    client = _MarketClient(job={"unexpected": "shape"})
    _wire(monkeypatch, client)
    legacy_calls = _legacy_spy(monkeypatch, result={"tx_hash": "0xlegacy"})

    result = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "sw_job_1"], obj={"output_format": "json"})

    assert result.exit_code != 0
    assert client.posts == []
    assert legacy_calls == []
    assert "malformed successful response" in result.output


def test_market_lookup_outage_refuses_full_lock_fallback(monkeypatch):
    """An inconclusive market lookup cannot prove the id is outside the
    market, so the command fails closed instead of silently using the chain
    path that cannot price provider-attested metered billing."""
    client = _MarketClient()
    client.lookup_exc = ConnectionError("market service unreachable")
    _wire(monkeypatch, client)
    legacy_calls = _legacy_spy(monkeypatch, result={"tx_hash": "0xlegacy"})

    result = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "raw-job"], obj={"output_format": "json"})

    assert result.exit_code != 0
    assert client.posts == []
    assert legacy_calls == []
    assert "refusing the full-lock chain release fallback" in result.output
    assert "market ownership" in result.output
