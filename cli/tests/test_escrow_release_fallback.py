"""ESCROW-RELEASE-1: release/refund reach the settlement node via the hub
fallback and surface real errors; the job-record leg retries an occupied
nonce slot once at nonce+1.
"""

from types import SimpleNamespace
from typing import cast

import click

import aitbc_cli.commands.market.escrow as esc_mod
import aitbc_cli.commands.market.jobs as jobs_mod


class _Resp:
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self._detail = detail

    def json(self):
        return {"detail": self._detail}


class _StatusError(RuntimeError):
    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(f"HTTP {status_code}")
        self.response = _Resp(status_code, detail)


def _config():
    return SimpleNamespace(
        hub_proposer_id="0xPROP",
        blockchain_rpc_api_key=None,
        hub_discovery_url="https://hub.example.net",
        blockchain_rpc_url="http://127.0.0.1:8202",
        coordinator_api_url=None,
    )


# --- _post_escrow_rpc: local → hub fallback, failures named -----------------


def test_post_escrow_rpc_falls_back_to_hub(monkeypatch):
    """A settlement-incapable local node (503) falls back to the hub."""

    class _Rpc:
        def __init__(self, base_url, **kw):
            self.base_url = base_url

        def post(self, endpoint, json=None):
            if "hub.example.net" in self.base_url:
                return {"tx_hash": "0xrel"}
            raise _StatusError(503, "Settlement key/address is not configured correctly")

    monkeypatch.setattr(esc_mod, "_get_rpc_client", lambda config, base_url, timeout=10: _Rpc(base_url))
    result, failures = esc_mod._post_escrow_rpc(_config(), "/rpc/escrow/j1/release", {})
    assert result == {"tx_hash": "0xrel"}
    assert len(failures) == 1
    assert "HTTP 503" in failures[0]


def test_post_escrow_rpc_names_api_key_refusal(monkeypatch):
    """A 403 refusal must name the API-key cause, not look like an outage."""

    class _Rpc:
        def __init__(self, base_url, **kw):
            pass

        def post(self, endpoint, json=None):
            raise _StatusError(403, "Forbidden")

    monkeypatch.setattr(esc_mod, "_get_rpc_client", lambda config, base_url, timeout=10: _Rpc(base_url))
    result, failures = esc_mod._post_escrow_rpc(_config(), "/rpc/escrow/j1/release", {})
    assert result is None
    # Both endpoints refused; each failure carries the status and the hint.
    assert len(failures) == 2
    assert all("HTTP 403" in f for f in failures)
    assert all("API key" in f for f in failures)


def test_escrow_release_surfaces_refusal(monkeypatch, capsys):
    """market escrow release prints the real refusal instead of a bare failure."""
    from click.testing import CliRunner

    monkeypatch.setattr(esc_mod, "get_config", _config)
    monkeypatch.setattr(esc_mod, "_release_via_market_job", lambda ctx, config, job_id: (None, None, None))
    monkeypatch.setattr(
        esc_mod,
        "_post_escrow_rpc",
        lambda config, path, payload, timeout=10: (None, ["http://x: HTTP 403 Forbidden (RPC requires an API key)"]),
    )
    runner = CliRunner()
    result = runner.invoke(esc_mod.escrow_release, ["--job-id", "j1"], obj={"output_format": "json"})
    assert result.exit_code != 0
    assert "HTTP 403" in result.output
    assert "API key" in result.output


def test_refund_escrow_falls_back_with_info_and_error(monkeypatch):
    """Coordinator refund unavailable → info line names the chain fallback;
    a hard RPC refusal → error + nonzero Abort, never a silent exit 0."""
    infos: list[str] = []
    errors: list[str] = []
    monkeypatch.setattr(esc_mod, "get_config", _config)
    monkeypatch.setattr(esc_mod, "_coordinator_refund", lambda ctx, job_id, reason: None)
    monkeypatch.setattr(esc_mod, "info", lambda m: infos.append(m))
    monkeypatch.setattr(esc_mod, "error", lambda m: errors.append(m))
    monkeypatch.setattr(
        esc_mod,
        "_post_escrow_rpc",
        lambda config, path, payload, timeout=10, retry_seal=False: (
            None,
            ["http://x: HTTP 403 Forbidden (RPC requires an API key)"],
        ),
    )
    import click
    import pytest

    with pytest.raises(click.Abort):
        esc_mod.refund_escrow(cast(click.Context, SimpleNamespace(obj={})), "j1", "buyer_requested")
    assert any("falling back to the chain rpc" in m for m in infos)
    assert any("HTTP 403" in m and "API key" in m for m in errors)


# --- _record_job_on_chain: occupied-slot retry ------------------------------


class _MarketTxClient:
    """First post refuses with the occupied-slot 400; second accepts."""

    def __init__(self, base_url, **kw):
        self.posts = []

    def post(self, endpoint, json=None):
        self.posts.append(dict(json))
        if len(self.posts) == 1:
            raise _StatusError(400, "nonce slot (0xB, 4) already occupied by 0x4e68 with fee 360000 >= 360000")
        return {"transaction_hash": "0xrecorded"}


def test_record_job_retries_occupied_nonce(monkeypatch):
    client = _MarketTxClient("http://hub")
    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", lambda **kw: client)
    signed: list[dict] = []

    def _sign(data, pk):
        signed.append(dict(data))
        return "sig"

    monkeypatch.setattr(jobs_mod, "sign_transaction_data", _sign)

    job_data = {"from": "0xB", "nonce": 4, "type": "GPU_MARKET", "payload": {"action": "software_job"}}
    tx_hash = jobs_mod._record_job_on_chain(SimpleNamespace(hub_discovery_url="http://hub"), job_data, "deadbeef")
    assert tx_hash == "0xrecorded"
    # Retried exactly once, at nonce+1, re-signed (the signature covers nonce).
    assert [p["nonce"] for p in client.posts] == [4, 5]
    assert [s["nonce"] for s in signed] == [4, 5]


def test_record_job_other_400_not_retried(monkeypatch):
    """A different 400 detail must NOT bump the nonce — one attempt only."""

    class _BadClient:
        def __init__(self, base_url, **kw):
            self.posts = []

        def post(self, endpoint, json=None):
            self.posts.append(dict(json))
            raise _StatusError(400, "Signature required")

    client = _BadClient("http://hub")
    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", lambda **kw: client)
    monkeypatch.setattr(jobs_mod, "sign_transaction_data", lambda data, pk: "sig")

    job_data = {"from": "0xB", "nonce": 4, "type": "GPU_MARKET", "payload": {}}
    assert jobs_mod._record_job_on_chain(SimpleNamespace(hub_discovery_url="http://hub"), job_data, "dead") is None
    assert len(client.posts) == 1


# --- jobs.py release sites route via the hub fallback ------------------------


def test_run_ollama_never_releases_buyer_side(monkeypatch):
    """#2365: a metered run must not attempt any escrow release RPC — the
    provider's attested billing settles server-side, and the buyer relay
    cannot name a partial amount (#1912). ``market escrow release`` stays
    the manual path, which keeps the hub fallback tested above."""
    calls: list[str] = []

    class _Rpc:
        def __init__(self, base_url, **kw):
            self.base_url = base_url

        def post(self, endpoint, json=None):
            calls.append(self.base_url)
            return {"tx_hash": "0xrel", "released_amount": "0.5"}

    import urllib.request

    class _FakeResp:
        def read(self, size=-1):
            import json as _json

            body = _json.dumps({"response": "hi", "eval_count": 10}).encode()
            return body if size < 0 else body[:size]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(esc_mod, "_get_rpc_client", lambda config, base_url, timeout=10: _Rpc(base_url))
    monkeypatch.setattr(esc_mod, "_get_blockchain_rpc_url", lambda config: "http://127.0.0.1:8202")
    monkeypatch.setattr(esc_mod, "_escrow_create", lambda *a, **kw: "contract-1")
    monkeypatch.setattr(jobs_mod, "_escrow_create", lambda *a, **kw: "contract-1")
    monkeypatch.setattr(jobs_mod, "_wait_for_escrow_lock_sealed", lambda *a, **kw: True)
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(jobs_mod, "get_config", _config)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _FakeResp())

    offer = {
        "service_type": "ollama",
        "model": "m",
        "price": "1",
        "price_unit": "per_1k_tokens",
        "provider_address": "0xP",
        "offer_id": "o1",
    }
    import click

    jobs_mod._run_ollama(
        cast(click.Context, SimpleNamespace(obj={})),
        offer,
        "prompt",
        "0xB",
        "dead",
        512,
        False,
        "json",
        node_wallet="0xW",
    )
    assert calls == []


# --- _get_rpc_client: settlement credential header (#1917) ------------------


def test_get_rpc_client_sends_settlement_key_when_configured():
    """The dedicated settlement credential rides as X-Settlement-Key on the
    RPC client; the chain only checks it on release/refund."""
    cfg = SimpleNamespace(
        blockchain_rpc_api_key="rpc-key",
        blockchain_rpc_settlement_api_key="settle-key",
    )
    client = esc_mod._get_rpc_client(cfg, "http://127.0.0.1:8202")
    try:
        assert client.headers["X-API-Key"] == "rpc-key"
        assert client.headers["X-Settlement-Key"] == "settle-key"
    finally:
        client.close()


def test_get_rpc_client_no_settlement_key_no_header():
    cfg = SimpleNamespace(
        blockchain_rpc_api_key="rpc-key",
        blockchain_rpc_settlement_api_key=None,
    )
    client = esc_mod._get_rpc_client(cfg, "http://127.0.0.1:8202")
    try:
        assert client.headers["X-API-Key"] == "rpc-key"
        assert "X-Settlement-Key" not in client.headers
    finally:
        client.close()


# --- MARKET-ESCROW-STRAND-1 (#2953): refund waits for the lock to seal ------


def test_post_escrow_rpc_425_then_seal_retries_same_endpoint(monkeypatch):
    """A 425 'lock not yet sealed' is transient: wait and repost instead of
    falling through to a terminal manual-refund error."""
    sleeps: list[float] = []
    posts: list[str] = []

    class _Rpc:
        def __init__(self, base_url, **kw):
            self.base_url = base_url

        def post(self, endpoint, json=None):
            posts.append(self.base_url)
            if len(posts) == 1:
                raise _StatusError(425, "escrow lock for job_id=j1 is not yet sealed in a block")
            return {"success": True, "refund_tx_hash": "0xrefund"}

    monkeypatch.setattr(esc_mod.time, "sleep", sleeps.append)
    monkeypatch.setattr(esc_mod, "_get_rpc_client", lambda config, base_url, timeout=10: _Rpc(base_url))
    result, failures = esc_mod._post_escrow_rpc(_config(), "/rpc/escrow/j1/refund", {"reason": "job_failed"}, retry_seal=True)
    assert result == {"success": True, "refund_tx_hash": "0xrefund"}
    assert failures == []
    assert posts == ["http://127.0.0.1:8202", "http://127.0.0.1:8202"]
    assert sleeps == [esc_mod._SEAL_WAIT_DEFAULT]


def test_refund_escrow_425_then_seal_succeeds_without_manual_retry(monkeypatch):
    """End-to-end CLI helper pin: coordinator has no payment, the chain rpc
    answers 425 once, and the same refund invocation completes after the seal."""
    posts: list[str] = []
    monkeypatch.setattr(esc_mod, "get_config", _config)
    monkeypatch.setattr(esc_mod, "_coordinator_refund", lambda ctx, job_id, reason: None)
    monkeypatch.setattr(esc_mod.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(esc_mod, "output", lambda *a, **kw: None)
    monkeypatch.setattr(esc_mod, "success", lambda *a, **kw: None)
    monkeypatch.setattr(esc_mod, "info", lambda *a, **kw: None)

    class _Rpc:
        def __init__(self, base_url, **kw):
            self.base_url = base_url

        def post(self, endpoint, json=None):
            posts.append(self.base_url)
            if len(posts) == 1:
                raise _StatusError(425, "escrow lock for job_id=j1 is not yet sealed in a block")
            return {"success": True, "refund_tx_hash": "0xrefund"}

    monkeypatch.setattr(esc_mod, "_get_rpc_client", lambda config, base_url, timeout=10: _Rpc(base_url))
    result = esc_mod.refund_escrow(cast(click.Context, SimpleNamespace(obj={})), "j1", "job_failed")
    assert result == {"success": True, "refund_tx_hash": "0xrefund"}
    assert posts == ["http://127.0.0.1:8202", "http://127.0.0.1:8202"]
