"""
WebSocket Router for AITBC Agent Coordinator
Provides WebSocket endpoints for real-time agent messaging and presence tracking
"""

import asyncio
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status

from aitbc.aitbc_logging import get_logger

from ..config import settings
from ..services.agent_auth import (
    AgentPrincipal,
    authorize_admin_scope,
    jwt_expiry,
    require_agent,
    resolve_ws_principal,
    ws_binding_alive,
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

#: #3427: the credential arrives as the first WS frame
#: ``{"type": "auth", "token": "<jwt>"}`` — never in the URL, which nginx
#: access logs record. The wait is bounded so unauthenticated sockets
#: cannot park half-open.
WS_AUTH_TIMEOUT_SECONDS = 10.0

#: How often the per-connection watchdog re-checks credential expiry and
#: the agent's registry binding.
WS_REVALIDATE_SECONDS = 30.0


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
    """Close a WebSocket connection with 1008 before/without streaming."""
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
    logger.warning("WebSocket connection rejected: %s", reason)


async def _receive_ws_token(websocket: WebSocket) -> str | None:
    """Read the first-frame ``{"type": "auth", "token": ...}`` credential.

    Returns the JWT string, or ``None`` on timeout, disconnect, malformed
    frame, or a non-auth first message. The socket is already accepted —
    callers reject with :func:`_reject_ws` on ``None``.
    """
    try:
        frame = await asyncio.wait_for(websocket.receive_json(), timeout=WS_AUTH_TIMEOUT_SECONDS)
    except (TimeoutError, WebSocketDisconnect):
        return None
    except _OPS_ERRORS as e:
        logger.warning("WebSocket auth frame read failed: %s", e)
        return None
    if not isinstance(frame, dict) or frame.get("type") != "auth":
        return None
    token = frame.get("token")
    return token if isinstance(token, str) and token else None


async def _sync_ws_admin(token: str, conn_key: tuple[str, str]) -> None:
    """Re-resolve admin for a live stream's connection key (#4226).

    ``resolve_ws_principal`` is the same entry point the accept path ran,
    so the RBAC store (#3432) stays the single source for ``is_admin`` on
    both transports — a demoted operator loses admin-gated scopes on the
    next tick instead of holding the connect-time snapshot until expiry,
    and a promotion takes effect without a reconnect. Only the stored
    flag moves; the socket stays open and non-admin scopes keep working.
    """
    resolved = await resolve_ws_principal(token)
    if resolved is None:
        return
    manager = get_connection_manager()
    stored = manager.connection_admin.get(conn_key)
    if stored is None or stored == resolved.is_admin:
        return
    manager.connection_admin[conn_key] = resolved.is_admin
    logger.info(
        "WebSocket %s admin %s for %s",
        conn_key[1],
        "granted" if resolved.is_admin else "revoked",
        conn_key[0],
    )


async def _ws_credential_watchdog(
    websocket: WebSocket,
    principal: AgentPrincipal,
    expires_at: float | None,
    *,
    token: str | None = None,
    conn_key: tuple[str, str] | None = None,
) -> None:
    """Close the stream when its credential dies (#3427).

    Two death conditions, checked every ``WS_REVALIDATE_SECONDS``:
    the JWT's ``exp`` has passed, or an agent principal's registry binding
    is gone (agent reaped / wallet rotated). Operator/admin JWTs only
    expire — they carry no agent binding. Closing the socket surfaces as a
    disconnect inside the stream handler, which runs its normal cleanup.

    #4226: a live credential also re-resolves ``is_admin`` each tick —
    ``connection_admin`` was a connect-time snapshot, so an RBAC demotion
    survived on the stream while HTTP re-checked the store per request.
    """
    while True:
        await asyncio.sleep(WS_REVALIDATE_SECONDS)
        reason: str | None = None
        if expires_at is not None and time.time() >= expires_at:
            reason = "credential expired"
        elif not await ws_binding_alive(principal):
            reason = "agent binding revoked"
        if reason is not None:
            try:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
            except _OPS_ERRORS:
                pass
            logger.info("WebSocket closed for %s: %s", principal.agent_id, reason)
            return
        if token is not None and conn_key is not None:
            await _sync_ws_admin(token, conn_key)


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


async def _open_ws_stream(
    websocket: WebSocket, agent_id: str, stream_name: str
) -> tuple[AgentStreamHandler, AgentPrincipal, asyncio.Task[None]] | None:
    """Accept + authenticate + arm the watchdog for one WS stream (#3427).

    Returns ``(handler, principal, watchdog)`` on success — the caller runs
    the stream handler and cancels the watchdog in ``finally`` — or
    ``None`` after rejecting the socket.
    """
    await websocket.accept()
    token = await _receive_ws_token(websocket)
    principal = await resolve_ws_principal(token)
    if principal is None:
        await _reject_ws(websocket, "Authentication required")
        return None
    if not await _bind_ws_principal(websocket, agent_id, principal):
        return None
    expires_at = jwt_expiry(token)
    watchdog = asyncio.create_task(
        _ws_credential_watchdog(
            websocket,
            principal,
            expires_at,
            token=token,
            conn_key=(agent_id, stream_name),
        )
    )
    logger.info("WebSocket %s authenticated for %s (auth_type=%s)", stream_name, agent_id, principal.auth_type)
    return AgentStreamHandler(get_connection_manager()), principal, watchdog


@router.websocket("/messages/stream")
async def websocket_message_stream(
    websocket: WebSocket,
    agent_id: str = Query(..., description="Agent ID"),
) -> None:
    """WebSocket endpoint for real-time agent messaging with automatic handler triggering.

    #3427: authentication is the first WS frame —
    ``{"type": "auth", "token": "<jwt>"}`` — never a ``?token=`` query
    parameter (nginx access logs record URLs). The credential is a JWT
    only: the shared operator key and API keys are never accepted
    (PI-API-004, #1181). ``agent_id`` must equal the token's principal in
    EVERY signature mode (admin/operator JWTs resolve to
    ``hub-coordinator`` and bypass the match). A watchdog closes the
    stream at token expiry or when the agent's registry binding is lost.
    """
    opened = await _open_ws_stream(websocket, agent_id, "messages")
    if opened is None:
        return
    stream_handler, principal, watchdog = opened
    try:
        await stream_handler.handle_message_stream(websocket, agent_id, principal)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected for agent %s", agent_id)
    finally:
        watchdog.cancel()


@router.websocket("/presence/stream")
async def websocket_presence_stream(
    websocket: WebSocket,
    agent_id: str = Query(..., description="Agent ID"),
) -> None:
    """WebSocket endpoint for real-time agent presence tracking.

    Same first-frame ``{"type": "auth", "token": "<jwt>"}`` authentication
    as /messages/stream (#3427) — no ``?token=`` query parameter. The
    shared operator key is never accepted (PI-API-004, #1181), ``agent_id``
    binds to the token's principal in every signature mode, and the
    credential watchdog applies identically.
    """
    opened = await _open_ws_stream(websocket, agent_id, "presence")
    if opened is None:
        return
    stream_handler, principal, watchdog = opened
    try:
        await stream_handler.handle_presence_stream(websocket, agent_id, principal)
    except WebSocketDisconnect:
        logger.info("WebSocket presence disconnected for agent %s", agent_id)
    finally:
        watchdog.cancel()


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
