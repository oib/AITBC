from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlmodel import select

from aitbc.blockchain.mining_auth import (
    ACTION_MINING_MINERS,
    ACTION_MINING_START,
    ACTION_MINING_STATUS,
    ACTION_MINING_STOP,
    AUTH_FIELDS,
    ISSUED_AT_FIELD,
    ISSUED_AT_HEADER,
    NONCE_FIELD,
    NONCE_HEADER,
    SIGNATURE_FIELD,
    SIGNATURE_HEADER,
    mining_sign_data,
)
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.rate_limiting import rate_limit

from ..base_models import MinerRegistry
from ..chain_id import ChainIdNotConfigured, resolve_chain_id
from ..database import session_scope
from ..logger import get_logger
from .auth import get_authenticated_address, security
from .utils import check_signed_request_freshness, verify_request_signature

# TransactionRequest re-exported for backward compatibility
from .transactions import TransactionRequest, get_mempool as get_mempool_route  # noqa: F401

_logger = get_logger(__name__)


def _import_failed(module_name: str, error: Exception) -> None:
    """Log a failed optional import at ERROR level and optionally fail fast.

    Bug 10: Previously these failures were logged at WARNING level and silently
    degraded the affected endpoints to 503. They are now logged at ERROR so
    operators notice. Set ``STRICT_IMPORTS=true`` to make the node refuse to
    start when a core module is missing (recommended for production).
    """
    msg = "%s not available: %s — affected endpoints will return 503"
    if os.getenv("STRICT_IMPORTS", "false").lower() == "true":
        _logger.error(msg, module_name, error)
        raise RuntimeError(f"STRICT_IMPORTS is enabled: {module_name} import failed: {error}") from error
    _logger.error(msg, module_name, error)


router = APIRouter()

# Include sub-routers
try:
    from .routers.disputes import router as disputes_router

    router.include_router(disputes_router)
except ImportError as e:
    _import_failed("Disputes sub-router", e)

try:
    from .routers.contracts import router as contracts_router

    router.include_router(contracts_router)
except ImportError as e:
    _import_failed("Contracts sub-router", e)

try:
    from .routers.messaging import router as messaging_router

    router.include_router(messaging_router)
except ImportError as e:
    _import_failed("Messaging sub-router", e)

try:
    from .routers.islands import router as islands_router

    router.include_router(islands_router)
except ImportError as e:
    _import_failed("Islands sub-router", e)

try:
    from .routers.subscription import router as subscription_router

    router.include_router(subscription_router)
except ImportError as e:
    _import_failed("Subscription sub-router", e)

try:
    from .routers.core import router as core_router

    router.include_router(core_router)
except ImportError as e:
    _import_failed("Core sub-router", e)

try:
    from .routers.staking import router as staking_router

    router.include_router(staking_router)
except ImportError as e:
    _import_failed("Staking sub-router", e)

try:
    from .routers.liquidity import router as liquidity_router

    router.include_router(liquidity_router)
except ImportError as e:
    _import_failed("Liquidity sub-router", e)

try:
    from .routers.bond import router as bond_router

    router.include_router(bond_router)
except ImportError as e:
    _import_failed("Bond sub-router", e)

try:
    from .routers.consensus import router as consensus_router

    router.include_router(consensus_router)
except ImportError as e:
    _import_failed("Consensus sub-router", e)

try:
    from .routers.settlement import router as settlement_router

    router.include_router(settlement_router)
except ImportError as e:
    _import_failed("Settlement sub-router", e)

try:
    from .routers.agent_economy import router as agent_economy_router

    router.include_router(agent_economy_router)
except ImportError as e:
    _import_failed("Agent economy sub-router", e)

try:
    from .routers.bounty import router as bounty_router

    router.include_router(bounty_router)
except ImportError as e:
    _import_failed("Bounty sub-router", e)

try:
    from .routers.bridge import bridge_oracle_status_route, bridge_security_status_route, router as bridge_router

    router.include_router(bridge_router)
except ImportError as e:
    bridge_oracle_status_route = None  # type: ignore[assignment]
    bridge_security_status_route = None  # type: ignore[assignment]
    _import_failed("Bridge sub-router", e)

try:
    from .routers.bridge_ledger import router as bridge_ledger_router

    router.include_router(bridge_ledger_router)
except ImportError as e:
    _import_failed("Bridge ledger sub-router", e)

try:
    from .routers.mempool_requeue import router as mempool_requeue_router

    router.include_router(mempool_requeue_router)
except ImportError as e:
    _import_failed("Mempool requeue sub-router", e)


@router.get("/security-status", summary="Bridge security status (runbook alias)")
@rate_limit(rate=100, per=60)
def rpc_security_status_route(request: Request) -> dict[str, Any]:
    """Runbook probe alias for GET /bridge/security/status.

    Ops runbooks probe ``/rpc/security-status``; the canonical handler lives
    under the bridge sub-router. This thin alias keeps the runbook paths valid.
    """
    if bridge_security_status_route is None:
        raise HTTPException(status_code=503, detail="Bridge module not available")
    return bridge_security_status_route(request)  # type: ignore[no-any-return]


@router.get("/oracle-status", summary="Bridge oracle/verification status (runbook alias)")
@rate_limit(rate=100, per=60)
def rpc_oracle_status_route(request: Request) -> dict[str, Any]:
    """Runbook probe alias for GET /bridge/oracle/status."""
    if bridge_oracle_status_route is None:
        raise HTTPException(status_code=503, detail="Bridge module not available")
    return bridge_oracle_status_route(request)  # type: ignore[no-any-return]


try:
    from .routers.cross_chain import router as cross_chain_router

    router.include_router(cross_chain_router)
except ImportError as e:
    _import_failed("Cross-chain sub-router", e)

try:
    from .gpu_resources import *  # noqa: F403
except ImportError as e:
    _import_failed("GPU resources module", e)
try:
    from .ai_services import *  # noqa: F403
except ImportError as e:
    _import_failed("AI services module", e)
_last_import_time = 0
_import_lock = asyncio.Lock()


# #2211: the chain is PBFT/PoA — there is no proof-of-work mining, so these
# endpoints are admin bookkeeping stubs (no hashrate, blocks, or rewards).
# Miner state lives in the chain.db ``miner_registry`` table so every RPC
# worker agrees; it previously lived in a per-process function attribute and
# the read paths preferred the unrelated coordinator-api ``/v1/miners``
# AI-job registry, so start/stop/status/list could never agree.
_MINING_SIMULATED_NOTE = (
    "simulated bookkeeping only: this is a PBFT/PoA chain with no proof-of-work "
    "mining — no hashrate, blocks mined, or rewards are produced"
)


def _caller_owns_miner_row(row: MinerRegistry, caller_l: str) -> bool:
    """#2407/#2500: a registry row belongs to the caller when either the miner
    address or the authorizing wallet matches — the single ownership
    predicate shared by mining start and stop so the two cannot drift."""
    return str(row.miner_address).lower() == caller_l or str(row.authorized_by or "").lower() == caller_l


def _miner_public(row: MinerRegistry) -> dict[str, Any]:
    return {
        "address": row.miner_address,
        "threads": row.threads,
        "enabled": row.enabled,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "stopped_at": row.stopped_at.isoformat() if row.stopped_at else None,
        "authorized_by": row.authorized_by,
    }


def _registry_rows(chain_id: str) -> list[dict[str, Any]]:
    """All miner_registry rows for the chain, serialized inside the session."""
    with session_scope(chain_id) as session:
        rows = session.exec(select(MinerRegistry).where(MinerRegistry.chain_id == chain_id)).all()
        return [_miner_public(row) for row in rows]


def _claimed_mining_address(request: Request) -> str:
    """Parse ``X-Wallet-Address`` as a *claimed* identity — no trust decision.

    #4761: on the mining routes the header only names the address the caller
    # must prove key control of via ``signature``; it is never accepted on its
    # own here unless the legacy ``get_authenticated_address`` path runs (no
    # proof fields presented). Format validation matches
    ``get_authenticated_address`` so malformed claims still 401.
    """
    raw = request.headers.get("X-Wallet-Address")
    if not raw:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Provide X-Wallet-Address and a wallet signature over the request.",
        )
    try:
        address = canonical_address(raw)
    except (ValueError, TypeError, AttributeError):
        _logger.warning("Invalid wallet address format in X-Wallet-Address header: %s", raw)
        raise HTTPException(status_code=401, detail="Invalid wallet address format") from None
    if not address.startswith("0x") or len(address) != 42:
        _logger.warning("Invalid wallet address format in X-Wallet-Address header: %s", raw)
        raise HTTPException(status_code=401, detail="Invalid wallet address format")
    return address


def _mining_proof(request: Request, body: dict[str, Any] | None) -> tuple[Any, Any, Any]:
    """Extract ``(signature, issued_at, nonce)`` for a mining request.

    POST routes carry the proof as JSON body fields (dispute-write style);
    the GET routes carry it as headers since they have no body. Body wins
    when both are present. Header values are only accepted as strings so
    test doubles returning non-str mocks cannot fake a proof.
    """
    source = body if isinstance(body, dict) else {}
    signature = source.get(SIGNATURE_FIELD)
    issued_at = source.get(ISSUED_AT_FIELD)
    nonce = source.get(NONCE_FIELD)
    headers = request.headers
    if signature is None:
        candidate = headers.get(SIGNATURE_HEADER)
        signature = candidate if isinstance(candidate, str) else None
    if issued_at is None:
        candidate = headers.get(ISSUED_AT_HEADER)
        issued_at = candidate if isinstance(candidate, str) else None
    if nonce is None:
        candidate = headers.get(NONCE_HEADER)
        nonce = candidate if isinstance(candidate, str) else None
    return signature, issued_at, nonce


def _mining_caller_address(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    action: str,
    body: dict[str, Any] | None,
) -> str:
    """Authenticate a mining route call (#4761).

    A request presenting a wallet-signature proof (body fields on the
    POSTs, ``X-Wallet-Signature``/``X-Wallet-Issued-At``/``X-Wallet-Nonce``
    headers on the GETs) is verified against ``mining_sign_data`` — the
    claimed ``X-Wallet-Address``, the route action, the business payload
    (body minus the auth fields; ``{}`` for GETs), ``issued_at``/``nonce``
    freshness and the serving node's chain id — then the shared nonce
    replay guard runs. A request with no proof at all falls through to the
    legacy ``get_authenticated_address`` path so ``TRUST_X_WALLET_ADDRESS``
    dev nodes keep working; a partial or bad proof is rejected outright.
    """
    signature, issued_at, nonce = _mining_proof(request, body)
    if signature is None and issued_at is None and nonce is None:
        return get_authenticated_address(request, credentials)

    address = _claimed_mining_address(request)
    if not signature or not isinstance(signature, str):
        raise HTTPException(
            status_code=401,
            detail="Wallet signature required. Sign the request per aitbc.blockchain.mining_auth.",
        )
    if isinstance(issued_at, str):
        try:
            issued_at = int(issued_at)
        except ValueError:
            issued_at = 0
    elif not isinstance(issued_at, int) or isinstance(issued_at, bool):
        issued_at = 0
    if not isinstance(nonce, str):
        nonce = ""
    payload = {key: value for key, value in body.items() if key not in AUTH_FIELDS} if isinstance(body, dict) else {}
    try:
        local_chain_id = resolve_chain_id()
    except ChainIdNotConfigured:
        # Fail closed: with no configured chain this node cannot prove the
        # request targets it (#3073 domain separation).
        _logger.error("Rejected mining request %s: node has no chain id configured", action)
        raise HTTPException(status_code=503, detail="Node has no chain id configured") from None
    sign_data = mining_sign_data(
        action=action,
        address=address,
        payload=payload,
        issued_at=issued_at,
        nonce=nonce,
        chain_id=local_chain_id,
    )
    if not verify_request_signature(address, signature, sign_data):
        _logger.warning("Rejected mining request %s: invalid wallet signature for %s", action, address)
        raise HTTPException(status_code=403, detail="Invalid wallet signature")
    check_signed_request_freshness(sign_data, nonce_key=f"mining:{action}:{address.lower()}:{nonce}")
    return address


@router.post("/mining/start", summary="Start mining")
@rate_limit(rate=10, per=60)
def start_mining_route(
    request: Request,
    mining_data: dict,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
) -> dict[str, Any]:
    """Record a miner as started (requires admin authentication).

    Bookkeeping stub only — PBFT/PoA has no proof-of-work mining (#2211).
    """
    # Bug 9: Add admin authentication to mining endpoints
    admin_address = _mining_caller_address(request, credentials, action=ACTION_MINING_START, body=mining_data)
    miner_address = mining_data.get("miner_address")
    threads = mining_data.get("threads", 1)
    if not miner_address or not isinstance(miner_address, str):
        raise HTTPException(status_code=400, detail="miner_address is required")
    if not isinstance(threads, int) or isinstance(threads, bool) or threads < 1:
        raise HTTPException(status_code=400, detail="threads must be a positive integer")

    chain_id = resolve_chain_id()
    caller_l = admin_address.lower()
    with session_scope(chain_id) as session:
        row = session.exec(
            select(MinerRegistry).where(
                MinerRegistry.chain_id == chain_id,
                MinerRegistry.miner_address == miner_address,
            )
        ).first()
        now = datetime.now(UTC)
        if row is None:
            # #2500: registration is self-service only — a caller may not
            # create a row naming an address it does not control.
            if miner_address.lower() != caller_l:
                raise HTTPException(
                    status_code=403,
                    detail="miner_address must be the authenticated wallet",
                )
            session.add(
                MinerRegistry(
                    chain_id=chain_id,
                    miner_address=miner_address,
                    threads=threads,
                    enabled=True,
                    authorized_by=admin_address,
                    started_at=now,
                )
            )
        else:
            # #2500: same ownership predicate as /mining/stop — start must
            # not let one operator re-enable, re-thread or retitle another
            # wallet's row, and must not rewrite authorized_by (that would
            # hand the new controller the stop route's scope check too).
            if not _caller_owns_miner_row(row, caller_l):
                raise HTTPException(
                    status_code=403,
                    detail=f"miner '{miner_address}' is not registered to the authenticated wallet",
                )
            row.threads = threads
            row.enabled = True
            row.started_at = now
            row.stopped_at = None
        session.commit()
    return {
        "status": "started",
        "miner_address": miner_address,
        "threads": threads,
        "simulated": True,
        "note": _MINING_SIMULATED_NOTE,
        "message": "Mining started successfully",
    }


@router.post("/mining/stop", summary="Stop mining")
@rate_limit(rate=10, per=60)
def stop_mining_route(
    request: Request,
    mining_data: dict | None = None,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
) -> dict[str, Any]:
    """Disable the caller's recorded miners (requires admin authentication).

    Scoped to rows the caller controls — ``miner_address`` or
    ``authorized_by`` equal to the authenticated wallet — so one operator
    cannot disable or rewrite the history of another's miner rows (#2407).
    An optional ``miner_address`` in the body narrows the stop to that
    address; it must be one of the caller's rows. Already-disabled rows are
    left untouched (``stopped_at`` is not rewritten).

    Bookkeeping stub only — PBFT/PoA has no proof-of-work mining (#2211).
    """
    # Bug 9: Add admin authentication to mining endpoints
    caller = _mining_caller_address(request, credentials, action=ACTION_MINING_STOP, body=mining_data)
    caller_l = caller.lower()
    requested = (mining_data or {}).get("miner_address")
    if requested is not None and (not isinstance(requested, str) or not requested):
        raise HTTPException(status_code=400, detail="miner_address must be a non-empty string")

    chain_id = resolve_chain_id()
    with session_scope(chain_id) as session:
        rows = session.exec(select(MinerRegistry).where(MinerRegistry.chain_id == chain_id)).all()
        mine = [row for row in rows if _caller_owns_miner_row(row, caller_l)]
        if requested is not None:
            mine = [row for row in mine if str(row.miner_address).lower() == requested.lower()]
            if not mine:
                raise HTTPException(
                    status_code=403,
                    detail=f"miner '{requested}' is not registered to the authenticated wallet",
                )
        if not mine:
            raise HTTPException(
                status_code=404,
                detail=f"no miner registered for the authenticated wallet{f' ({requested})' if requested else ''}",
            )
        now = datetime.now(UTC)
        stopped: list[str] = []
        for row in mine:
            if row.enabled:
                row.enabled = False
                row.stopped_at = now
                stopped.append(str(row.miner_address))
        session.commit()
    return {
        "status": "stopped",
        "miner_addresses": stopped,
        "stopped_count": len(stopped),
        "already_stopped": len(mine) - len(stopped),
        "simulated": True,
        "note": _MINING_SIMULATED_NOTE,
        "message": "Mining stopped successfully",
    }


@router.get("/mining/status", summary="Get mining status")
@rate_limit(rate=100, per=60)
def get_mining_status_route(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
) -> dict[str, Any]:
    """Get current mining bookkeeping status (requires admin authentication).

    Reads the shared chain.db ``miner_registry`` table so every RPC worker
    agrees (#2211). Bookkeeping stub only — PBFT/PoA has no PoW mining.
    """
    # Bug 9: Add admin authentication to mining endpoints
    _mining_caller_address(request, credentials, action=ACTION_MINING_STATUS, body=None)

    miners = _registry_rows(resolve_chain_id())
    active_miners = [m for m in miners if m["enabled"]]
    return {
        "status": "mining" if active_miners else "idle",
        "miners": miners,
        "active_count": len(active_miners),
        "source": "chain.db",
        "simulated": True,
        "note": _MINING_SIMULATED_NOTE,
    }


@router.get("/mining/miners", summary="List active miners")
@rate_limit(rate=100, per=60)
def list_miners_route(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
) -> dict[str, Any]:
    """List recorded miners (requires admin authentication).

    Reads the shared chain.db ``miner_registry`` table so every RPC worker
    agrees (#2211). Bookkeeping stub only — PBFT/PoA has no PoW mining.
    """
    # Bug 9: Add admin authentication to mining endpoints (this endpoint was previously unauthenticated)
    _mining_caller_address(request, credentials, action=ACTION_MINING_MINERS, body=None)

    miners = _registry_rows(resolve_chain_id())
    return {
        "miners": miners,
        "count": len(miners),
        "source": "chain.db",
        "simulated": True,
        "note": _MINING_SIMULATED_NOTE,
    }


@router.get("/pending", summary="Get pending transactions")
@rate_limit(rate=100, per=60)
def get_pending_transactions_route(
    request: Request, chain_id: str | None = None, limit: int = 100, sender: str | None = None
) -> dict[str, Any]:
    """Get pending transactions from mempool (alias for /mempool)"""
    # #2633: delegate to the /mempool handler so the alias gets the same
    # limit clamp, chain_id defaulting, and sealed-tx eviction — it used to
    # call the raw mempool and skip all three.
    return cast("dict[str, Any]", get_mempool_route(request, chain_id=chain_id, limit=limit, sender=sender))
