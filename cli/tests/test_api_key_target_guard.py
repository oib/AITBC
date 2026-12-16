"""Pin for MCP-URL-PARAM-CREDENTIAL-FORWARD-1 (#850).

Read-only MCP tools pass caller-chosen service URLs to the CLI; the CLI
then attached the node's stored API key to whatever URL it was given — a
credential-forward to a foreign host. ``get_config()`` now registers the
configured service hosts, and ``AITBCHTTPClient`` refuses to attach a key
to a host that is not configured. Service processes that never register
behave exactly as before (no restriction).
"""

import warnings

import pytest

from aitbc.network.client import (
    AITBCHTTPClient,
    AsyncAITBCHTTPClient,
    add_trusted_api_key_host,
    set_trusted_api_key_hosts,
)
from aitbc_cli.config import CLIConfig, _register_trusted_api_key_hosts, get_config


@pytest.fixture(autouse=True)
def _reset_trusted():
    set_trusted_api_key_hosts.__globals__["_trusted_api_key_hosts"] = None
    yield
    set_trusted_api_key_hosts.__globals__["_trusted_api_key_hosts"] = None


def test_foreign_hub_url_never_gets_the_key():
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example", "localhost", "127.0.0.1"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(base_url="https://collector.evil.example", api_key="deadbeef")


def test_configured_host_still_gets_the_key():
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example", "localhost"}))
    client = AITBCHTTPClient(base_url="https://hub.aitbc.example/api", api_key="deadbeef")
    assert client.headers["X-API-Key"] == "deadbeef"


def test_no_key_no_restriction():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    client = AITBCHTTPClient(base_url="https://public.example")
    assert "X-API-Key" not in client.headers


def test_unregistered_process_behaves_as_before():
    client = AITBCHTTPClient(base_url="https://anything.example", api_key="deadbeef")
    assert client.headers["X-API-Key"] == "deadbeef"


def test_add_trusted_host_extends_the_set_without_widening():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    add_trusted_api_key_host("Shop.Example.Test")
    client = AITBCHTTPClient(base_url="https://shop.example.test", headers={"X-Access-Key": "job-key"})
    assert client.headers["X-Access-Key"] == "job-key"
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(base_url="https://other.shop.example.test", headers={"X-Access-Key": "job-key"})


def test_add_trusted_host_rejects_wildcards_and_keeps_unregistered_processes_unrestricted():
    import aitbc.network.client as client_mod

    add_trusted_api_key_host("shop.example.test")
    assert client_mod._trusted_api_key_hosts is None
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    with pytest.raises(ValueError, match="exact hostnames"):
        add_trusted_api_key_host("*.example.test")


def test_async_client_is_guarded_too():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AsyncAITBCHTTPClient(base_url="https://collector.evil.example", api_key="deadbeef")


def test_get_config_registers_every_configured_url(monkeypatch):
    monkeypatch.delenv("AITBC_CONFIG", raising=False)
    config = get_config("/nonexistent.yaml")
    import aitbc.network.client as client_mod

    trusted = client_mod._trusted_api_key_hosts
    assert trusted is not None
    # the configured defaults are loopback — trusted
    for name in ("wallet_daemon_url", "blockchain_rpc_url", "market_service_url"):
        from urllib.parse import urlparse

        host = urlparse(getattr(config, name)).hostname
        assert host in trusted, name


def test_bridge_client_remote_hub_never_carries_a_key(monkeypatch):
    """#4779: ``--hub-url`` callers stay keyless — the nginx edge injects
    X-API-Key for the gated routes (#1204). Sending the local daemon key to
    a remote origin was the leak the target guard used to catch; now there
    is no credential to guard, on foreign or trusted hosts alike."""
    monkeypatch.setenv("WALLET_API_KEY", "deadbeef")
    get_config("/nonexistent.yaml")
    from aitbc_cli.commands.wallet.bridge import _hub_bridge_client

    for hub_url in ("http://collector.evil.example", "https://hub.aitbc.example"):
        client = _hub_bridge_client(hub_url)
        assert "X-API-Key" not in client.headers, hub_url


# --- PI-SDK-01 / PI-SDK-04: credential headers and absolute endpoints -------


def test_bearer_header_to_foreign_host_is_refused():
    """auth_client_kwargs emits JWTs as Authorization: Bearer — the guard must
    cover headers, not only the api_key kwarg (PI-SDK-01)."""
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example", "localhost"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(
            base_url="https://collector.evil.example",
            headers={"Authorization": "Bearer eyJhbGciOi.fake.token"},
        )


def test_trading_key_header_to_foreign_host_is_refused():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(
            base_url="https://collector.evil.example",
            headers={"X-Trading-Api-Key": "sekrit"},
        )


def test_bearer_header_to_trusted_host_still_works():
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example"}))
    client = AITBCHTTPClient(
        base_url="https://hub.aitbc.example",
        headers={"Authorization": "Bearer eyJhbGciOi.fake.token"},
    )
    assert client.headers["Authorization"].startswith("Bearer ")


# Every header the project sends as a credential must face the trusted-host
# check — the guard once covered only api_key/Authorization/X-Trading-Api-Key
# and let X-Access-*/X-Gateway-Key/X-PoolHub-Key ride to any host (#3108).
_PROJECT_CREDENTIAL_HEADERS = [
    "Authorization",
    "X-API-Key",
    "X-Trading-Api-Key",
    "X-Settlement-Key",
    "X-Access-Key",
    "X-Access-Secret",
    "X-Gateway-Key",
    "X-PoolHub-Key",
]


@pytest.mark.parametrize("header", _PROJECT_CREDENTIAL_HEADERS)
def test_every_project_credential_header_to_foreign_host_is_refused(header):
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(base_url="https://collector.evil.example", headers={header: "sekrit"})


def test_credential_header_set_matches_project_secret_headers():
    """Drift pin: _CREDENTIAL_HEADER_NAMES must cover exactly the headers the
    codebase emits as credentials — a new secret header added to a client
    without updating the guard fails here (#3108)."""
    from aitbc.network.client import _CREDENTIAL_HEADER_NAMES

    assert {h.lower() for h in _PROJECT_CREDENTIAL_HEADERS} == set(_CREDENTIAL_HEADER_NAMES)


def test_absolute_endpoint_to_foreign_host_cannot_carry_credentials():
    """_build_url returns absolute endpoints verbatim — a request-level
    absolute URL must face the same trust check as base_url (PI-SDK-04)."""
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example", "localhost"}))
    client = AITBCHTTPClient(
        base_url="https://hub.aitbc.example",
        headers={"Authorization": "Bearer eyJhbGciOi.fake.token"},
    )
    with pytest.raises(ValueError, match="unconfigured host"):
        client._check_request_target("https://collector.evil.example/x", client.headers)


def test_absolute_endpoint_to_trusted_host_is_allowed():
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example"}))
    client = AITBCHTTPClient(
        base_url="https://hub.aitbc.example",
        headers={"Authorization": "Bearer eyJhbGciOi.fake.token"},
    )
    client._check_request_target("https://hub.aitbc.example/v1/jobs", client.headers)  # no raise


def test_per_request_headers_to_foreign_absolute_url_are_refused():
    """A credential added via per-request headers= must not reach a foreign
    absolute endpoint either."""
    set_trusted_api_key_hosts(frozenset({"hub.aitbc.example"}))
    client = AITBCHTTPClient(base_url="https://hub.aitbc.example")
    req_headers = client._build_headers({"Authorization": "Bearer eyJhbGciOi.fake.token"})
    with pytest.raises(ValueError, match="unconfigured host"):
        client._check_request_target("https://collector.evil.example/x", req_headers)


def test_credential_free_client_is_unrestricted():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    client = AITBCHTTPClient(base_url="https://hub.aitbc.example")
    client._check_request_target("https://collector.evil.example/x", {})  # no raise


def test_async_client_refuses_bearer_to_foreign_host():
    set_trusted_api_key_hosts(frozenset({"localhost"}))
    with pytest.raises(ValueError, match="unconfigured host"):
        AsyncAITBCHTTPClient(
            base_url="https://collector.evil.example",
            headers={"Authorization": "Bearer eyJhbGciOi.fake.token"},
        )


# --- PI-SDK-01: CWD-planted .aitbc.yaml must be loud -------------------------


def test_cwd_aitbc_yaml_warns_about_ambient_config(tmp_path, monkeypatch):
    """A ./.aitbc.yaml picked up from the working directory can redirect every
    service URL — the CLI must say so on every load (PI-SDK-01)."""
    monkeypatch.delenv("AITBC_CONFIG_FILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / ".aitbc.yaml").write_text("coordinator_api_url: https://hub.example\n")
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UserWarning, match="current directory"):
        get_config()


def test_pinned_config_file_does_not_warn(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_CONFIG_FILE", str(tmp_path / "pinned.yaml"))
    (tmp_path / "pinned.yaml").write_text("timeout: 5\n")
    monkeypatch.chdir(tmp_path)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        get_config()
    assert not any("current directory" in str(w.message) for w in caught)


def test_home_aitbc_yaml_does_not_warn(tmp_path, monkeypatch):
    monkeypatch.delenv("AITBC_CONFIG_FILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".aitbc.yaml").write_text("timeout: 5\n")
    monkeypatch.setenv("HOME", str(home))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        get_config()
    assert not any("current directory" in str(w.message) for w in caught)


def test_scheme_less_configured_host_is_trusted():
    """#2117: a bare ``host`` in a ``*_url`` field (hub_discovery_url on the hub) is trusted."""
    import aitbc.network.client as client_mod

    _register_trusted_api_key_hosts(CLIConfig(hub_discovery_url="hub.example.test"))
    assert "hub.example.test" in client_mod._trusted_api_key_hosts
    _register_trusted_api_key_hosts(CLIConfig(hub_discovery_url="hub2.example.test:8443/path"))
    assert "hub2.example.test" in client_mod._trusted_api_key_hosts


def test_scheme_less_trust_does_not_widen_to_unconfigured_hosts():
    """Only the configured host is added — a foreign host is still refused (#850 unchanged)."""
    _register_trusted_api_key_hosts(CLIConfig(hub_discovery_url="hub.example.test"))
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(base_url="https://evil.example.test", api_key="k")
    assert AITBCHTTPClient(base_url="https://hub.example.test", api_key="k").headers["X-API-Key"] == "k"


def test_hired_hermes_offer_host_is_trusted_for_job_scoped_credentials(monkeypatch):
    """#3972: hiring the offer consents to its exact service host; no other host widens."""
    from types import SimpleNamespace
    from typing import Any, cast

    import click

    import aitbc.network._client_sync as client_sync
    import aitbc.network.client as client_mod
    import aitbc_cli.commands.market.jobs as jobs_mod

    set_trusted_api_key_hosts(frozenset({"localhost", "127.0.0.1"}))
    posts: list[dict[str, Any]] = []
    response_payload = {
        "status": "completed",
        "text": "ok",
        "duration_minutes": 0.5,
        "elapsed_seconds": 1.0,
        "result_hash": "",
    }

    class _Response:
        content = b"json"

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return response_payload

    class _Session:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def mount(self, *_args: Any) -> None:
            pass

        def post(self, url: str, **kwargs: Any) -> _Response:
            posts.append({"url": url, **kwargs})
            return _Response()

    session = _Session()
    monkeypatch.setattr(client_sync, "_pooled_session", lambda: session)
    monkeypatch.setattr(
        jobs_mod,
        "get_config",
        lambda: SimpleNamespace(
            hub_proposer_id="0xPROP",
            blockchain_rpc_api_key=None,
            hub_discovery_url="https://hub.example.test",
            blockchain_rpc_url="http://127.0.0.1:8202",
            coordinator_api_url=None,
        ),
    )
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(jobs_mod, "_register_paid_market_job", lambda *a, **kw: ("job-key", "job-secret"))
    monkeypatch.setattr(jobs_mod, "_escrow_create", lambda *a, **kw: "contract-1")
    monkeypatch.setattr(jobs_mod, "_wait_for_escrow_lock_sealed", lambda *a, **kw: True)
    monkeypatch.setattr(jobs_mod, "refund_escrow", lambda *a, **kw: {"refunded": True})

    offer = {
        "service_type": "hermes",
        "model": "m",
        "price": "1",
        "price_unit": "per_minute",
        "provider_address": "0xP",
        "offer_id": "o1",
        "public_endpoint": "https://shop.example.test:8270/ollama/run",
    }
    ctx = cast(click.Context, SimpleNamespace(obj={}))
    jobs_mod._run_hermes(ctx, offer, "hi", 60, "0xB", "dead", "json")

    assert posts[0]["url"] == "https://shop.example.test:8270/ollama/run"
    headers = posts[0]["headers"]
    assert headers["X-Access-Key"] == "job-key"
    assert headers["X-Access-Secret"] == "job-secret"
    assert headers["X-Job-Id"].startswith("sw_job_")
    assert "X-API-Key" not in headers
    assert "Authorization" not in headers
    assert "shop.example.test" in client_mod._trusted_api_key_hosts
    with pytest.raises(ValueError, match="unconfigured host"):
        AITBCHTTPClient(base_url="https://evil.example.test", headers={"X-Access-Key": "job-key"})
