"""
WebSocket Router for AITBC Agent Coordinator
Provides WebSocket endpoints for real-time agent messaging and presence tracking
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status

from aitbc.aitbc_logging import get_logger

from ..config import settings
from ..services.agent_auth import (
    AgentPrincipal,
    authorize_admin_scope,
    require_agent,
    resolve_ws_principal,
)
from ..websocket import AgentStreamHandler, get_connection_manager

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
router = APIRouter(prefix="/api/v1/agent", tags=["websocket"])


def _authenticate_websocket(websocket: WebSocket | None, token: str | None) -> bool:
    """Synchronous "is this credential valid" check — the v0.6.5 contract.

    Kept for callers that only need validity, not identity (the follower-key
    scope tests pin this exact signature). The endpoints themselves use
    :func:`resolve_ws_principal`, which additionally yields the principal the
    ``agent_id`` query param is bound to.

    JWT only — like ``resolve_ws_principal``, the shared operator key is
    never accepted here: a URL-borne credential resolves to the cross-agent
    ``hub-coordinator`` identity, which is exactly what PI-API-004 (#1181)
    closed on the live endpoints.
    """
    if not token:
        return False
    try:
        from aitbc.auth import get_jwt_handler

        return bool(get_jwt_handler().validate_token(token).get("valid"))
    except _OPS_ERRORS as e:
        logger.warning("WebSocket JWT validation failed: %s", e)
        return False


async def _reject_ws(websocket: WebSocket, reason: str) -> None:
    """Close a WebSocket connection with 401 status before accepting."""
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
    logger.warning("WebSocket connection rejected: %s", reason)


async def _bind_ws_principal(websocket: WebSocket, agent_id: str, principal: AgentPrincipal) -> bool:
    """Check the ``agent_id`` query param against the token-resolved principal.

    PI-API-004 (#1181): the binding is enforced in EVERY signature mode —
    ``disabled``/``advisory`` no longer open cross-agent streams; a mismatch
    is logged and rejected. ``is_admin`` principals (operator/admin JWT)
    bypass the match so hub tooling keeps working, matching
    ``authorize_agent_scope``.
    """
    if principal.is_admin or principal.agent_id == agent_id:
        return True
    mode = settings.agent_msg_signature_mode
    logger.warning(
        "ws_binding_mismatch agent_id=%s principal=%s auth_type=%s mode=%s",
        agent_id,
        principal.agent_id,
        principal.auth_type,
        mode,
    )
    await _reject_ws(websocket, "agent_id does not match the authenticated principal")
    return False


@router.websocket("/messages/stream")
async def websocket_message_stream(
    websocket: WebSocket,
    agent_id: str = Query(..., description="Agent ID"),
    token: str | None = Query(None, description="JWT bearer token for authentication"),
) -> None:
    """WebSocket endpoint for real-time agent messaging with automatic handler triggering.

    Requires authentication via the ``token`` query parameter — a JWT only.
    The shared operator key and API keys are never accepted via ``?token=``
    (PI-API-004, #1181): the token resolves to a principal and ``agent_id``
    must equal it in EVERY signature mode (admin/operator JWTs resolve to
    ``hub-coordinator`` and bypass the match).
    """
    principal = await resolve_ws_principal(token)
    if principal is None:
        await _reject_ws(websocket, "Authentication required")
        return
    if not await _bind_ws_principal(websocket, agent_id, principal):
        return

    connection_manager = get_connection_manager()
    stream_handler = AgentStreamHandler(connection_manager)

    try:
        await stream_handler.handle_message_stream(websocket, agent_id, principal)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected for agent %s", agent_id)


@router.websocket("/presence/stream")
async def websocket_presence_stream(
    websocket: WebSocket,
    agent_id: str = Query(..., description="Agent ID"),
    token: str | None = Query(None, description="JWT bearer token for authentication"),
) -> None:
    """WebSocket endpoint for real-time agent presence tracking.

    Requires a JWT via the ``token`` query parameter — the shared operator
    key is never accepted there (PI-API-004, #1181). ``agent_id`` is bound
    to the token's principal in every signature mode, like /messages/stream.
    """
    principal = await resolve_ws_principal(token)
    if principal is None:
        await _reject_ws(websocket, "Authentication required")
        return
    if not await _bind_ws_principal(websocket, agent_id, principal):
        return

    connection_manager = get_connection_manager()
    stream_handler = AgentStreamHandler(connection_manager)

    try:
        await stream_handler.handle_presence_stream(websocket, agent_id, principal)
    except WebSocketDisconnect:
        logger.info("WebSocket presence disconnected for agent %s", agent_id)


@router.get("/ws/status")
def websocket_status(principal: Annotated[AgentPrincipal, Depends(require_agent)]) -> dict[str, Any]:
    """Get WebSocket listener status.

    v2.0 B1: requires any valid principal — agent JWT, signed ``X-Agent-*``
    headers, the shared operator key (``X-Api-Key`` header or a Bearer
    carrying the key itself — never ``?token=``, which is JWT-only on WS
    and unread on HTTP), or an admin/operator JWT — in every signature mode.

    #3424: the payload (live connection keys, per-agent queue depths,
    registered handlers) is operator surface — admin-only under ``enforce``.
    """
    authorize_admin_scope(principal, "ws_status")
    connection_manager = get_connection_manager()
    return {
        "active_connections": len(connection_manager.active_connections),
        "connected_agents": connection_manager.get_connected_agents(),
        "registered_handlers": list(connection_manager.message_handlers.keys()),
        "queued_messages": {agent_id: len(messages) for agent_id, messages in connection_manager.agent_inboxes.items()},
        "authenticated_as": principal.agent_id,
        "auth_type": principal.auth_type,
    }
