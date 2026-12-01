"""Agent principal resolution for HTTP and WebSocket callers (Phase B1).

A *principal* is who the coordinator believes is on the other end of a
request. Three credential types resolve to one:

* **Agent JWT** — minted by ``POST /api/v1/agent/auth/login`` in exchange for
  a wallet signature; carries ``agent_id`` and ``wallet`` claims. The bound
  registry identity is re-checked on every resolution, and the ``wallet``
  claim must still match that binding — identity rotation (the
  key-compromise remediation) therefore revokes every pre-rotation token on
  both HTTP and WebSocket, which share this resolver. Live WebSocket streams
  are closed outright by the rotation endpoint itself.
* **Signed-request headers** — ``X-Agent-Id`` / ``X-Agent-Signature`` /
  ``X-Agent-Timestamp`` / ``X-Agent-Nonce``, where the signature is over the
  canonical ``{"agent_id","timestamp","nonce"}`` claim in the
  ``aitbc-agent-req-v1`` domain. The coordinator enforces the timestamp skew
  window (``agent_msg_max_skew_seconds``) and one-time nonce dedup itself.
* **Shared operator key** — ``COORDINATOR_API_KEY`` / ``SECRET_KEY`` resolves
  to the fixed operator identity ``hub-coordinator`` with ``is_admin``, for
  hub tooling that pre-dates per-agent credentials. Admin/operator-role JWTs
  without an ``agent_id`` claim resolve to the same identity.

``optional_agent`` returns ``None`` whenever no usable credential is present —
including presented-but-invalid credentials, which are logged. ``require_agent``
raises 401 instead, for endpoints that are authenticated in every mode.
Per-endpoint scoping (agent_id ↔ principal matching) lives in
:func:`authorize_agent_scope`, which is a no-op under
``AGENT_MSG_SIGNATURE_MODE=disabled``; under ``advisory`` and ``enforce`` a
missing principal is rejected (401 — #1846 made authentication
mode-independent), a mismatched non-admin principal logs
``agent_authz_mismatch`` under ``advisory`` and gets 403 under ``enforce``.
"""

from __future__ import annotations

import asyncio
import hmac
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request, status

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.agent_envelope import request_body_digest, request_claim, verify_request_claim
from aitbc.crypto.signature_recovery import canonical_address

from .. import state
from ..config import settings
from .nonce_store import get_nonce_store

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

#: Fixed operator identity for the shared key and admin/operator JWTs that
#: carry no ``agent_id`` claim (spec: "hub-coordinator only").
OPERATOR_AGENT_ID = "hub-coordinator"

#: Header names for the signed-request credential.
HEADER_AGENT_ID = "X-Agent-Id"
HEADER_AGENT_SIGNATURE = "X-Agent-Signature"
HEADER_AGENT_TIMESTAMP = "X-Agent-Timestamp"
HEADER_AGENT_NONCE = "X-Agent-Nonce"

#: JWT roles that resolve to the operator identity when no agent_id is claimed.
_OPERATOR_ROLES = frozenset({"admin", "operator"})


@dataclass(frozen=True)
class AgentPrincipal:
    """An authenticated caller.

    ``agent_id`` is the identity the caller may act as; ``wallet`` is the
    registry-bound identity address for agent principals (``None`` for
    operator/user principals); ``is_admin`` marks principals that may cross
    agent boundaries on HTTP endpoints.
    """

    agent_id: str
    wallet: str | None = None
    auth_type: str = "unknown"  # "jwt" | "signed_headers" | "api_key" | "scoped_api_key"
    is_admin: bool = False
    # #1754: permissions carried by scoped API keys (``APIKeyManager``);
    # empty for every other credential type. Per-route enforcement is a
    # later phase — today they only reach the unscoped-principal gates.
    permissions: tuple[str, ...] = ()


def legacy_shared_keys_allowed() -> bool:
    """Whether the cluster-wide shared keys may still authenticate (#1855).

    ``SECRET_KEY`` is loaded by every service in the fleet; accepting it as
    an operator/faucet credential means one env leak yields a hub admin
    principal *and* coin-request authority. ``AITBC_ALLOW_LEGACY_SHARED_KEYS=1``
    is the explicit migration escape hatch — set it only while a deployment
    has not yet provisioned ``FOLLOWER_API_KEY``/``COORDINATOR_API_KEY``.
    Default is closed.
    """
    return os.getenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", "").lower() in ("1", "true", "yes")


def _shared_key_value() -> str | None:
    """The shared coordinator credential, if one is configured.

    #1855: ``SECRET_KEY`` is only consulted under the legacy escape hatch —
    the cluster-wide secret must not double as an operator credential.
    """
    coordinator_key = os.getenv("COORDINATOR_API_KEY")
    if legacy_shared_keys_allowed():
        return coordinator_key or os.getenv("SECRET_KEY")
    return coordinator_key


def const_time_text_eq(a: str, b: str) -> bool:
    """``hmac.compare_digest`` for text that can never raise on non-ASCII.

    #3428: ``compare_digest(str, str)`` raises ``TypeError`` unless both
    sides are ASCII — a non-ASCII Bearer/X-Api-Key/password turned every
    principal-resolving route into a 500. Comparing UTF-8 bytes keeps the
    constant-time property; unpaired surrogates encode to ``?`` and simply
    cannot match a real credential.
    """
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def shared_key_principal(token: str | None) -> AgentPrincipal | None:
    """Resolve the shared coordinator key to the fixed operator principal."""
    expected = _shared_key_value()
    if expected and token and const_time_text_eq(str(token), expected):
        return AgentPrincipal(agent_id=OPERATOR_AGENT_ID, auth_type="api_key", is_admin=True)
    return None


async def _bound_identity(agent_id: str) -> str | None:
    """The registry-bound identity address for ``agent_id``, or ``None``.

    A missing registry, an unregistered agent, or an agent with no bound
    identity all resolve to ``None`` — an agent credential without a binding
    is unverifiable and must not produce a principal.
    """
    registry = state.agent_registry
    if registry is None:
        return None
    try:
        agent = registry.get_agent_by_id(agent_id)
    except _OPS_ERRORS as e:
        logger.warning("Registry lookup for %s failed: %s", agent_id, e)
        return None
    if agent is None or not agent.identity_address:
        return None
    return agent.identity_address


def _stored_admin(subject: Any, admin_roles: frozenset[str], claim_admin: bool) -> bool:
    """#3432: reconcile an admin claim with the persisted RBAC store.

    The store is the source of truth for users it knows, so a demoted
    operator's still-valid JWT stops resolving admin here immediately.
    Subjects the store does not know (agent tokens, pre-store users) keep
    their token claim — stores that never saw an assignment stay empty.
    """
    if subject is None:
        return claim_admin
    from aitbc.auth.permissions import permission_manager

    stored = permission_manager.get_user_role(str(subject))
    if stored.get("status") != "success":
        return claim_admin
    return stored["role"] in admin_roles


async def jwt_principal(token: str | None) -> AgentPrincipal | None:
    """Resolve a JWT bearer token to a principal, or ``None`` if invalid."""
    if not token:
        return None
    try:
        from aitbc.auth import get_jwt_handler

        validation = get_jwt_handler().validate_token(token)
    except _OPS_ERRORS as e:
        logger.warning("agent_auth=fail reason=jwt_error error=%s", e)
        return None
    if not validation.get("valid"):
        logger.warning("agent_auth=fail reason=invalid_jwt")
        return None
    payload: dict[str, Any] = validation.get("payload") or {}
    role = payload.get("role")
    agent_id = payload.get("agent_id")
    if agent_id:
        # An agent JWT only resolves while the agent stays registered+bound to
        # the wallet the token was minted for. The ``wallet`` claim is
        # authoritative for validity (not just informational): identity
        # rotation — the key-compromise remediation — must revoke every
        # pre-rotation token, so a claim that does not match the *current*
        # registry binding is a dead token.
        wallet = await _bound_identity(agent_id)
        if wallet is None:
            logger.warning("agent_auth=fail reason=agent_not_bound agent_id=%s", agent_id)
            return None
        claimed = payload.get("wallet")
        try:
            wallet_matches = claimed is not None and canonical_address(str(claimed)) == canonical_address(wallet)
        except _OPS_ERRORS:
            wallet_matches = False
        if not wallet_matches:
            logger.warning("agent_auth=fail reason=wallet_binding_mismatch agent_id=%s", agent_id)
            return None
        subject = payload.get("sub") or payload.get("user_id")
        return AgentPrincipal(
            agent_id=agent_id,
            wallet=wallet,
            auth_type="jwt",
            is_admin=_stored_admin(subject, frozenset({"admin"}), role == "admin"),
        )
    if role in _OPERATOR_ROLES:
        subject = payload.get("sub") or payload.get("user_id")
        return AgentPrincipal(
            agent_id=OPERATOR_AGENT_ID,
            auth_type="jwt",
            is_admin=_stored_admin(subject, _OPERATOR_ROLES, True),
        )
    subject = payload.get("sub") or payload.get("user_id")
    if subject:
        # A valid non-agent token is still *a* principal (enough for
        # /ws/status); it binds to its subject and matches no agent_id.
        # The store decides admin in both directions (#3432): a promotion
        # takes effect on the stale low-role claim, a demotion revokes it.
        return AgentPrincipal(
            agent_id=str(subject),
            auth_type="jwt",
            is_admin=_stored_admin(subject, _OPERATOR_ROLES, False),
        )
    return None


async def signed_headers_principal(request: Request) -> AgentPrincipal | None:
    """Resolve ``X-Agent-*`` signed-request headers to a principal.

    Returns ``None`` when no such headers are present, and — after logging
    ``agent_auth=fail`` — when a present credential is incomplete, badly
    signed, stale, unbound, or replayed.
    """
    agent_id = request.headers.get(HEADER_AGENT_ID)
    signature = request.headers.get(HEADER_AGENT_SIGNATURE)
    timestamp = request.headers.get(HEADER_AGENT_TIMESTAMP)
    nonce = request.headers.get(HEADER_AGENT_NONCE)
    presented = (agent_id, signature, timestamp, nonce)
    if not any(presented):
        return None
    if agent_id is None or signature is None or timestamp is None or nonce is None:
        logger.warning("agent_auth=fail reason=incomplete_headers agent_id=%s", agent_id)
        return None

    identity = await _bound_identity(agent_id)
    if identity is None:
        logger.warning("agent_auth=fail reason=agent_not_bound agent_id=%s", agent_id)
        return None
    # #3425: the claim binds method, path, body hash and audience — the
    # signature covers the exact request it was minted for, so a captured
    # header set cannot be replayed against another route, verb or payload.
    # ``request.body()`` caches, so downstream body parsing still works.
    body = await request.body()
    claim = request_claim(
        agent_id=agent_id,
        timestamp=timestamp,
        nonce=nonce,
        method=request.method.upper(),
        path=request.url.path,
        body_sha256=request_body_digest(body),
    )
    if not verify_request_claim(claim, signature, identity):
        logger.warning("agent_auth=fail reason=invalid_signature agent_id=%s", agent_id)
        return None
    try:
        signed_at = datetime.fromisoformat(timestamp)
        if signed_at.tzinfo is None:
            signed_at = signed_at.replace(tzinfo=UTC)
    except ValueError:
        logger.warning("agent_auth=fail reason=stale_timestamp agent_id=%s", agent_id)
        return None
    skew = settings.agent_msg_max_skew_seconds
    if abs((datetime.now(UTC) - signed_at).total_seconds()) > skew:
        logger.warning("agent_auth=fail reason=stale_timestamp agent_id=%s", agent_id)
        return None
    # #3425: the nonce must outlive the timestamp's validity window — a
    # future-dated set stays acceptable until signed_at+skew, so dedup keeps
    # the nonce for 2×skew from receipt (signed_at ≤ now+skew ⇒
    # signed_at+skew ≤ now+2·skew).
    if not await get_nonce_store().check_request_nonce(agent_id, nonce, 2 * skew):
        logger.warning("agent_auth=fail reason=nonce_replayed agent_id=%s", agent_id)
        return None
    return AgentPrincipal(agent_id=agent_id, wallet=identity, auth_type="signed_headers")


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        return authorization[7:]
    return None


async def resolve_request_principal(request: Request) -> AgentPrincipal | None:
    """Resolve any credential on the request to a principal, or ``None``.

    Order: signed headers → shared key (``X-Api-Key`` or a Bearer carrying
    the key itself) → Bearer JWT. A credential that fails to resolve falls
    through to the next kind rather than poisoning the request.

    PI-API-004 (#1181): the shared key is never accepted via ``?token=`` —
    a URL-borne credential lands in proxy logs, browser history and
    Referer headers. Query-param tokens resolve as JWTs only.
    """
    principal = await signed_headers_principal(request)
    if principal is not None:
        return principal
    for candidate in (
        request.headers.get("X-Api-Key"),
        _bearer_token(request),
    ):
        principal = shared_key_principal(candidate)
        if principal is not None:
            return principal
    # #1754: ``Authorization: ApiKey <key>`` scoped keys — distinct scheme
    # from Bearer, so they are matched on the raw header before JWT.
    authorization = request.headers.get("Authorization", "")
    scheme, _, scheme_token = authorization.partition(" ")
    if scheme.lower() == "apikey":
        return await scoped_api_key_principal(scheme_token.strip())
    return await jwt_principal(_bearer_token(request))


async def scoped_api_key_principal(token: str | None) -> AgentPrincipal | None:
    """Resolve an ``Authorization: ApiKey <key>`` scoped API key (#1754).

    ``APIKeyManager`` keys carry a per-key ``permissions`` list; until now the
    only consumer was the ``/api-key/validate`` oracle, so generated "scoped"
    keys authenticated nowhere. The principal is deliberately *not* admin and
    its ``agent_id`` is namespaced (``apikey:<user_id>``) so a user id can
    never collide with a registry ``agent_id`` in ``authorize_agent_scope`` —
    scoped keys reach unscoped-principal endpoints only, fail-closed.
    """
    if not token:
        return None
    from aitbc.auth import api_key_manager

    try:
        # validate_api_key does file I/O under a FileLock — keep it off the loop.
        validation = await asyncio.to_thread(api_key_manager.validate_api_key, token)
    except _OPS_ERRORS as e:
        logger.warning("agent_auth=fail reason=api_key_error error=%s", e)
        return None
    if not validation.get("valid"):
        logger.warning("agent_auth=fail reason=invalid_api_key")
        return None
    user_id = str(validation.get("user_id") or "")
    if not user_id:
        return None
    permissions = tuple(str(p) for p in validation.get("permissions") or [])
    return AgentPrincipal(
        agent_id=f"apikey:{user_id}",
        auth_type="scoped_api_key",
        is_admin=False,
        permissions=permissions,
    )


async def resolve_ws_principal(token: str | None) -> AgentPrincipal | None:
    """Resolve a WS auth-frame ``token`` credential to a principal, or ``None``.

    PI-API-004 (#1181): JWT only — the shared coordinator key is never
    accepted on the stream (URL-borne credentials leak into logs and
    history, and the shared key resolves to the cross-agent
    ``hub-coordinator`` identity). Operator tooling uses an admin/operator
    JWT instead. #3427: the credential now arrives in the first auth frame,
    never the ``?token=`` query string.
    """
    return await jwt_principal(token)


def jwt_expiry(token: str | None) -> float | None:
    """``exp`` (unix seconds) of a valid JWT, or ``None``.

    #3427: the WS watchdog closes a stream when its credential expires —
    the token itself is not retained, only this deadline.
    """
    if not token:
        return None
    try:
        from aitbc.auth import get_jwt_handler

        validation = get_jwt_handler().validate_token(token)
    except _OPS_ERRORS:
        return None
    if not validation.get("valid"):
        return None
    exp = (validation.get("payload") or {}).get("exp")
    try:
        return float(exp) if exp is not None else None
    except (TypeError, ValueError):
        return None


async def ws_binding_alive(principal: AgentPrincipal) -> bool:
    """Re-check the registry binding behind a WS principal (#3427).

    Agent JWTs resolve only while the agent stays registered and bound to
    the wallet the token was minted for — the same check ``jwt_principal``
    runs at accept time. Operator/admin JWTs carry no agent binding and
    stay alive until expiry. A reaped or wallet-rotated agent loses its
    stream on the next watchdog tick instead of holding it until restart.
    """
    if principal.auth_type != "jwt" or principal.agent_id == OPERATOR_AGENT_ID:
        return True
    wallet = await _bound_identity(principal.agent_id)
    if wallet is None or principal.wallet is None:
        return False
    try:
        return canonical_address(wallet) == canonical_address(principal.wallet)
    except _OPS_ERRORS:
        return False


async def optional_agent(request: Request) -> AgentPrincipal | None:
    """FastAPI dependency: the request's principal, or ``None``.

    Never raises — advisory/disabled modes must keep unauthenticated traffic
    working, and presented-but-invalid credentials degrade to anonymous (with
    a log line) rather than changing status codes.
    """
    return await resolve_request_principal(request)


async def require_agent(request: Request) -> AgentPrincipal:
    """FastAPI dependency: any valid principal, else 401.

    Accepts agent JWTs, signed headers, the shared operator key, and
    admin/operator/user JWTs — "any valid principal" for endpoints like
    ``GET /ws/status`` that are authenticated in every mode.
    """
    principal = await resolve_request_principal(request)
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def authorize_agent_scope(principal: AgentPrincipal | None, agent_id: str, action: str) -> None:
    """Enforce that ``principal`` may act on ``agent_id``'s resources.

    * ``disabled`` — no-op (explicit migration escape hatch).
    * ``advisory`` — a missing principal is rejected (401): #1846 made
      authentication mode-independent, so anonymous callers can no longer
      reach mutating/admin/message routes; agent_id mismatches still log
      ``agent_authz_mismatch`` and are allowed.
    * ``enforce`` — no principal → 401; non-admin principal acting on another
      agent_id → 403. ``is_admin`` principals (operator key, admin JWT) bypass
      the match so hub tooling keeps working.
    """
    mode = settings.agent_msg_signature_mode
    if mode == "disabled":
        return
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="agent authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if principal.is_admin or principal.agent_id == agent_id:
        return
    if mode == "enforce":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"agent_mismatch: principal '{principal.agent_id}' may not act on agent '{agent_id}' "
                "(check --from-agent/--wallet binding)"
            ),
        )
    logger.warning(
        "agent_authz_mismatch action=%s agent_id=%s principal=%s auth_type=%s mode=%s",
        action,
        agent_id,
        principal.agent_id,
        principal.auth_type,
        mode,
    )


def authorize_any_principal(principal: AgentPrincipal | None, action: str) -> None:
    """Mode-gated "authenticated callers only" check for unscoped endpoints.

    For routes that own no per-agent resource but must stop serving anonymous
    callers once auth is switched on (``POST /v1/tasks/submit`` — a buyer agent
    JWT, signed headers or the operator key all satisfy it).

    * ``disabled`` — no-op (explicit migration escape hatch).
    * ``advisory`` — a missing principal is rejected (401): authentication is
      mode-independent per #1846; any resolved principal passes.
    * ``enforce`` — no principal → 401; any resolved principal passes.
    """
    mode = settings.agent_msg_signature_mode
    if mode == "disabled" or principal is not None:
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="agent authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def authorize_admin_scope(principal: AgentPrincipal | None, action: str) -> None:
    """Admin/operator-only gate for hub-control endpoints (Phase C).

    Covers the coordinator's operator surface — broadcast, load-balancer
    strategy/stats, peer add/remove/read, registry stats, escrow expiry sweep,
    queue clear — which shipped unauthenticated.

    * ``disabled`` — no-op (explicit migration escape hatch).
    * ``advisory`` — a missing principal is rejected (401): authentication is
      mode-independent per #1846; a present-but-non-admin principal logs
      ``scope_mismatch`` and passes.
    * ``enforce`` — no principal → 401; non-``is_admin`` principal → 403.
      ``is_admin`` is held by the shared operator key and admin/operator JWTs
      (and agent JWTs minted with role=admin); a regular agent principal does
      not reach these routes.
    """
    mode = settings.agent_msg_signature_mode
    if mode == "disabled":
        return
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="admin authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if principal.is_admin:
        return
    if mode == "enforce":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin_required")
    logger.warning(
        "scope_mismatch action=%s principal=%s auth_type=%s mode=%s — enforce would 403",
        action,
        principal.agent_id,
        principal.auth_type,
        mode,
    )


def authorize_escrow_party(principal: AgentPrincipal | None, requester: str, agent: str, action: str) -> None:
    """Party-or-admin scoping for escrow metadata reads (#1884).

    Escrow rows expose requester/agent/amount/tx hashes — financial
    metadata that must not be enumerable by any authenticated principal.
    A principal may read the row when its registry-bound wallet matches
    either party address; admins always may.

    * ``disabled`` — no-op (explicit migration escape hatch).
    * ``advisory`` — a missing principal is rejected (401): authentication is
      mode-independent per #1846; a party mismatch logs and passes.
    * ``enforce`` — no principal → 401; non-admin whose bound wallet matches
      neither ``requester`` nor ``agent`` → 403.
    """
    mode = settings.agent_msg_signature_mode
    if mode == "disabled":
        return
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="agent authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if principal.is_admin:
        return
    wallet = principal.wallet
    if wallet:
        bound = canonical_address(wallet)
        parties = {canonical_address(p) for p in (requester, agent) if p}
        if bound in parties:
            return
    if mode == "enforce":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="escrow_party_mismatch")
    logger.warning(
        "escrow_party_mismatch action=%s principal=%s auth_type=%s mode=%s — enforce would 403",
        action,
        principal.agent_id,
        principal.auth_type,
        mode,
    )
