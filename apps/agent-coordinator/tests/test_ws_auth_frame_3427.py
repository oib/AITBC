"""#3427 pins: WS credentials out of the URL + stream revalidation.

Defects pinned (all die on the unfixed code):

- ``?token=`` query-param JWTs landed in nginx access logs — the endpoints
  took ``token: str | None = Query(...)``. Credentials now arrive as the
  first WS frame ``{"type": "auth", "token": "<jwt>"}``.
- The principal was resolved once at accept — an expired or reaped agent
  kept its stream forever. A per-connection watchdog now closes the
  stream at JWT ``exp`` or when the registry binding is lost.

Module attributes are accessed lazily inside each test so the pins fail
behaviorally (missing function / wrong signature) on unfixed code rather
than at collection time.
"""

from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_app.routers import websocket as ws_router
from agent_app.services import agent_auth
from agent_app.services.agent_auth import AgentPrincipal, OPERATOR_AGENT_ID


def test_endpoints_have_no_token_query_param() -> None:
    """The ``?token=`` credential channel is gone from both stream routes."""
    for fn in (ws_router.websocket_message_stream, ws_router.websocket_presence_stream):
        assert "token" not in inspect.signature(fn).parameters


def test_router_source_has_no_query_token() -> None:
    """No ``token`` Query parameter survives anywhere in the router."""
    import agent_app.routers.websocket as mod

    source = inspect.getsource(mod)
    assert "token: str | None = Query" not in source
    assert 'Query(None, description="JWT bearer token' not in source


@pytest.mark.asyncio
async def test_receive_ws_token_reads_auth_frame() -> None:
    ws = MagicMock()
    ws.receive_json = AsyncMock(return_value={"type": "auth", "token": "jwt-abc"})
    assert await ws_router._receive_ws_token(ws) == "jwt-abc"


@pytest.mark.asyncio
async def test_receive_ws_token_rejects_non_auth_first_frame() -> None:
    ws = MagicMock()
    ws.receive_json = AsyncMock(return_value={"type": "message", "payload": {}})
    assert await ws_router._receive_ws_token(ws) is None


@pytest.mark.asyncio
async def test_receive_ws_token_rejects_missing_token() -> None:
    ws = MagicMock()
    ws.receive_json = AsyncMock(return_value={"type": "auth"})
    assert await ws_router._receive_ws_token(ws) is None


@pytest.mark.asyncio
async def test_watchdog_closes_expired_credential(monkeypatch) -> None:
    monkeypatch.setattr(ws_router, "WS_REVALIDATE_SECONDS", 0.01)
    ws = MagicMock()
    ws.close = AsyncMock()
    principal = AgentPrincipal(agent_id="agent-x", auth_type="jwt", is_admin=False)
    await ws_router._ws_credential_watchdog(ws, principal, time.time() - 1)
    ws.close.assert_awaited_once()
    assert ws.close.await_args.kwargs["code"] == 1008


@pytest.mark.asyncio
async def test_watchdog_closes_revoked_binding(monkeypatch) -> None:
    monkeypatch.setattr(ws_router, "WS_REVALIDATE_SECONDS", 0.01)
    ws = MagicMock()
    ws.close = AsyncMock()
    principal = AgentPrincipal(agent_id="agent-x", auth_type="jwt", is_admin=False, wallet="0xabc")
    monkeypatch.setattr(agent_auth, "ws_binding_alive", AsyncMock(return_value=False))
    await ws_router._ws_credential_watchdog(ws, principal, None)
    ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_watchdog_keeps_live_credential(monkeypatch) -> None:
    monkeypatch.setattr(ws_router, "WS_REVALIDATE_SECONDS", 0.01)
    ws = MagicMock()
    ws.close = AsyncMock()
    principal = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=True)
    task = pytest.importorskip("asyncio").create_task(ws_router._ws_credential_watchdog(ws, principal, time.time() + 3600))
    await pytest.importorskip("asyncio").sleep(0.05)
    task.cancel()
    ws.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_ws_binding_alive_false_when_registry_binding_gone(monkeypatch) -> None:
    """An agent JWT principal dies when the registry no longer binds it."""
    from agent_app import state as app_state

    monkeypatch.setattr(app_state, "agent_registry", None)
    principal = AgentPrincipal(agent_id="agent-gone", auth_type="jwt", is_admin=False, wallet="0xabc")
    assert await agent_auth.ws_binding_alive(principal) is False


@pytest.mark.asyncio
async def test_ws_binding_alive_true_for_operator(monkeypatch) -> None:
    """Operator/admin JWTs carry no agent binding — only expiry kills them."""
    principal = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=True)
    assert await agent_auth.ws_binding_alive(principal) is True


def test_jwt_expiry_reads_exp_claim() -> None:
    """Garbage tokens yield no deadline; the watchdog then relies on binding."""
    assert agent_auth.jwt_expiry("not-a-jwt") is None
    assert agent_auth.jwt_expiry(None) is None
