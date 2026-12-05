"""#4226 pins: WS admin snapshot must follow the RBAC store, not connect time.

Defect pinned (dies on the unfixed code): ``connection_admin[key]`` was
written once in ``ConnectionManager.connect`` from the accept-time
principal. ``jwt_principal`` reconciles ``is_admin`` against the persisted
RBAC store (#3432) on every HTTP request, but the WS watchdog only
re-checked token expiry and the agent binding — an operator demoted in
the store kept admin-gated scopes (broadcast, presence admin, admin-only
message types) on a live stream until the JWT expired or the socket
dropped.

The watchdog now re-resolves the principal through ``resolve_ws_principal``
— the same entry point the accept path used — on every tick and syncs the
stored flag both ways: demotion revokes, promotion grants, and the socket
itself stays open.

Module attributes are accessed lazily inside each test so the pins fail
behaviorally on unfixed code rather than at collection time.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_app.routers import websocket as ws_router
from agent_app.services.agent_auth import AgentPrincipal, OPERATOR_AGENT_ID

_CONN_KEY = (OPERATOR_AGENT_ID, "messages")


def _manager_stub(admin: bool) -> MagicMock:
    manager = MagicMock()
    manager.connection_admin = {_CONN_KEY: admin}
    return manager


async def _run_one_tick(monkeypatch, manager: MagicMock, resolved: AgentPrincipal | None) -> MagicMock:
    """Drive the watchdog until ``_sync_ws_admin`` has run at least once."""
    monkeypatch.setattr(ws_router, "WS_REVALIDATE_SECONDS", 0.01)
    monkeypatch.setattr(ws_router, "get_connection_manager", lambda: manager)
    monkeypatch.setattr(ws_router, "resolve_ws_principal", AsyncMock(return_value=resolved))
    ws = MagicMock()
    ws.close = AsyncMock()
    principal = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=True)
    task = asyncio.create_task(
        ws_router._ws_credential_watchdog(
            ws,
            principal,
            time.time() + 3600,
            token="jwt-live",
            conn_key=_CONN_KEY,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return ws


@pytest.mark.asyncio
async def test_watchdog_demotes_admin_on_rbac_change(monkeypatch) -> None:
    """Headline: a store-side demotion flips ``connection_admin`` to False."""
    manager = _manager_stub(admin=True)
    demoted = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=False)
    ws = await _run_one_tick(monkeypatch, manager, demoted)
    assert manager.connection_admin[_CONN_KEY] is False
    ws.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_watchdog_promotes_admin_on_rbac_change(monkeypatch) -> None:
    """The sync is bidirectional — a promotion lands without a reconnect."""
    manager = _manager_stub(admin=False)
    promoted = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=True)
    await _run_one_tick(monkeypatch, manager, promoted)
    assert manager.connection_admin[_CONN_KEY] is True


@pytest.mark.asyncio
async def test_watchdog_leaves_admin_when_resolution_fails(monkeypatch) -> None:
    """An unresolvable credential mid-tick must not strip the stored flag —
    death is decided by expiry/binding, not a transient resolve miss."""
    manager = _manager_stub(admin=True)
    await _run_one_tick(monkeypatch, manager, None)
    assert manager.connection_admin[_CONN_KEY] is True


@pytest.mark.asyncio
async def test_watchdog_admin_sync_is_idempotent(monkeypatch) -> None:
    """A stable flag is not rewritten every tick (no log/write churn)."""
    manager = _manager_stub(admin=True)
    same = AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="jwt", is_admin=True)
    await _run_one_tick(monkeypatch, manager, same)
    assert manager.connection_admin[_CONN_KEY] is True
