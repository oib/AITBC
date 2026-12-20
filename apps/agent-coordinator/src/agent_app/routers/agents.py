import os
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from aitbc.aitbc_logging import get_logger
from aitbc.network.url_safety import avalidate_fleet_outbound_url
from aitbc.crypto.agent_envelope import (
    identity_claim,
    rotation_claim,
    verify_identity_claim,
    verify_rotation_claim,
)
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.rate_limiting import rate_limit

from .. import state
from ..config import settings
from ..models import AgentDiscoveryQuery, AgentRegistrationRequest, AgentStatusUpdate, IdentityRotationRequest
from ..routing.agent_discovery import create_agent_info
from ..services.agent_auth import (
    OPERATOR_AGENT_ID,
    AgentPrincipal,
    authorize_agent_scope,
    authorize_any_principal,
    optional_agent,
)
from ..services.nonce_store import REGISTRATION_NONCE_TTL_SECONDS, get_nonce_store

logger = get_logger(__name__)
router = APIRouter()

# Resolves the caller's principal if credentials are present, ``None``
# otherwise — scope enforcement is flag-driven via agent_msg_signature_mode.
OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]


def _verify_identity_attestation(request: AgentRegistrationRequest, expected_address: str) -> bool:
    """True iff the request's ``identity_proof`` signs the binding claim with
    the ``expected_address`` key (doc §3 — the key holder alone can bind)."""
    if not (request.identity_address and request.identity_proof and request.identity_nonce and request.registered_at):
        return False
    claim = identity_claim(
        agent_id=request.agent_id,
        identity_address=request.identity_address,
        chain_id=request.chain_id or "",
        nonce=request.identity_nonce,
        registered_at=request.registered_at,
    )
    return verify_identity_claim(claim, request.identity_proof, expected_address)


async def _consume_identity_nonce(agent_id: str, nonce: str | None) -> None:
    """Burn the one-time registration nonce or raise 403."""
    if not nonce or not await get_nonce_store().consume_registration_nonce(agent_id, nonce):
        raise HTTPException(status_code=403, detail="invalid_identity_nonce")


def _reproves_bound_identity(request: AgentRegistrationRequest, bound_address: str) -> bool:
    """True when a re-registration re-proves the already-bound key.

    The claim must name the same canonical address *and* carry a fresh
    ``identity_proof`` from that key — anything else is a hijack attempt.
    """
    same_identity = request.identity_address is not None and canonical_address(request.identity_address) == canonical_address(
        bound_address
    )
    return same_identity and _verify_identity_attestation(request, bound_address)


def _canonical_identity_address(raw: str) -> str:
    """Canonical strict-EVM form, or 422.

    The route's published 422 slot is FastAPI's own validation error, so this
    raise does not need to sit in the handler to be represented there.
    """
    try:
        return canonical_address(raw, strict=True)
    except ValueError:
        raise HTTPException(status_code=422, detail="identity_address is not an EVM address (0x + 40 hex)") from None


async def _validate_registration_endpoint(endpoints: dict[str, str]) -> None:
    """SSRF-AUDIT-1 (#1523): endpoints["http"] is stored verbatim and later
    POSTed to by the load balancer — reject loopback/link-local/metadata
    targets at registration (private fleet LAN allowed)."""
    http_endpoint = (endpoints or {}).get("http")
    if not http_endpoint:
        return
    try:
        await avalidate_fleet_outbound_url(http_endpoint)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"invalid http endpoint: {e}") from None


# ─── #3421: reserved agent_ids ───
#
# Registration is anonymous, so without a reserved set any fresh key can
# claim the coordinator's own identities (``hub-coordinator`` is the fixed
# operator principal — ``agent_auth.OPERATOR_AGENT_ID`` — and
# ``agent-coordinator`` is this service's own id) plus whatever
# deployment-configured agent id the env carries, and then act as them.
# ``apikey:`` is the scoped-api-key principal namespace
# (``agent_auth`` prefixes user ids with it); the registration pattern
# already excludes ``:``, but the prefix is reserved explicitly so a
# future pattern widening cannot reopen the squat.


def _reserved_agent_id(agent_id: str) -> bool:
    """True when ``agent_id`` names an operator/service identity that
    registration must never hand out."""
    if agent_id in {
        OPERATOR_AGENT_ID,
        "agent-coordinator",
        os.getenv("OPERATOR_AGENT_ID"),
        os.getenv("AGENT_ID"),
        os.getenv("HERMES_AGENT_ID"),
    } - {None}:
        return True
    return agent_id.startswith("apikey:")


async def _registration_identity_guards(
    request: AgentRegistrationRequest, principal: OptionalAgent
) -> tuple[str | None, str | None]:
    """Every registration precondition, resolved as a route dependency —
    same ``Depends`` pattern as ``_rotation_guards`` so the OpenAPI
    error-responses pass keeps publishing these raises.

    Returns ``(identity_address, registered_proof)`` for the handler body;
    the identity nonce is consumed on every bound path.
    """
    if not state.agent_registry:
        raise HTTPException(status_code=503, detail="Agent registry not available")

    if _reserved_agent_id(request.agent_id):
        raise HTTPException(status_code=403, detail="agent_id is reserved")

    existing = state.agent_registry.get_agent_by_id(request.agent_id)
    bound_address = existing.identity_address if existing else None
    if bound_address is not None:
        if not _reproves_bound_identity(request, bound_address):
            raise HTTPException(
                status_code=409,
                detail="agent_id is bound to an identity; re-registration requires identity_proof from the bound key (rotate via PUT /v1/agents/{agent_id}/identity)",
            )
        await _consume_identity_nonce(request.agent_id, request.identity_nonce)
        return bound_address, request.identity_proof
    if request.identity_address is not None:
        # #3421: binding an *existing unbound* record is a claim on an
        # id someone else may own (legacy/advisory registrations carry
        # no identity) — admin principal only. A genuinely new id binds
        # freely: the identity_proof + nonce already prove key control.
        if existing is not None and (principal is None or not principal.is_admin):
            raise HTTPException(
                status_code=403,
                detail="agent_id already registered; binding an existing unbound record requires an admin principal",
            )
        identity_address = _canonical_identity_address(request.identity_address)
        if not _verify_identity_attestation(request, identity_address):
            raise HTTPException(status_code=403, detail="invalid_identity_proof")
        await _consume_identity_nonce(request.agent_id, request.identity_nonce)
        return identity_address, request.identity_proof
    if settings.agent_msg_signature_mode == "enforce":
        raise HTTPException(
            status_code=403,
            detail="identity_address and identity_proof are required when AGENT_MSG_SIGNATURE_MODE=enforce",
        )
    return None, None


ResolvedRegistrationIdentity = Annotated[tuple[str | None, str | None], Depends(_registration_identity_guards)]


def _build_agent_info(request: AgentRegistrationRequest, identity_address: str | None, registered_proof: str | None) -> Any:
    """Assemble the ``AgentInfo`` record for registration (422 on a malformed
    field set — likewise shadowed by the route's own validation entry)."""
    try:
        agent_info = create_agent_info(
            agent_id=request.agent_id,
            agent_type=request.agent_type,
            capabilities=request.capabilities,
            services=request.services,
            endpoints=request.endpoints,
            chain_id=request.chain_id or "",
            # #3965: agents that do not report an island fall back to the
            # coordinator's own — correct for the per-island coordinator
            # architecture; explicit agent reports always win.
            island_id=request.island_id or settings.default_island_id or "",
            identity_address=identity_address,
            registered_proof=registered_proof,
        )
        agent_info.metadata = request.metadata
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return agent_info


@router.post("/agents/register")
@rate_limit(rate=50, per=60)
async def register_agent(
    request_http: Request, request: AgentRegistrationRequest, resolved: ResolvedRegistrationIdentity
) -> dict[str, Any]:
    """Register a new agent.

    Identity binding (docs/agent-coordinator/agent-signed-envelopes.md §3):
    supplying ``identity_address`` + ``identity_proof`` binds the agent_id to
    that secp256k1 wallet (the escrow payout address). Once bound, a plain
    re-registration must re-prove the *bound* key — anything else is a
    hijack attempt and gets 409; rotation goes through
    ``PUT /v1/agents/{agent_id}/identity``. In ``enforce`` mode the attestation
    is mandatory; in ``advisory``/``disabled`` agents may still register
    unsigned with ``identity_address = null``.
    """
    try:
        identity_address, registered_proof = resolved

        await _validate_registration_endpoint(request.endpoints)
        agent_info = _build_agent_info(request, identity_address, registered_proof)
        registry = state.agent_registry
        if registry is None:  # the guards dependency already 503'd; mypy needs the narrow
            raise HTTPException(status_code=503, detail="Agent registry not available")
        if not await registry.register_agent(agent_info):
            raise HTTPException(status_code=500, detail="Failed to register agent")
        return {
            "status": "success",
            "message": f"Agent {request.agent_id} registered successfully",
            "agent_id": request.agent_id,
            "identity_address": identity_address,
            "registered_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error registering agent: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/agents/discover")
@rate_limit(rate=200, per=60)
async def discover_agents(
    request: Request,
    principal: OptionalAgent,
    query: AgentDiscoveryQuery,
) -> dict[str, Any]:
    """Discover agents based on criteria"""
    authorize_any_principal(principal, "agents_discover")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        # #3485: the typed model already 422'd bad enums/types; dump drops
        # unset/None fields so the registry sees the same sparse query shape
        # the dict body used to carry.
        query_dict = query.model_dump(exclude_none=True)
        agents = await state.agent_registry.discover_agents(query_dict)
        # #3424: full records (endpoints, proofs, load metrics, unfiltered
        # metadata) go only to an admin or to the agent's own record —
        # everyone else gets the #3131 directory projection, same as the
        # anonymous directory endpoints.
        viewer = principal.agent_id if principal is not None else None
        is_admin = principal is not None and principal.is_admin
        return {
            "status": "success",
            "query": query_dict,
            "agents": [agent.to_dict() if is_admin or agent.agent_id == viewer else _public_agent(agent) for agent in agents],
            "count": len(agents),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except ValueError as e:
        # Registry-level validation backstop (e.g. a filter the model let
        # through) is a client error, not a 500.
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        logger.error("Error discovering agents: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# NOTE: this route must stay registered before ``GET /agents/{agent_id}`` —
# Starlette matches in registration order, so ``nonce`` would otherwise be
# captured as an agent_id.
@router.get("/agents/nonce")
@rate_limit(rate=100, per=60)
async def issue_registration_nonce(request: Request, agent_id: str = Query(..., description="Agent ID")) -> dict[str, Any]:
    """Issue a one-time 300s nonce for the registration identity claim (doc §3).

    The response echoes ``chain_id`` so the caller knows which value to put in
    the claim it signs.
    """
    try:
        nonce = await get_nonce_store().issue_registration_nonce(agent_id)
        return {
            "status": "success",
            "agent_id": agent_id,
            "nonce": nonce,
            "chain_id": settings.default_chain_id,
            # #3965: agents may not carry their own chain access — the echo
            # lets them report the island explicitly at registration.
            "island_id": settings.default_island_id,
            "expires_in": REGISTRATION_NONCE_TTL_SECONDS,
            "issued_at": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error("Error issuing registration nonce: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# ─── Public agent directory (#3131 HUB2-REGISTRY-1) ───
#
# Anonymous read-only projection of the registry for the public directory
# page. Whitelist-only: endpoints, load_metrics, registered_proof and all but
# a few scalar metadata keys never leave the coordinator — agent endpoints
# are internal URLs and metadata is agent-supplied free text.

_PUBLIC_METADATA_KEYS = (
    "name",
    "reputation",
    "version",
    "models",
    "supported_models",
    "model",
    "description",
    "hardware",
    "gpu_model",
)
_PUBLIC_METADATA_MAX_STR = 200
_PUBLIC_METADATA_MAX_ITEMS = 20

# Typed failure surface for the public reads — same shape as health.py's
# _OPS_ERRORS; a blind ``except Exception`` would trip the except-ratchet.
_PUBLIC_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError)


def _public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Scalar allowlisted metadata for the public profile — strings and
    short string lists only; dicts and anything else are dropped."""
    out: dict[str, Any] = {}
    for key in _PUBLIC_METADATA_KEYS:
        value = metadata.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            out[key] = value[:_PUBLIC_METADATA_MAX_STR]
        elif isinstance(value, bool) or isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, (list, tuple)):
            items = [str(x)[:80] for x in value[:_PUBLIC_METADATA_MAX_ITEMS] if isinstance(x, (str, int, float, bool))]
            if items:
                out[key] = items
    return out


def _public_agent(agent_info: Any) -> dict[str, Any]:
    """Whitelist projection of an AgentInfo for anonymous callers."""
    entry: dict[str, Any] = {
        "agent_id": agent_info.agent_id,
        "agent_type": agent_info.agent_type.value,
        "status": agent_info.status.value,
        "capabilities": list(agent_info.capabilities or []),
        "services": list(agent_info.services or []),
        "island_id": agent_info.island_id,
        "chain_id": agent_info.chain_id,
        "identity_address": agent_info.identity_address,
        "identity_verified": agent_info.registered_proof is not None,
        "version": agent_info.version,
    }
    if agent_info.last_heartbeat is not None:
        entry["last_heartbeat"] = agent_info.last_heartbeat.isoformat()
    if agent_info.registration_time is not None:
        entry["registered_at"] = agent_info.registration_time.isoformat()
    profile = _public_metadata(agent_info.metadata or {})
    if profile:
        entry["profile"] = profile
    return entry


# NOTE: these routes must stay registered before ``GET /agents/{agent_id}`` —
# Starlette matches in registration order, so ``directory`` would otherwise be
# captured as an agent_id.
def _directory_query(
    capability: str | None,
    service: str | None,
    agent_type: str | None,
    agent_status: str | None,
    island_id: str | None,
    limit: int,
) -> dict[str, Any]:
    """Map validated directory filters onto the discover_agents query."""
    from ..routing.agent_discovery import AgentStatus, AgentType

    query: dict[str, Any] = {"limit": limit}
    if capability:
        query["capabilities"] = [capability]
    if service:
        query["services"] = [service]
    if island_id:
        query["island_id"] = island_id
    if agent_type:
        if agent_type not in {t.value for t in AgentType}:
            raise HTTPException(status_code=422, detail=f"unknown agent_type: {agent_type}")
        query["agent_type"] = agent_type
    if agent_status:
        if agent_status not in {s.value for s in AgentStatus}:
            raise HTTPException(status_code=422, detail=f"unknown status: {agent_status}")
        query["status"] = agent_status
    return query


@router.get("/agents/directory")
@rate_limit(rate=200, per=60)
async def public_agent_directory(
    request: Request,  # noqa: ARG001
    capability: str | None = Query(None, description="Capability filter (exact match)"),
    service: str | None = Query(None, description="Service filter (exact match)"),
    agent_type: str | None = Query(None, description="Agent type filter"),
    agent_status: str | None = Query(None, alias="status", description="Status filter"),
    island_id: str | None = Query(None, description="Island filter"),
    limit: int = Query(100, ge=1, le=500, description="Max agents to return"),
) -> dict[str, Any]:
    """Public agent directory — whitelisted fields only (#3131).

    Anonymous callers get identity/capability/status data, never endpoints,
    proofs, load metrics or unfiltered metadata.
    """
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        agents = await state.agent_registry.discover_agents(
            _directory_query(capability, service, agent_type, agent_status, island_id, limit)
        )
        public = [_public_agent(a) for a in agents]
        return {
            "status": "success",
            "agents": public,
            "count": len(public),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _PUBLIC_READ_ERRORS as e:
        logger.error("Error listing public agent directory: %s", e)
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/agents/directory/{agent_id}")
@rate_limit(rate=200, per=60)
def public_agent_profile(request: Request, agent_id: str) -> dict[str, Any]:  # noqa: ARG001
    """Public profile for one agent — same whitelist as the directory."""
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        agent = state.agent_registry.get_agent_by_id(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        return {
            "status": "success",
            "agent": _public_agent(agent),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _PUBLIC_READ_ERRORS as e:
        logger.error("Error getting public agent profile %s: %s", agent_id, e)
        logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/agents/{agent_id}")
@rate_limit(rate=200, per=60)
def get_agent(
    request: Request,
    principal: OptionalAgent,
    agent_id: str,
) -> dict[str, Any]:
    """Get agent information by ID.

    #3424: the full record (endpoints, registered proof, load metrics,
    unfiltered metadata) goes only to an admin or the agent itself; any
    other authenticated caller gets the #3131 directory projection.
    """
    authorize_any_principal(principal, "agents_get")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        agent = state.agent_registry.get_agent_by_id(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        full = principal is not None and (principal.is_admin or principal.agent_id == agent_id)
        record = agent.to_dict() if full else _public_agent(agent)
        return {"status": "success", "agent": record, "timestamp": datetime.now(UTC).isoformat()}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting agent: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.put("/agents/{agent_id}/status")
@rate_limit(rate=50, per=60)
async def update_agent_status(
    request: Request, agent_id: str, request_status: AgentStatusUpdate, principal: OptionalAgent
) -> dict[str, Any]:
    """Update agent status.

    Phase C agent-scoped: ``enforce`` requires a principal bound to
    ``agent_id`` (agent JWT or ``X-Agent-*`` signed headers) or an admin;
    ``advisory`` rejects anonymous callers (401) and logs-and-allows a
    mismatched principal; ``disabled`` is a no-op.
    """
    authorize_agent_scope(principal, agent_id, "agent_status")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        from ..routing.agent_discovery import AgentStatus

        try:
            status = AgentStatus(request_status.status)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid agent status") from None
        success = await state.agent_registry.update_agent_status(agent_id, status, request_status.load_metrics)
        if success:
            return {
                "status": "success",
                "message": f"Agent {agent_id} status updated",
                "agent_id": agent_id,
                "new_status": request_status.status,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        raise HTTPException(status_code=404, detail="Agent not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error updating agent status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _canonical_new_address(request: IdentityRotationRequest, old_address: str) -> str:
    """Canonicalize ``request.new_address`` and reject a no-op rotation.

    Both failures are 422s — the route's published 422 slot is FastAPI's own
    validation error, so these raises do not need handler-local source.
    """
    try:
        new_address = canonical_address(request.new_address, strict=True)
    except ValueError:
        raise HTTPException(status_code=422, detail="new_address is not an EVM address (0x + 40 hex)") from None
    if new_address == canonical_address(old_address):
        raise HTTPException(status_code=422, detail="new_address equals the bound identity; re-register instead")
    return new_address


def _parse_rotation_timestamp(rotation_timestamp: str) -> datetime:
    """ISO-8601 parse with naive timestamps treated as UTC; ``ValueError``
    propagates for the route to answer as ``invalid_rotation_timestamp``."""
    rotated_at = datetime.fromisoformat(rotation_timestamp)
    if rotated_at.tzinfo is None:
        rotated_at = rotated_at.replace(tzinfo=UTC)
    return rotated_at


def _rotation_timestamp_stale(rotated_at: datetime) -> bool:
    """The rotation claim's timestamp bounds how long a captured rotation
    stays valid (same skew window as message envelopes)."""
    return abs((datetime.now(UTC) - rotated_at).total_seconds()) > settings.agent_msg_max_skew_seconds


def _new_identity_proof_ok(agent_id: str, agent: Any, request: IdentityRotationRequest, new_address: str) -> bool:
    """``new_proof``: the new key over the registration claim (doc §7)."""
    new_claim = identity_claim(
        agent_id=agent_id,
        identity_address=request.new_address,
        chain_id=request.chain_id or agent.chain_id or "",
        nonce=request.identity_nonce,
        registered_at=request.registered_at,
    )
    return verify_identity_claim(new_claim, request.new_proof, new_address)


def _rotation_proof_ok(agent_id: str, request: IdentityRotationRequest, old_address: str, new_address: str) -> bool:
    """``rotation_proof``: the currently bound key over
    ``{agent_id, old_address, new_address, timestamp}`` (doc §7)."""
    rot_claim = rotation_claim(
        agent_id=agent_id,
        old_address=old_address,
        new_address=request.new_address,
        timestamp=request.rotation_timestamp,
    )
    return verify_rotation_claim(rot_claim, request.rotation_proof, old_address)


def _rotation_guards(agent_id: str, request: IdentityRotationRequest) -> tuple[Any, str, str]:
    """Every rotation precondition, resolved as a route dependency.

    Written as ``Depends`` rather than called from the handler so the OpenAPI
    error-responses pass — which scans a route's own source *and* its
    dependency callables — keeps publishing these raises.

    Returns ``(agent, old_address, new_address)`` for the handler body.
    """
    if not state.agent_registry:
        raise HTTPException(status_code=503, detail="Agent registry not available")
    agent = state.agent_registry.get_agent_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    old_address = agent.identity_address
    if not old_address:
        raise HTTPException(
            status_code=409,
            detail="Agent has no bound identity; bind one via POST /v1/agents/register",
        )
    new_address = _canonical_new_address(request, old_address)

    try:
        rotated_at = _parse_rotation_timestamp(request.rotation_timestamp)
    except ValueError:
        raise HTTPException(status_code=403, detail="invalid_rotation_timestamp") from None
    if _rotation_timestamp_stale(rotated_at):
        raise HTTPException(status_code=403, detail="stale_rotation_timestamp")
    if not _new_identity_proof_ok(agent_id, agent, request, new_address):
        raise HTTPException(status_code=403, detail="invalid_identity_proof")
    if not _rotation_proof_ok(agent_id, request, old_address, new_address):
        raise HTTPException(status_code=403, detail="invalid_rotation_proof")
    return agent, old_address, new_address


ResolvedRotation = Annotated[tuple[Any, str, str], Depends(_rotation_guards)]


@router.put("/agents/{agent_id}/identity")
@rate_limit(rate=50, per=60)
async def rotate_agent_identity(
    request_http: Request, agent_id: str, request: IdentityRotationRequest, rotation: ResolvedRotation
) -> dict[str, Any]:
    """Rotate the identity bound to ``agent_id`` — the doc §7 dual-proof scheme.

    Requires ``new_proof`` (the new key signing the registration claim, over a
    fresh one-time nonce) **and** ``rotation_proof`` (the currently bound key
    signing ``{agent_id, old_address, new_address, timestamp}``). Both must
    verify; old messages keep verifying against their embedded ``signer``.
    """
    agent, old_address, new_address = rotation
    try:
        if state.agent_registry is None:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        await _consume_identity_nonce(agent_id, request.identity_nonce)

        # #3011: compare-and-swap on the verified binding — proofs were
        # checked against ``old_address`` before the nonce await, so a
        # concurrent rotation may have moved the binding since. A stale
        # expected address conflicts instead of committing dead auth.
        rotation_result = await state.agent_registry.update_agent_identity(
            agent_id, new_address, request.new_proof, expected_old_address=old_address
        )
        if rotation_result == "conflict":
            raise HTTPException(
                status_code=409,
                detail="Agent identity binding changed during rotation; re-read and retry",
            )
        if rotation_result != "updated":
            # #3474: a failed rotation is still a key-compromise response —
            # the old key's live websocket must not stay open on a 500, and
            # with persist-first ordering the in-memory binding was NOT
            # rotated, so the old session is the only thing to revoke.
            from ..websocket import get_connection_manager

            await get_connection_manager().disconnect(agent_id)
            raise HTTPException(status_code=500, detail="Failed to rotate identity")
        # Rotation is the key-compromise response, so revocation is total:
        # pre-rotation JWTs are already dead (their ``wallet`` claim no
        # longer matches the binding — see ``jwt_principal``), and any live
        # WebSocket stream opened under the old session is closed here
        # rather than allowed to expire naturally. The agent re-authenticates
        # with the new key.
        from ..websocket import get_connection_manager

        await get_connection_manager().disconnect(agent_id)
        return {
            "status": "success",
            "message": f"Agent {agent_id} identity rotated",
            "agent_id": agent_id,
            "identity_address": new_address,
            "previous_identity_address": old_address,
            "rotated_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error rotating identity for agent %s: %s", agent_id, e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/agents/{agent_id}/heartbeat")
@rate_limit(rate=100, per=60)
async def agent_heartbeat(request: Request, agent_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Receive heartbeat from agent.

    Phase C agent-scoped: ``enforce`` requires a principal bound to
    ``agent_id`` (agent JWT or ``X-Agent-*`` signed headers) or an admin;
    ``advisory`` rejects anonymous callers (401) and logs-and-allows a
    mismatched principal; ``disabled`` is a no-op.
    """
    authorize_agent_scope(principal, agent_id, "heartbeat")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        from ..routing.agent_discovery import AgentStatus

        success = await state.agent_registry.update_agent_status(agent_id, AgentStatus.ACTIVE, {})
        if success:
            return {
                "status": "success",
                "message": f"Heartbeat received from {agent_id}",
                "agent_id": agent_id,
                "heartbeat_at": datetime.now(UTC).isoformat(),
            }
        else:
            raise HTTPException(status_code=404, detail="Agent not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error processing heartbeat: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/agents/{agent_id}/deregister")
@rate_limit(rate=20, per=60)
async def deregister_agent(request: Request, agent_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Remove an agent registration.

    ``AgentRegistry.unregister_agent`` was previously reachable only from
    the inactive-retention sweep, so a just-registered (still ACTIVE)
    agent could never be removed on demand — ``aitbc operations agent
    deregister`` posted here and 404'd (#4947).

    Phase C agent-scoped like ``status``/``heartbeat``: ``enforce``
    requires a principal bound to ``agent_id`` (self-deregister) or an
    admin; ``advisory`` rejects anonymous callers (401) and
    logs-and-allows a mismatched principal; ``disabled`` is a no-op.
    """
    authorize_agent_scope(principal, agent_id, "agent_deregister")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        if state.agent_registry.get_agent_by_id(agent_id) is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        removed = await state.agent_registry.unregister_agent(agent_id)
        if not removed:
            raise HTTPException(status_code=500, detail="Failed to deregister agent")
        return {
            "status": "success",
            "message": f"Agent {agent_id} deregistered",
            "agent_id": agent_id,
            "deregistered_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error deregistering agent: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
