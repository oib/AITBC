"""A key that is safe to publish, and the boundary that makes it safe (V23-68).

Followers need to call `/register` and `/execute` without holding a hub credential, so the
hub operator provisions a follower-scoped key in each node's `blockchain.env` (out of band —
there is no public bootstrap endpoint; V23-58). That is fine for a key which reaches only
those two endpoints: `/execute` takes the amount and destination from the stored row (V23-62),
and `/register` writes rows the coin-request policy has ruled on (V23-67). Neither will pay
outside the policy however loudly it is asked.

`COORDINATOR_API_KEY` was once distributed the same way, and it is not that kind of key. It
authenticates the operator/admin HTTP surface as the cross-agent ``hub-coordinator`` identity,
and it used to open the agent WebSocket as any ``agent_id`` — that URL-borne path is closed
(``?token=`` resolves JWTs only since PI-API-004/#1181), but the key remains a hub admin
credential that must never be published. And `require_miner_api_key` falls back to
it whenever `miner_api_keys` is empty, which is the default and is what the deployed hub has,
making it a miner credential on coordinator-api's miner, settlement and market routers.

So the tests that matter here are the negative ones. `FOLLOWER_API_KEY` opening `/register`
and `/execute` is the easy half; what makes it publishable is that it opens nothing else, and
that property has to fail loudly if anyone widens a check later.
"""

from __future__ import annotations

import os

import pytest
from fastapi import HTTPException

from agent_app.routers.coin_requests import _require_api_key
from agent_app.routers.websocket import _authenticate_websocket

FOLLOWER_KEY = "follower-" + "f" * 32
HUB_KEY = "hub-" + "c" * 32
MINER_KEY = "miner-" + "m" * 32


@pytest.fixture
def keys(monkeypatch):
    """Both keys configured, as a hub running this actually would be.

    `require_miner_api_key` also consults `coordinator_api.config.settings`, and that
    object is built at import from the whole ambient environment — not just the four
    names below. Deployed nodes carry `NODE_ENV=production` in `/etc/aitbc/*.env`;
    under it the import-time build refuses an unconfigured env (empty client/admin
    key lists, localhost origins, a localhost RPC URL) before the values set here are
    ever read, and the ValidationError reaches the test. The ambient inputs that
    decide which validation branch the build lands in are therefore pinned too.
    """
    monkeypatch.setenv("FOLLOWER_API_KEY", FOLLOWER_KEY)
    monkeypatch.setenv("COORDINATOR_API_KEY", HUB_KEY)
    monkeypatch.setenv("MINER_API_KEYS", MINER_KEY)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    # is_production() reads ENVIRONMENT before APP_ENV/NODE_ENV, so this masks a
    # production-flagged host environment for the import-time Settings() build.
    monkeypatch.setenv("ENVIRONMENT", "test")
    # Validated in every environment, not just production: an ambient value that is
    # malformed, too short, or equal to a hub credential breaks the same build.
    for name in ("CLIENT_API_KEYS", "ADMIN_API_KEYS", "ALLOW_ORIGINS"):
        monkeypatch.delenv(name, raising=False)


# --- What the published key may do -------------------------------------------------------


def test_the_follower_key_is_accepted_for_coin_requests(keys) -> None:
    _require_api_key(FOLLOWER_KEY)


def test_the_hub_key_is_refused_by_default(keys, monkeypatch) -> None:
    """#1855: COORDINATOR_API_KEY no longer opens the faucet routes — only
    the dedicated FOLLOWER_API_KEY does, unless the legacy hatch is armed."""
    monkeypatch.delenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", raising=False)
    with pytest.raises(HTTPException) as raised:
        _require_api_key(HUB_KEY)
    assert raised.value.status_code == 401


def test_the_hub_key_works_under_the_legacy_hatch(keys, monkeypatch) -> None:
    """Migration path: unmigrated hubs keep working while the operator
    provisions FOLLOWER_API_KEY, via explicit opt-in only."""
    monkeypatch.setenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", "1")
    _require_api_key(HUB_KEY)


def test_secret_key_is_refused_by_default(monkeypatch) -> None:
    """#1855: the cluster-wide SECRET_KEY must not be a faucet credential."""
    monkeypatch.delenv("FOLLOWER_API_KEY", raising=False)
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    monkeypatch.delenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", raising=False)
    monkeypatch.setenv("SECRET_KEY", HUB_KEY)

    with pytest.raises(HTTPException) as raised:
        _require_api_key(HUB_KEY)
    assert raised.value.status_code == 401


def test_secret_key_still_works_under_the_legacy_hatch(monkeypatch) -> None:
    monkeypatch.delenv("FOLLOWER_API_KEY", raising=False)
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    monkeypatch.setenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", "1")
    monkeypatch.setenv("SECRET_KEY", HUB_KEY)

    _require_api_key(HUB_KEY)


# --- What it must not do. This is the half that makes publishing it safe -----------------


def test_the_follower_key_does_not_open_the_agent_websocket(keys) -> None:
    """The WebSocket ``?token=`` channel is JWT-only (PI-API-004/#1181).

    If a raw API key ever resolves there, the published key has become an
    impersonation credential in the same moment.
    """
    assert _authenticate_websocket(None, FOLLOWER_KEY) is False


def test_the_hub_key_does_not_open_the_websocket(keys) -> None:
    """PI-API-004 (#1181): ``?token=`` is JWT-only — the shared operator key
    is never accepted there, so it cannot impersonate an agent stream."""
    assert _authenticate_websocket(None, HUB_KEY) is False


def test_a_miner_key_is_accepted(keys) -> None:
    """A key listed in `MINER_API_KEYS` is a miner credential."""
    from aitbc.auth.dependencies import require_miner_api_key

    class _Request:
        headers = {"X-Api-Key": MINER_KEY}

    assert require_miner_api_key(_Request())["role"] == "miner"


def test_the_environment_is_read_even_where_coordinator_api_imports(keys) -> None:
    """V23-68b: the settings object is built at import, so it cannot see a later value.

    `require_miner_api_key` consulted `coordinator_api.config.settings.miner_api_keys` and
    treated a failed *import* as the only reason to look at `MINER_API_KEYS`. Wherever
    coordinator-api is importable — every service that installs it, and this test suite —
    the environment was therefore unreachable, and a configured miner got
    `401: No miner API keys configured`.
    """
    import importlib.util

    from aitbc.auth.dependencies import _configured_miner_keys

    assert importlib.util.find_spec("coordinator_api.config") is not None, (
        "this test only means something while coordinator-api is importable"
    )
    assert MINER_KEY in _configured_miner_keys()


def test_the_follower_key_is_not_a_miner_credential(keys, monkeypatch) -> None:
    """The published follower key is not in `MINER_API_KEYS`."""
    from aitbc.auth.dependencies import require_miner_api_key

    class _Request:
        headers = {"X-Api-Key": FOLLOWER_KEY}

    with pytest.raises(HTTPException) as raised:
        require_miner_api_key(_Request())

    assert raised.value.status_code == 401


def test_the_hub_key_is_not_a_miner_credential(keys) -> None:
    """`COORDINATOR_API_KEY` no longer falls back to a miner credential (V23-68)."""
    from aitbc.auth.dependencies import require_miner_api_key

    class _Request:
        headers = {"X-Api-Key": HUB_KEY}

    with pytest.raises(HTTPException) as raised:
        require_miner_api_key(_Request())

    assert raised.value.status_code == 401


# --- Ordinary rejections -----------------------------------------------------------------


@pytest.mark.parametrize("offered", [None, "", "wrong", FOLLOWER_KEY[:-1], FOLLOWER_KEY + "x"])
def test_anything_else_is_refused(keys, offered) -> None:
    with pytest.raises(HTTPException) as raised:
        _require_api_key(offered)

    assert raised.value.status_code == 401


def test_no_key_configured_refuses_everything(monkeypatch) -> None:
    """An unconfigured hub must fail closed, not open."""
    for name in ("FOLLOWER_API_KEY", "COORDINATOR_API_KEY", "SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)

    for offered in (None, "", "anything"):
        with pytest.raises(HTTPException):
            _require_api_key(offered)


def test_an_empty_configured_key_is_not_a_skeleton_key(monkeypatch) -> None:
    """`FOLLOWER_API_KEY=` in an env file must not mean "accept the empty string"."""
    monkeypatch.setenv("FOLLOWER_API_KEY", "")
    monkeypatch.setenv("COORDINATOR_API_KEY", HUB_KEY)

    with pytest.raises(HTTPException):
        _require_api_key("")


def test_the_published_file_is_not_a_place_for_the_hub_key() -> None:
    """The documentation of the rule, kept next to the code that depends on it.

    `docs/ops/` describes which key is safe to distribute to followers. If that guidance is
    ever removed, this fails and whoever removed it has to decide deliberately.
    """
    guidance = os.path.join(os.path.dirname(__file__), "..", "..", "..", "docs", "ops", "follower-api-key.md")

    with open(os.path.abspath(guidance)) as handle:
        text = handle.read()

    assert "FOLLOWER_API_KEY" in text
    assert "COORDINATOR_API_KEY" in text
