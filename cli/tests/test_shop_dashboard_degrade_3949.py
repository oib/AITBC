"""#3949 pins: the shop dashboard degrades section-by-section — no auth
resolution path may abort the whole render.

Live shape on node2 before the fix: ``_shop_market_offers`` hard-resolved a
client JWT for a public read (``GET /v1/market/offer`` answers 200
unauthenticated); on a shop node with no valid client login,
``ExpiredClientToken`` propagated out of the section collector and the entire
``aitbc dashboard shop`` render died with a traceback — every panel, including
the working ones. ``_coord_headers`` had the same raise-through shape on nodes
without a miner key. Sections are meant to degrade individually via
``_safe_get``/``_note_section_failure`` — these pins hold that contract.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any, cast

import aitbc_cli.commands.dashboard as dashboard_mod
from aitbc_cli import auth as auth_pkg


def _jwt(payload: dict) -> str:
    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'HS256', 'typ': 'JWT'})}.{seg(payload)}.sig"


EXPIRED = {"exp": 1, "sub": "u", "type": "access"}


class _Ctx:
    def __init__(self, obj: dict[str, Any]):
        self.obj = obj


def _config() -> Any:
    return SimpleNamespace(
        hub_discovery_url="http://hub.test",
        node_id="node-test",
        api_key=None,
        coordinator_api_url="http://node.test:8203",
    )


def _expired_store(monkeypatch):
    monkeypatch.setattr(auth_pkg.AuthManager, "get_credential", lambda self, *a, **kw: _jwt(EXPIRED))


def _spy_safe_get(monkeypatch, payload: dict) -> list:
    """Capture every client passed to _safe_get and answer with the payload."""
    seen: list = []

    def _fake(client, endpoint, params=None, section=None, **kw):
        seen.append((client, endpoint))
        return payload

    monkeypatch.setattr(dashboard_mod, "_safe_get", _fake)
    return seen


def test_market_offers_never_raises_with_expired_client_jwt(monkeypatch):
    """The exact node2 shape: expired client credential in the store, public
    market read — rows render, nothing raises."""
    _expired_store(monkeypatch)
    monkeypatch.setattr(dashboard_mod, "_resolve_market_api_key", lambda config: None)
    # #3998: isolate miner env — a real SHOP_WALLET_ADDRESS would re-key the
    # provider filter and drop the fixture offer.
    monkeypatch.setattr(dashboard_mod, "_miner_env", lambda: {})
    _spy_safe_get(
        monkeypatch, {"offers": [{"plugin_id": "p1", "model": "m", "price": 1, "status": "open", "node_id": "miner-1"}]}
    )
    rows = dashboard_mod._shop_market_offers(cast(Any, _Ctx({"config": _config()})), _config(), "miner-1", 5)
    assert rows and rows[0]["Plugin ID"] == "p1"


def test_market_offers_sends_market_key_not_client_jwt(monkeypatch):
    """When a market key resolves it rides as X-API-Key — never a client JWT."""
    monkeypatch.setattr(auth_pkg.AuthManager, "get_credential", lambda self, *a, **kw: None)
    monkeypatch.setattr(dashboard_mod, "_resolve_market_api_key", lambda config: "market-key")
    seen = _spy_safe_get(monkeypatch, {"offers": []})
    dashboard_mod._shop_market_offers(cast(Any, _Ctx({"config": _config()})), _config(), "miner-1", 5)
    assert seen, "the offers read must reach _safe_get"
    client = seen[0][0]
    header_map = getattr(client, "headers", {}) or {}
    assert header_map.get("X-API-Key") == "market-key"
    assert "Authorization" not in header_map


def test_market_offers_no_key_is_fine(monkeypatch):
    """No market key anywhere → no auth header at all; the public read still runs."""
    monkeypatch.setattr(auth_pkg.AuthManager, "get_credential", lambda self, *a, **kw: None)
    monkeypatch.setattr(dashboard_mod, "_resolve_market_api_key", lambda config: None)
    seen = _spy_safe_get(monkeypatch, {"offers": []})
    dashboard_mod._shop_market_offers(cast(Any, _Ctx({"config": _config()})), _config(), "miner-1", 5)
    assert seen
    header_map = getattr(seen[0][0], "headers", {}) or {}
    assert "X-API-Key" not in header_map
    assert "Authorization" not in header_map


def test_coord_headers_expired_jwt_degrades_to_none(monkeypatch):
    """No miner key + expired client JWT → None, not a dashboard-killing raise."""
    _expired_store(monkeypatch)
    monkeypatch.setattr(dashboard_mod, "_miner_env", lambda: {})
    ctx = cast(Any, _Ctx({"config": _config()}))
    assert dashboard_mod._coord_headers(ctx) is None


def test_coord_headers_miner_key_still_wins(monkeypatch):
    """The miner path is unchanged: a miner key always produces headers."""
    _expired_store(monkeypatch)
    monkeypatch.setattr(dashboard_mod, "_miner_env", lambda: {"MINER_API_KEY": "mk", "MINER_ID": "m-1"})
    ctx = cast(Any, _Ctx({"config": _config()}))
    headers = dashboard_mod._coord_headers(ctx)
    assert headers and headers["X-Api-Key"] == "mk"
