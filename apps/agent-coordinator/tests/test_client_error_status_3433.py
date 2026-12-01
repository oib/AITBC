"""#3433 pins: client errors must not surface as 500s, and WS command
dispatch must be exact-token with a type check.

Covers:

* ``PUT /v1/agents/{id}/status`` — an unknown status string is a 422 and
  an unknown agent is a 404 (previously both 500).
* ``_resolve_demo_credentials`` — only the env var for the attempted
  username is required (a missing unrelated password no longer breaks
  every login), and the misconfiguration error is generic — it must not
  name which ``*_PASSWORD`` variable is unset.
* ``ConnectionManager.trigger_handlers`` — dispatch keys on the first
  whitespace-separated token of a str ``content`` (``"STOPPING"`` must
  not fire PING); non-str content yields ``unknown`` instead of raising
  ``AttributeError`` out of the handler and killing the stream.
* ``hello_handler`` — registered as a coroutine so ``await`` succeeds;
  HELLO previously always reported ``success: False``.
* ``AgentStreamHandler._dispatch_stream_message`` — non-dict frames and
  non-dict ``payload`` values are dropped instead of raising.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routers import auth as auth_router  # noqa: E402
from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentInfo,
    AgentRegistry,
    AgentStatus,
    AgentType,
)
from agent_app.websocket.agent_stream import (  # noqa: E402
    AgentStreamHandler,
    ConnectionManager,
    _register_builtin_handlers,
)


def _seed_agent(registry: AgentRegistry, agent_id: str = "agent-1") -> None:
    now = datetime.now(UTC)
    registry.agents[agent_id] = AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType.WORKER,
        status=AgentStatus.ACTIVE,
        capabilities=[],
        services=[],
        endpoints={},
        metadata={},
        last_heartbeat=now,
        registration_time=now,
    )


@pytest.fixture
def status_client(monkeypatch):
    """TestClient serving the agents router over a real registry."""
    from agent_app.config import settings

    # advisory mode 401s anonymous callers before the handler runs — these
    # pins exercise the handler's own error mapping, so auth is disabled.
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    registry = AgentRegistry()
    _seed_agent(registry)
    state = MagicMock()
    state.agent_registry = registry
    monkeypatch.setattr(agents_router, "state", state)
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    return TestClient(app)


class TestAgentStatusRoute:
    def test_invalid_status_string_is_422_not_500(self, status_client):
        resp = status_client.put("/v1/agents/agent-1/status", json={"status": "bogus-status"})
        assert resp.status_code == 422

    def test_unknown_agent_is_404_not_500(self, status_client):
        resp = status_client.put("/v1/agents/no-such-agent/status", json={"status": "busy"})
        assert resp.status_code == 404

    def test_valid_status_still_200(self, status_client):
        resp = status_client.put("/v1/agents/agent-1/status", json={"status": "busy"})
        assert resp.status_code == 200
        assert resp.json()["new_status"] == "busy"


class TestDemoCredentialResolution:
    def test_missing_unrelated_password_does_not_break_login(self, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret")
        monkeypatch.setenv("OPERATOR_PASSWORD", "op-secret")
        monkeypatch.delenv("USER_PASSWORD", raising=False)
        user_id, role = auth_router._resolve_demo_credentials("admin", "admin-secret")
        assert user_id == "admin_001"
        assert role.value == "admin"

    def test_missing_target_password_is_generic_503(self, monkeypatch):
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        monkeypatch.setenv("OPERATOR_PASSWORD", "op-secret")
        monkeypatch.setenv("USER_PASSWORD", "user-secret")
        with pytest.raises(Exception) as exc_info:
            auth_router._resolve_demo_credentials("admin", "whatever")
        assert getattr(exc_info.value, "status_code", None) == 503
        assert "ADMIN_PASSWORD" not in str(exc_info.value.detail)
        assert "PASSWORD" not in str(exc_info.value.detail)

    def test_unknown_username_is_401_without_env(self, monkeypatch):
        for var in ("ADMIN_PASSWORD", "OPERATOR_PASSWORD", "USER_PASSWORD"):
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(Exception) as exc_info:
            auth_router._resolve_demo_credentials("root", "x")
        assert getattr(exc_info.value, "status_code", None) == 401

    def test_wrong_password_is_401(self, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret")
        with pytest.raises(Exception) as exc_info:
            auth_router._resolve_demo_credentials("admin", "wrong")
        assert getattr(exc_info.value, "status_code", None) == 401


class TestWsCommandDispatch:
    @pytest.fixture
    def manager(self):
        cm = ConnectionManager()
        _register_builtin_handlers(cm)
        return cm

    @pytest.mark.asyncio
    async def test_exact_ping_token_dispatches(self, manager):
        result = await manager.trigger_handlers({"content": "PING"}, MagicMock())
        assert result["message_type"] == "PING"
        assert result["handlers_triggered"] == 1

    @pytest.mark.asyncio
    async def test_substring_does_not_dispatch(self, manager):
        for content in ("STOPPING", "please ping now", "PINGING", "HELLOING"):
            result = await manager.trigger_handlers({"content": content}, MagicMock())
            assert result["message_type"] == "unknown", content
            assert result["handlers_triggered"] == 0, content

    @pytest.mark.asyncio
    async def test_first_token_with_args_dispatches(self, manager):
        result = await manager.trigger_handlers({"content": "  ping the peer  "}, MagicMock())
        assert result["message_type"] == "PING"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content", [123, None, {"text": "PING"}, ["PING"], 4.5])
    async def test_non_str_content_is_unknown_not_a_crash(self, manager, content):
        result = await manager.trigger_handlers({"content": content}, MagicMock())
        assert result["message_type"] == "unknown"
        assert result["handlers_triggered"] == 0

    @pytest.mark.asyncio
    async def test_hello_handler_succeeds(self, manager):
        result = await manager.trigger_handlers({"content": "HELLO"}, MagicMock())
        assert result["message_type"] == "HELLO"
        assert result["handlers_triggered"] == 1
        assert result["results"][0]["success"] is True
        assert result["results"][0]["result"]["action"] == "hello_acknowledged"

    @pytest.mark.asyncio
    async def test_dispatch_drops_non_dict_frame(self):
        handler = AgentStreamHandler(ConnectionManager())
        websocket = AsyncMock()
        await handler._dispatch_stream_message(websocket, "agent-1", ["not", "a", "dict"])
        websocket.send_json.assert_not_called()

    @pytest.mark.asyncio
    async def test_dispatch_drops_non_dict_payload(self):
        handler = AgentStreamHandler(ConnectionManager())
        websocket = AsyncMock()
        await handler._dispatch_stream_message(websocket, "agent-1", {"type": "subscribe", "payload": "oops"})
        websocket.send_json.assert_not_called()
