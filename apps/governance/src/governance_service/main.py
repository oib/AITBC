"""
Governance Service main application
Manages governance operations
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

import json

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.auth import APIKeyAuthenticator  # noqa: E402
from aitbc.exceptions import AITBCError  # noqa: E402
from aitbc.health_checks import create_simple_health_response  # noqa: E402
from aitbc.middleware import (
    ErrorHandlerMiddleware,
    PerformanceLoggingMiddleware,
    RequestIDMiddleware,
    RequestValidationMiddleware,
    register_request_validation_error_handler,
)
from aitbc.rate_limiting import client_ip_for_rate_limit, get_rate_limiter, rate_limiting_enabled  # noqa: E402

from .config import settings
from .services.governance_service import GovernanceService
from .services.governance_service_execution import _execution_payload_matches_record
from .storage import get_session, init_db, schema_drift


def _verify_caller_signature(address: str, signature: str | None, payload: dict[str, Any]) -> bool:
    """Verify a secp256k1 signature over the canonical JSON of ``payload``
    against ``address`` — the same verify_request_signature scheme the
    blockchain-node RPC uses (#1091)."""
    if not signature or not address:
        return False
    message = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    try:
        from eth_utils import keccak

        from aitbc.crypto.signature_recovery import SignatureMalformed, verify_signature

        try:
            return verify_signature(keccak(message), signature, address)
        except SignatureMalformed:
            return False
    except (ImportError, TypeError, ValueError, AttributeError, ArithmeticError):
        return False


def _require_signature(address: str, signature: str | None, payload: dict[str, Any]) -> None:
    """403 unless ``signature`` over ``payload`` verifies against ``address``.
    Governance write routes used to take any body — forged stake and vote
    power passed proposals with it (#1091)."""
    if not _verify_caller_signature(address, signature, payload):
        raise HTTPException(status_code=403, detail="caller signature required")


def _unsigned(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "signature"}


def _bind_actor(actor: str, aliases: dict[str, Any]) -> None:
    """Every identity field in a signed body must be absent or equal
    (case-insensitive) to the signing address — otherwise a signer can
    attribute its write to any account (#1091 validator return)."""
    for field, value in aliases.items():
        if value and str(value).lower() != actor.lower():
            raise HTTPException(status_code=403, detail=f"{field} does not match the signing address")


_SIGNED_TTL_SECONDS = 300


async def _check_fresh(payload: dict[str, Any], signature: str | None) -> None:
    """Replay window: the signed body must carry a timestamp within
    TTL, and one signature may be used once (#1091). The used-signature
    store is a table, not process memory, so a restart cannot reopen
    the window (#1132)."""
    import time as _t

    now = _t.time()
    ts = payload.get("timestamp")
    if ts is None:
        raise HTTPException(status_code=403, detail="signed timestamp required")
    try:
        tsf = float(ts)
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="invalid signed timestamp") from None
    # NaN slips past a bare > comparison (nan > 300 is False) — require a
    # finite timestamp or a captured signed body stays fresh forever (#2878).
    if not math.isfinite(tsf) or abs(now - tsf) > _SIGNED_TTL_SECONDS:
        raise HTTPException(status_code=403, detail="signed timestamp outside the freshness window")
    if not signature:
        return
    from .domain.governance import UsedSignature

    async with get_session() as session:
        await session.execute(delete(UsedSignature).where(UsedSignature.expires_at <= now))  # type: ignore[arg-type]
        session.add(UsedSignature(signature=signature, expires_at=now + _SIGNED_TTL_SECONDS))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status_code=403, detail="signature already used") from None


configure_logging(level="INFO", service_name="governance", to_file=True)

logger = get_logger(__name__)

# Write-surface perimeter (#1873): the wallet signature on each mutating body
# binds WHO may act; this key binds WHETHER the caller may reach the write
# surface at all — the same perimeter the api-gateway applies one hop up.
# Read routes stay open for explorers/monitoring. auth_enabled=true with no
# GOVERNANCE_API_KEY fails closed (501): provision the key in the service
# env file before the unit is expected to serve writes.
require_governance_api_key = APIKeyAuthenticator(
    expected_key=settings.api_key,
    auth_enabled=settings.auth_enabled,
    header_name="X-Api-Key",
    success_role="governance_admin",
    # Name the expected credential in 401s so a CLI caller learns it needs
    # GOVERNANCE_API_KEY rather than guessing which of the fleet keys applies (#2411).
    key_name="GOVERNANCE_API_KEY",
)

# Per-client write budget on top of the key check: 30 mutating calls per
# minute per client IP. Governance writes are low-frequency operator actions;
# anything near this rate is abuse or a retry storm.
_governance_write_limiter = get_rate_limiter("governance_service_writes", rate=30, per=60)
# #3894: reads stay unauthenticated (explorers/monitoring rely on it) but
# the proposals list fans out chain reconcile probes — give it a per-IP
# budget so one client cannot turn every GET into an RPC burst.
_governance_read_limiter = get_rate_limiter("governance_service_reads", rate=60, per=60)


async def require_governance_read_budget(request: Request) -> None:
    """Per-IP read budget for probe-fanning read routes (#3894)."""
    if rate_limiting_enabled():
        key = client_ip_for_rate_limit(request)
        if not _governance_read_limiter.is_allowed(key):
            logger.warning("Governance read rate limit exceeded for %s", key)
            raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})


async def require_governance_write_access(request: Request) -> dict[str, Any]:
    """API key + write budget for mutating routes (#1873)."""
    identity = await require_governance_api_key(request)
    if settings.read_only:
        # #3257: standby instances keep serving reads but must not fork DAO
        # state into a database the canonical executor never reads.
        raise HTTPException(
            status_code=503,
            detail="This governance instance is read-only (GOVERNANCE_READ_ONLY); writes go to the canonical instance.",
        )
    if rate_limiting_enabled():
        key = client_ip_for_rate_limit(request)
        if not _governance_write_limiter.is_allowed(key):
            logger.warning("Governance write rate limit exceeded for %s", key)
            raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})
    return identity


# Per-chain governance submission surface: chain RPC transport/status errors,
# aitbc network errors, and tx data-shape errors — each chain fails
# independently into the `failed` list.
_CHAIN_SUBMIT_ERRORS = (
    httpx.HTTPError,
    AITBCError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)


async def _proposal_expiry_loop() -> None:
    """Periodically mark window-ended ACTIVE proposals EXPIRED (#1646).

    The sweep only relabels status — tallies were already frozen at
    voting_ends and create_vote already refuses late votes — so a failed
    pass is logged and retried next interval rather than crashing the app.
    """
    from .config import settings

    if settings.read_only:
        # #3257: a read-only replica must not write at all — its DB is not
        # the canonical state, so even the expiry relabel would diverge.
        logger.info("GOVERNANCE_READ_ONLY set: proposal expiry sweep disabled")
        return

    interval = settings.proposal_expiry_sweep_interval_seconds
    while True:
        try:
            async with get_session() as session:
                svc = GovernanceService(session=session)
                await svc.expire_stale_proposals()
                # #5126: executions claimed by a process that died mid-flight
                # never come back on their own — release or stamp them.
                await svc.recover_stranded_executions()
                # #3894: delegations past expires_at flip is_active off so
                # the append-only table stops accumulating dead rows.
                await svc.expire_stale_delegations()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("proposal expiry sweep failed")
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifecycle events for the Governance Service."""
    logger.info("Starting Governance Service")
    await init_db()
    drift = await schema_drift()
    if drift:
        # #3247: init_db never migrates — surface the drift loudly at boot
        # instead of letting vote/list queries 500 on missing columns.
        logger.error(
            "Governance schema is behind the code's alembic head: %s — run scripts/deployment/run-migrations.sh on this host",
            drift,
        )
    sweep_task = asyncio.create_task(_proposal_expiry_loop())
    # MEM-GOV-CLIENT-LEAK-1 (#3893): one shared BlockchainClient for every
    # request — building it per request leaked an httpx.AsyncClient (fds,
    # connection pool) per chain-touching call. Closed in the finally below.
    from .clients.blockchain import BlockchainClient

    app.state.blockchain_client = BlockchainClient(rpc_url=settings.blockchain_rpc_url)
    try:
        yield
    finally:
        sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass
        client = getattr(app.state, "blockchain_client", None)
        if client is not None:
            await client.aclose()
        logger.info("Shutting down Governance Service")


app = FastAPI(
    title="AITBC Governance Service", description="Manages governance operations", version="0.1.0", lifespan=lifespan
)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(PerformanceLoggingMiddleware)
app.add_middleware(RequestValidationMiddleware, max_request_size=10 * 1024 * 1024)
app.add_middleware(ErrorHandlerMiddleware)


async def get_session_dep() -> AsyncIterator[AsyncSession]:
    """Get database session dependency"""
    async with get_session() as session:
        yield session


class HealthResponse(BaseModel):
    """Health check response"""

    status: str
    service: str


@app.get("/health")
def health() -> HealthResponse:
    """Health check endpoint"""
    return HealthResponse(**create_simple_health_response("governance-service"))


@app.get("/ready")
async def ready() -> dict[str, str]:
    """Readiness check - verifies database connectivity"""
    try:
        async with get_session() as session:
            await session.execute(text("SELECT 1"))
        drift = await schema_drift()
        if drift:
            # #3247: reachable DB is not enough — a schema behind the code's
            # alembic head 500s on migrated columns while /health stays green.
            logger.warning("Readiness failing on schema drift: %s", drift)
            return JSONResponse(  # type: ignore[return-value]
                status_code=503,
                content={"status": "not_ready", "service": "governance-service", "error": "schema migration pending"},
            )
        return {"status": "ready", "service": "governance-service"}
    except Exception:
        # A failed dependency check carries the DSN -- host, port, user -- and
        # /ready is unauthenticated, so the reason goes to the log, not the caller.
        logger.exception("Readiness check failed")
        return JSONResponse(  # type: ignore[return-value]
            status_code=503,
            content={"status": "not_ready", "service": "governance-service", "error": "readiness check failed"},
        )


@app.get("/live")
def live() -> dict[str, str]:
    """Liveness check - verifies service is not stuck"""
    return {"status": "alive", "service": "governance-service"}


@app.get("/v1/governance/status")
def governance_status() -> dict[str, Any]:
    """Get governance status"""
    from .config import settings

    return {
        "status": "operational",
        "service": "governance-service",
        "message": "Governance service is running",
        "chain_id": settings.default_chain_id,
        "blockchain_rpc_url": settings.blockchain_rpc_url,
        "onchain_submission_enabled": settings.enable_onchain_submission,
        "voting_period_blocks": settings.voting_period_blocks,
        "emergency_voting_period_blocks": settings.emergency_voting_period_blocks,
        "quorum_percent": settings.quorum_percent,
        "approval_percent": settings.approval_percent,
        "timelock_blocks": settings.timelock_blocks,
    }


async def get_governance_service(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
) -> GovernanceService:
    """Get governance service instance.

    MEM-GOV-CLIENT-LEAK-1 (#3893): the BlockchainClient — and the
    httpx.AsyncClient it lazily opens — is shared app-wide (created by the
    lifespan, closed on shutdown) instead of built per request. GovernanceService
    itself stays per-request: it only wraps the session plus the shared client.
    """
    client = getattr(request.app.state, "blockchain_client", None)
    if client is None:
        # Lifespan never ran (bare TestClient / direct ASGI): fall back to
        # building once and parking it on app.state so subsequent requests
        # still share — the lock keeps concurrent first-requests from
        # building two.
        lock = getattr(request.app.state, "blockchain_client_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            request.app.state.blockchain_client_lock = lock
        async with lock:
            client = getattr(request.app.state, "blockchain_client", None)
            if client is None:
                from .clients.blockchain import BlockchainClient

                client = BlockchainClient(rpc_url=settings.blockchain_rpc_url)
                request.app.state.blockchain_client = client
    return GovernanceService(session, blockchain_client=client)


@app.get("/v1/governance/profiles")
async def get_profiles(
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    role: str | None = None,
    user_id: str | None = None,
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=100000),
):
    """Get governance profiles"""
    return await svc.list_profiles(role=role, user_id=user_id, limit=limit, offset=offset)


@app.get("/v1/governance/profiles/{profile_id}")
async def get_profile(profile_id: str, svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Get a specific governance profile"""
    return await svc.get_profile(profile_id)


@app.post("/v1/governance/profiles", dependencies=[Depends(require_governance_write_access)])
async def create_profile(profile_data: dict[str, Any], svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Create a new governance profile"""
    actor = str(profile_data.get("caller_address") or "")
    _bind_actor(actor, {"user_id": profile_data.get("user_id")})
    unsigned_profile = _unsigned(profile_data)
    _require_signature(actor, profile_data.get("signature"), unsigned_profile)
    await _check_fresh(unsigned_profile, profile_data.get("signature"))
    profile_data = unsigned_profile
    profile_data["user_id"] = actor
    return await svc.create_profile(profile_data)


@app.get("/v1/governance/proposals", dependencies=[Depends(require_governance_read_budget)])
async def get_proposals(
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    status: str | None = None,
    category: str | None = None,
    proposer_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
):
    """Get governance proposals.

    #3894: returns summaries — the three JSON payload columns
    (``proposal_value``/``proposal_metadata``/``execution_payload``) are
    deferred at the SQL layer and absent from each item; fetch
    ``GET /v1/governance/proposals/{id}`` for the full row.
    """
    proposals = await svc.list_proposals(
        status=status, category=category, proposer_id=proposer_id, limit=limit, include_payload=False
    )
    return [_proposal_list_dict(p) for p in proposals]


@app.get("/v1/governance/proposals/{proposal_id}")
async def get_proposal(proposal_id: str, svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Get a specific proposal"""
    return await svc.get_proposal(proposal_id)


@app.post("/v1/governance/proposals", dependencies=[Depends(require_governance_write_access)])
async def create_proposal(proposal_data: dict[str, Any], svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Create a new proposal"""
    actor = str(proposal_data.get("proposer_address") or "")
    _bind_actor(actor, {"proposer_id": proposal_data.get("proposer_id")})
    unsigned_proposal = _unsigned(proposal_data)
    _require_signature(actor, proposal_data.get("signature"), unsigned_proposal)
    await _check_fresh(unsigned_proposal, proposal_data.get("signature"))
    proposal_data = unsigned_proposal
    proposal_data["proposer_id"] = actor
    try:
        return await svc.create_proposal(proposal_data)
    except ValueError as e:
        # Caller-fixable input errors (bad window, unparseable fields) are
        # 400s — same mapping the relay dispatch and sibling routes use.
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/v1/governance/votes")
async def get_votes(
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    proposal_id: str | None = None,
    voter_id: str | None = None,
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=100000),
):
    """Get votes"""
    return await svc.list_votes(proposal_id=proposal_id, voter_id=voter_id, limit=limit, offset=offset)


@app.post("/v1/governance/votes", dependencies=[Depends(require_governance_write_access)])
async def create_vote(vote_data: dict[str, Any], svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Create a new vote"""
    actor = str(vote_data.get("voter_address") or "")
    _bind_actor(actor, {"voter_id": vote_data.get("voter_id")})
    unsigned_vote = _unsigned(vote_data)
    _require_signature(actor, vote_data.get("signature"), unsigned_vote)
    await _check_fresh(unsigned_vote, vote_data.get("signature"))
    vote_data = unsigned_vote
    vote_data["voter_id"] = actor
    try:
        vote = await svc.create_vote(vote_data)
        # #2213: the best-effort GOVERNANCE_VOTE relay leaves tx_hash empty
        # whenever it does not land (and the caller signature is auth-only,
        # never persisted) — while the advisory tally already counted
        # voting_power_used. Label the on-chain outcome explicitly so the
        # record does not read as "the vote did not count".
        payload = jsonable_encoder(vote)
        payload["onchain_submission"] = "submitted" if vote.tx_hash else "not_submitted"
        payload["onchain_submission_enabled"] = settings.enable_onchain_submission
        return payload
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/v1/governance/treasury")
async def get_treasury(svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Get DAO treasury.

    404s when the ``main_treasury`` row does not exist. This used to answer ``200`` with
    a body of ``null``, which tells a caller "here is the treasury: nothing" — a
    successful response carrying no resource. The documented contract
    (docs/governance/04-API_ENDPOINTS.md) describes an object and no empty case.
    """
    treasury = await svc.get_treasury()
    if treasury is None:
        return JSONResponse(
            status_code=404,
            content={"error": "DAO treasury has not been initialised"},
        )
    return treasury


@app.get("/v1/governance/analytics")
async def get_analytics(svc: Annotated[GovernanceService, Depends(get_governance_service)], period: str | None = None):
    """Get governance analytics"""
    try:
        return await svc.get_analytics(period=period or "monthly")
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/v1/governance/params")
def get_governance_params():
    """Get governance parameters — the same settings ``/v1/governance/status`` reports.

    The previous hardcoded 2 June constants (604800 s period, 0.5 quorum,
    1000-token deposit, …) contradicted the enforced settings and described
    limits nothing enforces, so only backed values are served. Block-based
    fields match ``/status``; seconds-based names from the old contract are
    gone — no caller consumed them.
    """
    from .config import settings

    return {
        "voting_period_blocks": settings.voting_period_blocks,
        "emergency_voting_period_blocks": settings.emergency_voting_period_blocks,
        "quorum_percent": settings.quorum_percent,
        "approval_percent": settings.approval_percent,
        "timelock_blocks": settings.timelock_blocks,
        "emergency_timelock_blocks": settings.emergency_timelock_blocks,
        "emergency_quorum_percent": settings.emergency_quorum_percent,
        "emergency_approval_percent": settings.emergency_approval_percent,
        "snapshot_delay_blocks": settings.snapshot_delay_blocks,
        "voting_power_calculation": "stake_backed_capped_by_onchain_balance",
        "proposal_categories": [
            "market_rule",
            "fee_structure",
            "service_approval",
            "protocol_upgrade",
            "dispute_resolution",
            "parameter_change",
            "emergency",
            "general",
        ],
    }


@app.post("/v1/transactions", dependencies=[Depends(require_governance_write_access)])
async def submit_transaction(
    transaction_data: dict[str, Any], svc: Annotated[GovernanceService, Depends(get_governance_service)]
):
    """Submit governance transaction via the governance service.

    This routes propose/vote/execute through ``GovernanceService`` so on-chain
    GOVERNANCE_* transactions are built and signed when ``enable_onchain_submission``
    is enabled, rather than silently storing unvalidated records.
    """
    transaction_type = transaction_data.get("type")
    action = transaction_data.get("action")
    if transaction_type != "governance":
        return JSONResponse(status_code=400, content={"error": "Invalid transaction type for governance service"})
    # PI-API-002 (#1178): this relay bypassed the caller-signature scheme the
    # dedicated routes enforce (#1091) — forged propose/vote/execute passed
    # with it. Require the same signed caller + freshness window, and bind the
    # claimed actor field for the action being submitted.
    caller = str(transaction_data.get("caller_address") or "")
    action_aliases: dict[str, tuple[str, ...]] = {
        "propose": ("proposer_id", "proposer_address", "proposer"),
        "vote": ("voter_id", "voter_address", "voter"),
        "execute": ("executor_address", "executor_id", "executor"),
    }
    _bind_actor(caller, {k: transaction_data.get(k) for k in action_aliases.get(str(action), ())})
    unsigned_tx = _unsigned(transaction_data)
    _require_signature(caller, transaction_data.get("signature"), unsigned_tx)
    await _check_fresh(unsigned_tx, transaction_data.get("signature"))
    transaction_data = unsigned_tx
    try:
        return await _dispatch_relayed_action(svc, transaction_data, action, caller)
    except ValueError as e:
        # Caller-fixable service errors (bad amount, closed proposal, …) are
        # 400s, not 500s — same mapping the dedicated routes use.
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Transaction submission error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


async def _dispatch_relayed_action(
    svc: GovernanceService,
    transaction_data: dict[str, Any],
    action: Any,
    caller: str,
) -> dict[str, Any] | JSONResponse:
    """Run a signed relay action against the service.

    #3253: ``_bind_actor`` only rejects a *mismatching* actor field — a body
    that omits ``proposer_id``/``voter_id`` passed the gate and then failed
    on the NOT NULL column. The dedicated routes stamp the signing caller as
    the actor unconditionally; do the same here so the relay cannot
    attribute a write to nobody. Extracted from the route for the c901
    complexity ratchet.
    """
    if action == "propose":
        transaction_data["proposer_id"] = caller
    elif action == "vote":
        transaction_data["voter_id"] = caller
    if action == "propose":
        proposal = await svc.create_proposal(transaction_data)
        return {"status": "success", "transaction_id": proposal.proposal_id}
    if action == "vote":
        vote = await svc.create_vote(transaction_data)
        return {"status": "success", "transaction_id": vote.vote_id}
    if action == "execute":
        proposal_id = transaction_data.get("proposal_id")
        executor_address = transaction_data.get("executor_address", "")
        if not proposal_id:
            return JSONResponse(status_code=400, content={"error": "proposal_id is required for execute"})
        executed_proposal = await svc.execute_proposal(proposal_id, executor_address)
        if executed_proposal is None:
            return JSONResponse(status_code=404, content={"error": "Proposal not found"})
        return {
            "status": "success",
            "transaction_id": executed_proposal.proposal_id,
            "tx_hash": executed_proposal.execution_tx_hash,
        }
    return JSONResponse(
        status_code=400,
        content={"error": f"Invalid action: {action}. Only 'propose', 'vote', and 'execute' are supported"},
    )


@app.get("/v1/transactions")
async def get_transactions(
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    transaction_type: str | None = None,
    action: str | None = None,
    status: str | None = None,
    island_id: str | None = None,
    limit: int = Query(500, ge=1, le=1000),
):
    """Query governance transactions"""
    from sqlalchemy import select

    from .domain.governance import Proposal, Vote

    # Neither Proposal nor Vote carries island_id — the old post-filter could
    # only ever produce [] when it was passed, after scanning both tables.
    if island_id:
        return []
    try:
        transactions = []
        if action == "propose" or not action:
            stmt = select(Proposal)
            if status:
                stmt = stmt.where(Proposal.status == status)  # type: ignore[arg-type]
            result = await session.execute(stmt.limit(limit))
            proposals = result.scalars().all()
            transactions.extend(
                [
                    {
                        "id": p.proposal_id,
                        "action": "propose",
                        "title": p.title,
                        "status": p.status,
                        "created_at": p.created_at.isoformat() if p.created_at else None,
                    }
                    for p in proposals
                ]
            )
        # Vote rows carry no status field, so the old post-filter dropped all
        # of them whenever `status` was set — skip the scan in that case.
        if (action == "vote" or not action) and not status:
            vote_result = await session.execute(select(Vote).limit(limit))
            votes = list(vote_result.scalars().all())
            transactions.extend(
                [
                    {
                        "id": v.vote_id,
                        "action": "vote",
                        "proposal_id": v.proposal_id,
                        "vote_type": v.vote_type,
                        "created_at": v.created_at.isoformat() if v.created_at else None,
                    }
                    for v in votes
                ]
            )
        return transactions
    except Exception:
        logger.exception("Transaction query error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


class _SignedBody(BaseModel):
    """Adds the caller signature field shared by the write routes."""

    signature: str | None = None


class StakeRequest(_SignedBody):
    """Request body for token staking.

    Declared as a body model rather than bare scalars: FastAPI reads scalar
    parameters as *query* parameters, so this endpoint required its payload in the
    query string while its only caller — ``aitbc governance stake`` — posts JSON.
    Every invocation got a 422.
    """

    staker_address: str
    amount: Decimal
    lock_period_days: int
    timestamp: float


@app.post("/v1/governance/stake", dependencies=[Depends(require_governance_write_access)])
async def stake_tokens(
    request: StakeRequest,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
):
    """Stake tokens for enhanced voting power"""
    unsigned = _unsigned(request.model_dump(mode="json"))
    _require_signature(request.staker_address, request.signature, unsigned)
    await _check_fresh(unsigned, request.signature)
    staker_address = request.staker_address
    amount = request.amount
    lock_period_days = request.lock_period_days
    try:
        stake = await svc.stake_tokens(staker_address, amount, lock_period_days)
        return {
            "stake_id": stake.stake_id,
            "staker_address": staker_address,
            "amount_staked": amount,
            "lock_period_days": lock_period_days,
            "unstakes_at": stake.unstakes_at.isoformat() if stake.unstakes_at else None,
            "voting_power": await svc.calculate_voting_power(staker_address),
        }
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Staking error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


class UnstakeRequest(_SignedBody):
    """Request body for early unstake (#4759). See ``StakeRequest`` for why
    this is a model — and note ``stake_id`` stays in the signed payload even
    when null, so callers must send the key rather than omit it."""

    staker_address: str
    stake_id: str | None = None
    timestamp: float


@app.post("/v1/governance/unstake", dependencies=[Depends(require_governance_write_access)])
async def unstake_tokens(
    request: UnstakeRequest,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
):
    """Deactivate the caller's active stakes before their lock lapses."""
    unsigned = _unsigned(request.model_dump(mode="json"))
    _require_signature(request.staker_address, request.signature, unsigned)
    await _check_fresh(unsigned, request.signature)
    staker_address = request.staker_address
    try:
        stakes = await svc.unstake_tokens(staker_address, request.stake_id)
        return {
            "staker_address": staker_address,
            "unstaked": [
                {
                    "stake_id": stake.stake_id,
                    "amount_staked": str(stake.amount_staked),
                    "lock_period_days": stake.lock_period_days,
                    "unstakes_at": stake.unstakes_at.isoformat() if stake.unstakes_at else None,
                }
                for stake in stakes
            ],
            "voting_power": await svc.calculate_voting_power(staker_address),
        }
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Unstake error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.get("/v1/governance/voting-power/{address}")
async def get_voting_power_v2(address: str, svc: Annotated[GovernanceService, Depends(get_governance_service)]):
    """Get voting power for an address (v0.4.12 enhanced)"""
    try:
        voting_power = await svc.calculate_voting_power(address)
        return {"address": address, "voting_power": voting_power, "calculated_at": svc.get_current_timestamp()}
    except Exception:
        logger.exception("Voting power calculation error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


class DelegateRequest(_SignedBody):
    """Request body for voting-power delegation. See ``StakeRequest`` for why this is a model."""

    delegator_address: str
    delegate_address: str
    amount: Decimal
    timestamp: float


@app.post("/v1/governance/delegate", dependencies=[Depends(require_governance_write_access)])
async def delegate_voting_power(
    request: DelegateRequest,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
):
    """Delegate voting power to another address"""
    unsigned = _unsigned(request.model_dump(mode="json"))
    _require_signature(request.delegator_address, request.signature, unsigned)
    await _check_fresh(unsigned, request.signature)
    delegator_address = request.delegator_address
    delegate_address = request.delegate_address
    amount = request.amount
    try:
        delegation = await svc.delegate_voting_power(delegator_address, delegate_address, amount)
        return {
            "delegation_id": delegation.delegation_id,
            "delegator_address": delegator_address,
            "delegate_address": delegate_address,
            "voting_power": amount,
            "created_at": delegation.created_at.isoformat() if delegation.created_at else None,
        }
    except ValueError as e:
        # #1644 raised these for the caller to fix (non-positive amount,
        # insufficient power) — a 400, not a 500.
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Delegation error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.post("/v1/governance/proposals/{proposal_id}/close", dependencies=[Depends(require_governance_write_access)])
async def close_proposal_endpoint(
    proposal_id: str,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    body: Annotated[dict[str, Any] | None, Body()] = None,
):
    """Close an active proposal and tally the result."""
    body = body or {}
    signed_close = {"action": "close", "proposal_id": proposal_id, "timestamp": body.get("timestamp")}
    _require_signature(str(body.get("caller_address") or ""), body.get("signature"), signed_close)
    await _check_fresh(signed_close, body.get("signature"))
    try:
        proposal = await svc.close_proposal(proposal_id)
        return {
            "proposal_id": proposal_id,
            "status": proposal.status,
            # str(Decimal), not float(): vote totals are token-power
            # quantities — float() loses precision on a public response
            # (#1635). The signed-payload voting_power float is a separate,
            # consensus-adjacent item and is intentionally untouched.
            "yes_votes": str(proposal.yes_votes),
            "no_votes": str(proposal.no_votes),
            "abstain_votes": str(proposal.votes_abstain),
            "quorum_required": str(proposal.quorum_required),
            "passing_threshold": proposal.passing_threshold,
        }
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Proposal close error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.post("/v1/governance/proposals/{proposal_id}/execute", dependencies=[Depends(require_governance_write_access)])
async def execute_proposal_v2(
    proposal_id: str,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    executor_address: str = "",
    body: Annotated[dict[str, Any] | None, Body()] = None,
):
    """Execute a passed proposal (v0.4.12 enhanced with logging + v0.7.3 on-chain submission)"""
    body = body or {}
    caller = str(body.get("caller_address") or executor_address)
    # executor_address arrives as a query param — bind it to the signing
    # identity and cover it in the signed payload so it cannot be swapped
    # after signing (#2878). Omitted from the payload when empty so clients
    # that never set it keep the old 3-field signature shape.
    signed_execute: dict[str, Any] = {
        "action": "execute",
        "proposal_id": proposal_id,
        "timestamp": body.get("timestamp"),
    }
    if executor_address:
        signed_execute["executor_address"] = executor_address
    _bind_actor(caller, {"executor_address": executor_address})
    _require_signature(caller, body.get("signature"), signed_execute)
    await _check_fresh(signed_execute, body.get("signature"))
    signed_tx = body.get("signed_tx")
    try:
        proposal = await svc.execute_proposal(proposal_id, executor_address=executor_address, signed_tx=signed_tx)
        if not proposal:
            return JSONResponse(status_code=404, content={"error": "Proposal not found"})
        return {
            "proposal_id": proposal_id,
            "status": proposal.status,
            "executed_at": proposal.executed_at.isoformat() if proposal.executed_at else None,
            "tx_hash": proposal.execution_tx_hash,
        }
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        logger.exception("Proposal execution error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


# ============================================================================
# v0.7.4 §B2: Cross-chain governance endpoints
# ============================================================================


class PropagateRequest(BaseModel):
    """Request body for cross-chain proposal propagation."""

    target_chains: list[str]
    # #3255: per-chain client-signed txs — ``{chain_id: signed_tx}``. The
    # cross-chain tx claims ``from = proposal.proposer_id``, so each target
    # chain needs a tx signed by the proposer's key (the caller, bound by
    # _bind_actor). Relaying an unsigned tx just collects a node-side 403.
    signed_txs: dict[str, dict[str, Any]] | None = None
    # PI-API-002 (#1178): caller signature fields — optional on the model so
    # construction stays compatible, enforced by the route handler.
    caller_address: str | None = None
    signature: str | None = None
    timestamp: float | None = None


class SignedCallRequest(BaseModel):
    """Signed caller envelope for cross-chain governance routes (#1178)."""

    caller_address: str | None = None
    signature: str | None = None
    timestamp: float | None = None
    # #3255: per-chain client-signed txs for execute-cross-chain.
    signed_txs: dict[str, dict[str, Any]] | None = None


def _signed_call_body(request: BaseModel | None) -> dict[str, Any]:
    # exclude_unset: the caller signs the JSON it actually sent — dumping
    # defaults (e.g. a None signed_txs the client never sent) would break
    # signature verification (#3255).
    return request.model_dump(exclude_unset=True) if request is not None else {}


# #2875: cross-chain fan-out is caller-influenced (PropagateRequest bodies and
# proposal_value.target_chains) — bound it so one signed request cannot turn
# into an unbounded RPC fan-out.
_MAX_CROSS_CHAIN_TARGETS = 32


def _cross_chain_targets(raw: Any) -> list[str] | None:
    """Validated, deduplicated target-chain list, or None when malformed/over cap."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        return None
    out: list[str] = []
    for c in raw:
        if not isinstance(c, str) or not c.strip():
            return None
        c = c.strip()
        if c not in out:
            out.append(c)
    if len(out) > _MAX_CROSS_CHAIN_TARGETS:
        return None
    return out


def _verify_cross_chain_payload(signed_tx: dict[str, Any], expected: dict[str, Any]) -> None:
    """#3255: a client-signed cross-chain tx must carry the proposal's own
    payload fields — ``_verify_client_signed_tx`` only binds
    proposal_id/proposer/executor/chain_id, so without this a signer could
    attach a valid signature to altered title/description/parameters and
    propagate a different proposal to the target chain. Dict values compare
    by equality; everything else by string form."""
    payload = signed_tx.get("payload") or {}
    for key, want in expected.items():
        got = payload.get(key)
        if isinstance(want, dict):
            if got != want:
                raise ValueError(f"signed_tx.payload.{key} does not match the proposal")
        elif str(got if got is not None else "") != str(want if want is not None else ""):
            raise ValueError(f"signed_tx.payload.{key} does not match the proposal")


async def _submit_signed_cross_chain_tx(
    svc: GovernanceService,
    signed_tx: Any,
    tx_type: str,
    signer: str,
    binding: dict[str, Any],
    payload_check: dict[str, Any],
) -> dict[str, Any]:
    """#3255: verify + relay one client-signed cross-chain governance tx.

    Replaces the old ``signature: ""`` relay that the node always rejected
    with 403 — every target used to land in ``failed[]`` looking like a
    per-chain outage. Raises ValueError on a missing/mismatched tx; callers
    catch it per-chain like any other submit error.
    """
    if not isinstance(signed_tx, dict):
        raise ValueError("no client-signed tx supplied for this chain")
    svc._verify_client_signed_tx(signed_tx, tx_type, signer, binding)
    _verify_cross_chain_payload(signed_tx, payload_check)
    return await svc._blockchain.submit_signed_governance_tx(signed_tx)


async def _require_cross_chain_signature(body: dict[str, Any]) -> str:
    """PI-API-002 (#1178): propagate / aggregate-votes / execute-cross-chain
    used to accept any caller — the submitted on-chain tx claims
    ``from = proposal.proposer_id`` yet nothing proved the caller held that
    key. Require the same caller signature + freshness window as the
    dedicated write routes (#1091)."""
    caller = str(body.get("caller_address") or "")
    unsigned_body = {k: v for k, v in body.items() if k != "signature"}
    _require_signature(caller, body.get("signature"), unsigned_body)
    await _check_fresh(unsigned_body, body.get("signature"))
    return caller


@app.post("/v1/governance/proposals/{proposal_id}/propagate", dependencies=[Depends(require_governance_write_access)])
async def propagate_proposal(
    proposal_id: str,
    request: PropagateRequest,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
) -> dict[str, Any]:
    """Propagate a proposal to one or more target chains (v0.7.4 §B2).

    Relays a client-signed GOVERNANCE_PROPOSE transaction per target chain
    via ``request.signed_txs`` (#3255 — unsigned relays were always rejected
    by the node). The proposal must already exist on the hub chain, and the
    caller must be the proposer.
    """
    from .config import settings

    proposal = await svc.get_proposal(proposal_id)
    if not proposal:
        return JSONResponse(status_code=404, content={"error": "Proposal not found"})  # type: ignore[return-value]

    # #2875: lifecycle guard — draft/defeated/cancelled proposals must not
    # fan out GOVERNANCE_PROPOSE txs to other chains.
    if proposal.status not in ("active", "succeeded", "executed", "expired"):
        return JSONResponse(  # type: ignore[return-value]
            status_code=400,
            content={"error": f"Proposal must be active or decided to propagate (current: {proposal.status})"},
        )

    target_chains = _cross_chain_targets(request.target_chains)
    if target_chains is None:
        return JSONResponse(  # type: ignore[return-value]
            status_code=400,
            content={"error": f"target_chains must be a list of at most {_MAX_CROSS_CHAIN_TARGETS} chain ids"},
        )

    # The propagated tx claims from = proposal.proposer_id, so the caller
    # must sign as that proposer — a third party cannot trigger propagation
    # under someone else's identity (#1178).
    caller = await _require_cross_chain_signature(_signed_call_body(request))
    _bind_actor(caller, {"proposer_id": proposal.proposer_id})

    propagated_to: list[str] = []
    failed: list[str] = []
    tx_hashes: dict[str, str] = {}
    signed_txs = request.signed_txs or {}

    for chain_id in target_chains:
        try:
            # #3255: the tx claims from = proposal.proposer_id, so it must be
            # signed by the proposer's key — supplied per-chain by the caller
            # (who _bind_actor already proved IS the proposer). The payload
            # must carry this proposal's own fields verbatim.
            # #5119: execution_payload belongs on this list — without it the
            # payload sealed on the target chain can differ from the
            # proposal exactly as on the hub chain. Compared in the resolved
            # form, the same shape the hub-chain binding uses.
            from aitbc.governance.onchain import resolve_execution_payload

            expected_payload = {
                "proposal_id": proposal_id,
                "proposer": proposal.proposer_id,
                "title": proposal.title,
                "description": proposal.description,
                "proposal_type": proposal.proposal_type,
                "parameters": proposal.proposal_value,
                "execution_payload": resolve_execution_payload(proposal.proposal_type, proposal.execution_payload),
                "chain_id": chain_id,
            }
            result = await _submit_signed_cross_chain_tx(
                svc,
                signed_txs.get(chain_id),
                "GOVERNANCE_PROPOSE",
                proposal.proposer_id,
                {"proposal_id": proposal_id, "proposer": proposal.proposer_id, "chain_id": chain_id},
                expected_payload,
            )
            # #5125: the node answers ``transaction_hash`` (same key-name
            # defect as execute-cross-chain).
            tx_hash = result.get("transaction_hash") or result.get("tx_hash") or ""
            tx_hashes[chain_id] = tx_hash
            propagated_to.append(chain_id)
            logger.info("Propagated proposal %s to chain %s (tx=%s)", proposal_id, chain_id, tx_hash)
        except _CHAIN_SUBMIT_ERRORS as e:
            logger.error("Failed to propagate proposal %s to chain %s: %s", proposal_id, chain_id, e)
            failed.append(chain_id)

    return {
        "proposal_id": proposal_id,
        "propagated_to": propagated_to,
        "failed": failed,
        "tx_hashes": tx_hashes,
        "hub_chain": settings.default_chain_id,
    }


def _json_num(d: Any) -> int | float:
    """Numeric → JSON number: int when integral, else float (#1649).

    sqlite hands back int/float where postgres gives Decimal, and raw
    Decimals serialize as strings through the response encoder — normalize
    everything to a real JSON number either way.
    """
    dec = d if isinstance(d, Decimal) else Decimal(str(d))
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def _proposal_list_dict(p: Any) -> dict[str, Any]:
    """Summary fields for ``GET /v1/governance/proposals`` (#3894).

    The list route defers the JSON payload columns at the SQL layer, so
    this dict reads only scalar attributes — accessing a deferred column
    on an async session would raise ``MissingGreenlet``.
    """
    return {
        "proposal_id": p.proposal_id,
        "proposer_id": p.proposer_id,
        "title": p.title,
        "description": p.description,
        "category": p.category,
        "proposal_type": p.proposal_type,
        "quorum_required": p.quorum_required,
        "yes_votes": p.yes_votes,
        "no_votes": p.no_votes,
        "execution_tx_hash": p.execution_tx_hash,
        "execution_timestamp": p.execution_timestamp,
        "chain_id": p.chain_id,
        "block_height": p.block_height,
        "tx_hash": p.tx_hash,
        "voting_ends_block": p.voting_ends_block,
        "voting_ended_height": p.voting_ended_height,
        "votes_for": p.votes_for,
        "votes_against": p.votes_against,
        "votes_abstain": p.votes_abstain,
        "passing_threshold": p.passing_threshold,
        "snapshot_block": p.snapshot_block,
        "snapshot_timestamp": p.snapshot_timestamp,
        "status": str(p.status),
        "created_at": p.created_at,
        "voting_starts": p.voting_starts,
        "voting_ends": p.voting_ends,
        "executed_at": p.executed_at,
    }


def _vote_public_dict(v: Any) -> dict[str, Any]:
    """Curated public fields for one Vote row (#1649).

    Replaces returning raw ORM objects, which serialized every column —
    including internals — into the response. ``signature`` is deliberately
    excluded: it is credential-adjacent material, not tally data.
    """
    return {
        "vote_id": v.vote_id,
        "proposal_id": v.proposal_id,
        "voter_id": v.voter_id,
        "vote_type": str(v.vote_type),
        "voting_power_used": _json_num(v.voting_power_used or Decimal("0")),
        "voting_power": _json_num(v.voting_power or Decimal("0")),
        "vote_weight": _json_num(v.vote_weight or Decimal("0")),
        "reason": v.reason,
        "delegated_from": v.delegated_from,
        "chain_id": v.chain_id,
        "block_height": v.block_height,
        "tx_hash": v.tx_hash,
        "created_at": v.created_at,
    }


@app.post("/v1/governance/proposals/{proposal_id}/aggregate-votes", dependencies=[Depends(require_governance_write_access)])
async def aggregate_votes(
    proposal_id: str,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    request: SignedCallRequest | None = None,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0, le=100000),
) -> dict[str, Any]:
    """Aggregate votes for a proposal (v0.7.4 §B2).

    #3255: reads ONLY the local vote tally — there is no cross-chain vote
    ``chains_aggregated`` fan-out; the field names this service's own RPC
    URL so callers can see the tally is single-chain. Multi-chain tally
    merging is not implemented.

    #1649: ``total_for``/``total_against``/``total_abstain`` are
    token-weighted sums of ``voting_power_used`` (previously raw vote-row
    counts), and ``votes`` carries a curated public field set — signature
    and ORM internals are not exposed.
    """
    await _require_cross_chain_signature(_signed_call_body(request))
    # #3894: tallies come from a SQL GROUP BY (no row materialization) and
    # the votes list is paginated — it used to return every Vote row.
    tally = await svc.vote_tally(proposal_id=proposal_id)
    total_for = tally.get("for", (0, Decimal("0")))[1] + tally.get("yes", (0, Decimal("0")))[1]
    total_against = tally.get("against", (0, Decimal("0")))[1] + tally.get("no", (0, Decimal("0")))[1]
    total_abstain = tally.get("abstain", (0, Decimal("0")))[1]
    vote_row_count = sum(count for count, _weight in tally.values())
    votes = await svc.list_votes(proposal_id=proposal_id, limit=limit, offset=offset)
    chains_aggregated = [svc._blockchain.rpc_url] if vote_row_count else []

    return {
        "proposal_id": proposal_id,
        "total_for": _json_num(total_for),
        "total_against": _json_num(total_against),
        "total_abstain": _json_num(total_abstain),
        "chains_aggregated": chains_aggregated,
        "vote_row_count": vote_row_count,
        "votes_offset": offset,
        "votes_limit": limit,
        "has_more_votes": offset + len(votes) < vote_row_count,
        "votes": [_vote_public_dict(v) for v in votes],
    }


async def _reconcile_cross_chain_records(svc: GovernanceService, proposal_id: str, executions: dict[str, Any]) -> bool:
    """#5125 reconcile pass over the per-chain execution records — extracted
    from execute_cross_chain so its branch tree stays under the complexity
    ratchet. Mutates ``executions`` in place; returns True when any record
    changed (a re-write of the metadata is owed)."""
    reconciled = False
    for chain_id in list(executions):
        record = dict(executions[chain_id] or {})
        if record.get("status") == "executed":
            continue
        try:
            sealed_now = await svc._blockchain.get_sealed_governance_proposal(proposal_id, chain_id)
        except _CHAIN_SUBMIT_ERRORS as e:
            logger.warning("cross-chain reconcile probe failed for %s on %s: %s", proposal_id, chain_id, e)
            continue
        if sealed_now and sealed_now.get("executed"):
            record["status"] = "executed"
            record["executed_at"] = datetime.now(UTC).isoformat()
            executions[chain_id] = record
            reconciled = True
            continue
        recorded_hash = record.get("tx_hash") or ""
        if recorded_hash:
            try:
                tx_now = await svc._blockchain.get_transaction(recorded_hash, chain_id)
            except _CHAIN_SUBMIT_ERRORS as e:
                logger.warning("cross-chain reconcile tx probe failed for %s on %s: %s", proposal_id, chain_id, e)
                continue
            if tx_now is not None and tx_now.get("status") == "confirmed":
                # #5252: a confirmed seal is terminal — the chain never
                # unseals — yet the apply-truth probe above already said
                # nothing executed. That pair means exactly one thing: the
                # chain declined the execution at apply (the handler's
                # silent early-return paths) while the validly-formed tx
                # sealed. The hash is as dead as a rejected one — drop the
                # record and send again, the same recovery shape as #5233,
                # safe because the chain-side v48 rung counts only
                # *applied* executions as duplicates, so the resend can
                # actually apply once its decline condition passes (the
                # realistic one is the ordering edge: the proposal had not
                # sealed in a strictly earlier block yet).
                logger.warning(
                    "cross-chain EXECUTE for proposal %s on %s sealed but the chain declined the execution at apply — nothing executed; sending again",
                    proposal_id,
                    chain_id,
                )
            elif tx_now is not None and tx_now.get("status") != "rejected":
                continue
            # #5233: ``status: rejected`` is the chain's terminal verdict —
            # the EXECUTE executed nothing and never will (a live resubmission
            # reads as pending instead, #2745), so the hash is as good as
            # nowhere. Treat it like the dropped shape: drop the record and
            # send again. A second send cannot execute twice — the chain
            # refuses a duplicate EXECUTE of the same proposal. Anything else
            # the node answers — pooled, statusless — is live or
            # unknown, and neither resends.
            if tx_now is not None and tx_now.get("status") == "rejected":
                logger.warning(
                    "cross-chain EXECUTE for proposal %s on %s reads rejected on the target chain — nothing executed; sending again",
                    proposal_id,
                    chain_id,
                )
        del executions[chain_id]
        reconciled = True
        logger.warning(
            "cross-chain EXECUTE for proposal %s on %s is nowhere — neither sealed nor pooled; sending again",
            proposal_id,
            chain_id,
        )
    return reconciled


@app.post(
    "/v1/governance/proposals/{proposal_id}/execute-cross-chain", dependencies=[Depends(require_governance_write_access)]
)
async def execute_cross_chain(
    proposal_id: str,
    svc: Annotated[GovernanceService, Depends(get_governance_service)],
    request: SignedCallRequest | None = None,
) -> dict[str, Any]:
    """Execute a proposal on all chains after approval (v0.7.4 §B2).

    Relays a client-signed GOVERNANCE_EXECUTE transaction per pending target
    chain via ``request.signed_txs`` (#3255). Each tx's payload must carry
    the ``execution_payload`` sealed at PROPOSE on that chain (v13 binding);
    chains without one fail locally rather than relaying a rejection.
    """
    from .config import settings

    proposal = await svc.get_proposal(proposal_id)
    if not proposal:
        return JSONResponse(status_code=404, content={"error": "Proposal not found"})  # type: ignore[return-value]
    # The executed tx claims executor = proposal.proposer_id — bind the
    # caller to that identity (#1178).
    caller = await _require_cross_chain_signature(_signed_call_body(request))
    _bind_actor(caller, {"proposer_id": proposal.proposer_id})
    # ProposalStatus has no 'passed' value — close_proposal writes 'succeeded'.
    if proposal.status not in ("succeeded", "executed"):
        return JSONResponse(  # type: ignore[return-value]
            status_code=400,
            content={"error": f"Proposal must be in 'succeeded' status to execute cross-chain (current: {proposal.status})"},
        )

    # #1645: the docstring promises the hub-chain timelock is honoured, but
    # this route used to skip _enforce_execution_timelock entirely and relay
    # EXECUTE txs the moment a proposal reached 'succeeded'. Enforce the same
    # fail-closed check execute_proposal applies (V23-18).
    try:
        await svc._enforce_execution_timelock(proposal)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})  # type: ignore[return-value]

    # Determine target chains from proposal metadata or default to hub chain.
    # #2875: bound the fan-out and skip chains a previous call already
    # executed — proposal_metadata.cross_chain_executions is the per-chain
    # record that makes repeat calls idempotent instead of re-relaying
    # EXECUTE txs forever.
    parameters = proposal.proposal_value if isinstance(proposal.proposal_value, dict) else {}
    raw_targets = parameters.get("target_chains", [settings.default_chain_id])
    target_chains = _cross_chain_targets(raw_targets)
    if target_chains is None:
        return JSONResponse(  # type: ignore[return-value]
            status_code=400,
            content={"error": f"target_chains must be a list of at most {_MAX_CROSS_CHAIN_TARGETS} chain ids"},
        )

    metadata = dict(proposal.proposal_metadata or {})
    executions = dict(metadata.get("cross_chain_executions") or {})

    # #5125: a record is a claim, the chain is the truth. Before deciding a
    # chain is done, reconcile every record against it — pre-fix the record
    # was written the moment the pool accepted the tx (with an always-empty
    # hash, because the node answers ``transaction_hash`` and the route read
    # ``tx_hash``), so a dropped or rejected EXECUTE stranded the chain
    # behind ``skipped_already_executed`` forever. The outcomes:
    #
    # - the sealed view says executed -> the record becomes executed — the
    #   chain's word, never the pool's;
    # - the recorded hash is still anywhere (pooled or durable) -> leave the
    #   record: a live EXECUTE is never double-sent;
    # - nothing anywhere (dropped, rejected, evicted) -> drop the record so
    #   the chain is pending again and the EXECUTE is sent again;
    # - probe failure -> keep the record: unknown never resends.
    #
    # Legacy pre-fix records carry no status and an empty hash: the sealed
    # probe still flips genuinely executed ones; the rest drop and resend —
    # safe because such a row is hours old, far beyond the mempool TTL, and
    # the chain itself refuses a duplicate EXECUTE as the last backstop.
    reconciled = await _reconcile_cross_chain_records(svc, proposal_id, executions)

    pending = [c for c in target_chains if c not in executions]

    executed_on: list[str] = []
    skipped: list[str] = [c for c in target_chains if c in executions]
    failed: list[str] = []
    tx_hashes: dict[str, str] = {c: executions[c].get("tx_hash", "") for c in skipped}
    signed_txs = request.signed_txs if request is not None else None
    signed_txs = signed_txs or {}

    for chain_id in pending:
        try:
            # #3255: same client-signed requirement as propagate — the EXECUTE
            # tx claims executor = proposal.proposer_id. The v13 binding also
            # needs the execution_payload sealed at PROPOSE on the target
            # chain; without it the node rejects the tx, so fail the chain
            # locally instead of relaying a guaranteed rejection.
            sealed = await svc._blockchain.get_sealed_governance_proposal(proposal_id, chain_id)
            sealed_payload = (sealed or {}).get("execution_payload")
            if not isinstance(sealed_payload, dict):
                raise ValueError(
                    f"no sealed execution_payload for proposal {proposal_id} on {chain_id} — "
                    "propagate the proposal to that chain first"
                )
            # #5194: the check this route ran compared the signed tx only
            # against the same sealed payload it had just read — circular, so
            # a chain carrying only a stranger's PROPOSE relayed the stranger's
            # payload with the honest proposer's signature. Compare against
            # the record — what voters approved. An empty record is not a
            # match: empty + non-empty diverges by definition; only
            # empty + empty passes.
            # #5240: either-match — the sealed truth is the RESOLVED shape
            # for every row resolution transforms (uncanonicalized records,
            # legacy pre-#5120 seals); raw equality made recovery inert by
            # construction. A stranger's content still matches neither shape.
            if not _execution_payload_matches_record(proposal, sealed_payload):
                raise ValueError(
                    f"the sealed execution_payload for proposal {proposal_id} on {chain_id} diverges "
                    "from the payload voters approved — either a re-proposal attack or a post-voting "
                    "amendment. Both require human review; a legitimate amendment deserves a fresh vote."
                )
            result = await _submit_signed_cross_chain_tx(
                svc,
                signed_txs.get(chain_id),
                "GOVERNANCE_EXECUTE",
                proposal.proposer_id,
                {"proposal_id": proposal_id, "executor": proposal.proposer_id, "chain_id": chain_id},
                {
                    "proposal_id": proposal_id,
                    "executor": proposal.proposer_id,
                    "chain_id": chain_id,
                    "execution_payload": sealed_payload,
                },
            )
            # #5125: the node answers ``transaction_hash`` — reading only
            # ``tx_hash`` stored an always-empty hash no probe could follow.
            # And pool acceptance is submission, not execution: the record
            # says so until the chain's sealed view flips it.
            tx_hash = result.get("transaction_hash") or result.get("tx_hash") or ""
            tx_hashes[chain_id] = tx_hash
            executed_on.append(chain_id)
            executions[chain_id] = {"tx_hash": tx_hash, "status": "submitted", "submitted_at": datetime.now(UTC).isoformat()}
            logger.info("Executed proposal %s on chain %s (tx=%s)", proposal_id, chain_id, tx_hash)
        except _CHAIN_SUBMIT_ERRORS as e:
            logger.error("Failed to execute proposal %s on chain %s: %s", proposal_id, chain_id, e)
            failed.append(chain_id)

    if executed_on or reconciled:
        metadata["cross_chain_executions"] = executions
        proposal.proposal_metadata = metadata
        await svc.session.commit()

    return {
        "proposal_id": proposal_id,
        "executed_on": executed_on,
        "skipped_already_executed": skipped,
        "failed": failed,
        "tx_hashes": tx_hashes,
        "hub_chain": settings.default_chain_id,
    }


@app.get("/metrics")
def metrics():
    """Prometheus metrics endpoint"""
    from fastapi.responses import PlainTextResponse
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    return PlainTextResponse(content=generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    import os

    import uvicorn

    # code default only; the effective bind is pinned per host in the systemd
    # unit. loopback like every other internal service (#1873) — the
    # api-gateway and local CLI are the only legitimate callers.
    host = os.getenv("GOVERNANCE_BIND_HOST", "127.0.0.1")
    port = int(os.getenv("GOVERNANCE_BIND_PORT", "8105"))

    uvicorn.run(app, host=host, port=port, log_level="critical", access_log=False, log_config=None)
