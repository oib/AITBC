from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from aitbc.aitbc_logging import get_logger
from aitbc.health_checks import HealthStatus, create_basic_health_check
from aitbc.rate_limiting import rate_limit

from .. import state
from ..services.agent_auth import AgentPrincipal, optional_agent
from ..version import service_version

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
try:
    from redis.exceptions import RedisError as _RedisError

    # #3454: redis-py raises RedisError (not OSError) on connection/timeout —
    # without it a dead Redis escaped the probe as a generic 500.
    # asyncio.TimeoutError needs no entry: it is TimeoutError, an OSError.
    _OPS_ERRORS += (_RedisError,)
except ImportError:
    pass
router = APIRouter()

# Resolves the caller's principal if credentials are present, ``None``
# otherwise — anonymous callers get a status-only response.
OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]

# Build a health checker with basic system checks (memory, disk)
_health_checker = create_basic_health_check("agent-coordinator")


# Health check endpoint — HEAD registered too (FastAPI does not auto-add it)
# so uptime monitors can probe without a body; kept out of the OpenAPI schema.
@router.head("/health", include_in_schema=False)
@router.get("/health")
@rate_limit(rate=1000, per=60)
async def health_check(request: Request, response: Response, principal: OptionalAgent) -> dict[str, Any]:
    """Health check endpoint.

    Anonymous callers get ``{status, service, timestamp}`` only — version,
    memory and disk detail go only to a resolved principal (any mode:
    the credential merely has to resolve, not satisfy a scope).

    Redis carries the agent registry: every register/unregister/identity
    mutator persists through it, so a dead Redis breaks the service's core
    writes while the process stays up. The probe goes through the live
    registry client; an app built without the lifespan (tests) has no
    client and the check is skipped. An unhealthy result answers 503 —
    uptime monitors key on the status code, not the body.
    """
    result = _health_checker.get_health_dict()
    # Preserve the version field expected by callers
    result["version"] = service_version()

    await _apply_dependency_details(result)

    if result.get("status") == HealthStatus.UNHEALTHY:
        response.status_code = 503

    if principal is None:
        return {
            "service": result.get("service"),
            "status": result.get("status"),
            "timestamp": result.get("timestamp"),
        }
    return result


async def _apply_dependency_details(result: dict[str, Any]) -> None:
    """Fold live dependency state into ``result['details']``.

    Redis down flips the whole check unhealthy (it carries the agent
    registry). A degraded consensus store is surfaced as a detail only —
    persistence loss must not 503 the service (#3463).
    """
    if not await _registry_redis_ok():
        logger.warning("Health check: agent registry Redis ping failed")
        result["status"] = HealthStatus.UNHEALTHY
        result["message"] = "Unhealthy: redis"
        details = dict(result.get("details") or {})
        details["redis"] = {
            "status": HealthStatus.UNHEALTHY.value,
            "message": "Redis ping failed",
            "details": None,
        }
        result["details"] = details
    consensus_detail = _consensus_store_detail()
    if consensus_detail is not None:
        details = dict(result.get("details") or {})
        details["consensus_store"] = consensus_detail
        result["details"] = details


def _consensus_store_detail() -> dict[str, Any] | None:
    """#3463: report a degraded consensus store, else ``None``.

    ``None`` covers both the healthy case and store-less instances (tests
    build ``DistributedConsensus()`` with no store — nothing to report).
    """
    try:
        from ..consensus.distributed_consensus import distributed_consensus
    except _OPS_ERRORS:
        return None
    if not distributed_consensus.persistence_degraded:
        return None
    return {
        "status": "degraded",
        "message": "consensus persistence hydrate failed — state is in-memory only until retry succeeds",
    }


def _registry_redis_client() -> Any:
    """The live registry Redis client, or None when the app has no lifespan."""
    registry = state.agent_registry
    return getattr(registry, "redis_client", None) if registry is not None else None


async def _registry_redis_ok() -> bool:
    """Ping the registry Redis; True when there is no client to probe.

    An app built without the lifespan (tests) has no client and the check
    is skipped — same convention as the overall ``/health`` probe.
    """
    redis_client = _registry_redis_client()
    if redis_client is None:
        return True
    try:
        await redis_client.ping()
    except _OPS_ERRORS:
        return False
    return True


# Liveness/readiness split (HUB2-HEALTH-2, #3127): process liveness, the
# ability to serve requests, and overall health are different signals. A
# single ``/health`` that folds dependency state into one status cannot
# tell a wedged dependency apart from a dead process — orchestrators need
# ``/health/live`` to stay 200 while ``/health/ready`` degrades, or they
# restart-loop a service that is merely waiting on Redis. Both probes are
# anonymous and expose operational state only — no version, memory, disk
# or host detail (review §7: public diagnostics stay minimal).
@router.head("/health/live", include_in_schema=False)
@router.get("/health/live")
@rate_limit(rate=1000, per=60)
def liveness(request: Request) -> dict[str, Any]:
    """Process is alive — no dependency probes."""
    return {
        "service": "agent-coordinator",
        "status": "alive",
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.head("/health/ready", include_in_schema=False)
@router.get("/health/ready")
@rate_limit(rate=1000, per=60)
async def readiness(request: Request) -> Response:
    """Service can handle requests — the registry Redis must answer.

    Redis carries the agent registry: every register/unregister/identity
    mutator persists through it, so a dead Redis breaks the service's core
    writes while the process stays up. 503 tells the orchestrator to stop
    routing traffic; ``/health/live`` stays 200 so the pod is not killed
    for a dependency outage.
    """
    if await _registry_redis_ok():
        return JSONResponse(
            status_code=200,
            content={
                "service": "agent-coordinator",
                "status": "ready",
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )
    return JSONResponse(status_code=503, content={"service": "agent-coordinator", "status": "not ready"})


# Root endpoint
@router.get("/")
@rate_limit(rate=1000, per=60)
def root(request: Request) -> dict[str, Any]:
    """Root endpoint with service information.

    #3469: the endpoint list is generated from the live app's GET routes —
    the old hand-written list advertised prefix-less paths that 404'd
    (``/messages/send`` does not exist; the real surface is
    ``/api/v1/agent/messages/*`` and ``/v1/*``) and drifted every time a
    router was added.
    """
    paths = sorted(
        {
            route.path
            for route in request.app.routes
            if "GET" in getattr(route, "methods", set()) and not route.path.startswith(("/docs", "/openapi.json", "/redoc"))
        }
    )
    return {
        "service": "AITBC Agent Coordinator",
        "description": "Advanced multi-agent coordination and management system",
        "version": service_version(),
        "endpoints": paths,
    }
