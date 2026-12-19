"""Agent SDK commands for AITBC CLI - Basic agent management using the Agent SDK"""

import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Any, cast

try:
    from aitbc_agent import Agent, AITBCAgent, ComputeConsumer, ComputeProvider
    from aitbc_agent.agent import AgentCapabilities  # noqa: F401
except ImportError:
    # Fallback if Agent SDK is not installed
    Agent = None
    ComputeProvider = None
    ComputeConsumer = None
    AITBCAgent = None

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import AITBCError
from aitbc.utils.validation import validate_address

from ..config import get_config
from ..utils.wallet_secret import wallet_password_options
from ..utils import info, output, resolve_output_format, success
from ..utils.agent_signing import (
    agent_verify_signature_fields,
    identity_attestation_fields,
    load_signing_wallet,
    read_signing_options,
    signed_read_headers,
    signed_request_headers,
)
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient, NetworkError, auth_client_kwargs, auth_headers, get_logger

logger = get_logger(__name__)

# Expected failure surface for the agent config/SDK/HTTP helpers below:
# filesystem + JSON decode (OSError/ValueError cover requests' IOError-based
# RequestException too), data-shape errors, SDK/runtime failures, and both
# error hierarchies (CLIError, aitbc_errors.AITBCError). RuntimeError covers
# generic runtime failures; abort() raises CLIError (already listed),
# preserving the previous re-abort behaviour. Genuine
# BaseExceptions (KeyboardInterrupt, SystemExit, asyncio.CancelledError)
# still propagate (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    CLIError,
    AITBCError,
)


def get_agent_config_dir() -> Path:
    """Get the agent configuration directory"""
    config_dir = Path.home() / ".aitbc" / "agents"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir


# --- Coordinator URL resolution -------------------------------------------------
#
# Every command here talks to one service, the agent-coordinator, but it is
# reachable under two path shapes and that has to stay. The hub's nginx mounts
# it twice on purpose:
#
#     location /agent/v1/            -> proxy_pass .../v1/
#     location /agent/api/v1/agent/  -> proxy_pass .../api/v1/agent/
#
# so `/v1/...` carries agents, jobs, tasks and swarm while `/api/v1/agent/...`
# carries messages and workflows. Both are live; neither prefix can be dropped.
# What the configured base must NOT do is anticipate either one --
# `agent_coordinator_url` is `https://<hub>/agent`, the mount point, and each
# call site appends its own shape. Reducing it to an origin breaks both.
#
# These two helpers are the only place that knows any of this. The `/v1` surface
# is reached as an AITBCHTTPClient base plus a "/v1/..." endpoint; the
# `/api/v1/agent` surface goes through `requests`, so it needs a built URL. No
# call site concatenates a prefix itself.

_LOCAL_COORDINATOR_URL = "http://localhost:8107"


def resolve_coordinator_url(coordinator_url: str | None = None) -> str:
    """Return the coordinator base: explicit option, then config, then localhost.

    The localhost fallback is last, not first. Seven commands used to carry it
    as a click default, which silently won over the configured hub URL and made
    them unusable anywhere the coordinator is not running locally -- which is
    every host but the hub.
    """
    if coordinator_url:
        return coordinator_url.rstrip("/")
    config = get_config()
    configured = getattr(config, "agent_coordinator_url", None)
    if configured:
        return str(configured).rstrip("/")
    return _LOCAL_COORDINATOR_URL


def coordinator_agent_api_url(path: str, coordinator_url: str | None = None) -> str:
    """Build a URL on the coordinator's ``/api/v1/agent`` surface (messages, workflows)."""
    return f"{resolve_coordinator_url(coordinator_url)}/api/v1/agent/{path.lstrip('/')}"


def _workflow_auth_headers(ctx: Any) -> dict[str, str]:
    """Credential headers for the workflow API — ``--api-key``/stored JWT/config key.

    Workflow routes require ``X-Api-Key``/Bearer since #1853; send the best
    available credential via the shared resolver (#1880).
    """
    explicit = ctx.obj.get("api_key") if ctx and ctx.obj else None
    return auth_headers(explicit, get_config().api_key)


#: 401 hint for the workflow routes (#2405): they gate on the shared
#: coordinator API key (``X-API-Key``), not on agent wallet signing.
_WORKFLOW_AUTH_HINT = (
    "Workflow routes require the shared coordinator API key — pass it via "
    "--api-key (or configure api_key / store it with `aitbc auth login`); "
    "agent wallet signing does not apply here."
)


def create_agent(name: str, agent_type: str, capabilities: dict, coordinator_url: str | None = None) -> dict:
    """Create a new agent using the Agent SDK"""
    if Agent is None:
        return {"error": "Agent SDK not available. Install from packages/py/aitbc-agent-sdk"}

    try:
        if agent_type == "provider":
            agent = ComputeProvider.create_provider(
                name=name, capabilities=capabilities, pricing_model={"base_rate": "50.0", "currency": "AITBC"}
            )
        elif agent_type == "consumer":
            agent = ComputeConsumer.create(name=name, agent_type="consumer", capabilities=capabilities)
        else:
            agent = Agent.create(name=name, agent_type=agent_type, capabilities=capabilities)

        if coordinator_url:
            agent.coordinator_url = coordinator_url

        # Save agent configuration
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{name}.json"

        agent_config = {
            "agent_id": agent.identity.id,
            "name": agent.identity.name,
            "address": agent.identity.address,
            "agent_type": agent_type,
            "capabilities": capabilities,
            "coordinator_url": resolve_coordinator_url(coordinator_url),
        }

        with open(config_file, "w") as f:
            json.dump(agent_config, f, indent=2)

        return {
            "success": True,
            "agent_id": agent.identity.id,
            "name": agent.identity.name,
            "address": agent.identity.address,
            "agent_type": agent_type,
            "capabilities": capabilities,
            "config_file": str(config_file),
        }
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


_AGENT_TYPE_MAP = {
    "provider": "worker",
    "consumer": "coordinator",
    "general": "coordinator",
}


def _map_agent_type(agent_type: str) -> str:
    """Map user-facing agent types to agent-coordinator internal types."""
    return _AGENT_TYPE_MAP.get(agent_type, agent_type)


def _load_agent_config(agent_ref: str) -> dict[str, Any] | None:
    """Find and parse the stored config for ``agent_ref``; None when absent.

    ``agent_ref`` resolves against the internal ``agent_id``, the agent
    ``name``, or the config filename stem — ``agent list`` shows the name and
    file, not the opaque id, so users naturally pass those (#2223). An exact
    ``agent_id`` match wins; a name/file that matches several different configs
    is ambiguous and raises ValueError.
    """
    config_dir = get_agent_config_dir()
    id_matches: list[dict[str, Any]] = []
    name_matches: list[dict[str, Any]] = []
    for f in sorted(config_dir.glob("*.json")):
        try:
            with open(f) as fp:
                data = json.load(fp)
        except _OPS_ERRORS:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("agent_id") == agent_ref:
            id_matches.append(data)
        elif data.get("name") == agent_ref or f.stem == agent_ref:
            name_matches.append(data)
    if len(id_matches) == 1:
        return id_matches[0]
    if len(id_matches) > 1:
        raise ValueError(f"Agent id {agent_ref!r} matches multiple local agent configs")
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        raise ValueError(
            f"Agent name/file {agent_ref!r} matches multiple local agent configs — "
            "pass the agent_id shown by `aitbc agent list`"
        )
    return None


def _capability_values(capabilities: dict[str, Any]) -> list[str]:
    capability_list: list[str] = []
    for _k, v in capabilities.items():
        if v is None:
            continue
        if isinstance(v, list):
            for item in v:
                capability_list.append(str(item))
        else:
            capability_list.append(str(v))
    return capability_list


def _build_register_request(agent_id: str, agent_data: dict[str, Any]) -> dict[str, Any]:
    capabilities = agent_data.get("capabilities") or {}
    return {
        "agent_id": agent_id,
        "agent_type": _map_agent_type(agent_data.get("agent_type", "general")),
        "capabilities": _capability_values(capabilities),
        "services": [],
        "endpoints": {},
        "metadata": {
            "name": agent_data.get("name", agent_id),
            "original_agent_type": agent_data.get("agent_type", "general"),
        },
        "chain_id": agent_data.get("chain_id") or get_config().chain_id,
    }


def _discover_body(
    capability: str | None,
    agent_type: str | None,
    min_health: float,
    limit: int,
) -> dict[str, Any]:
    body: dict[str, Any] = {"query": {}}
    if capability:
        body["query"]["capabilities"] = [capability]
    if agent_type:
        body["query"]["agent_type"] = _map_agent_type(agent_type)
    if min_health > 0:
        body["query"]["min_health_score"] = min_health
    if limit:
        body["query"]["limit"] = limit
    return body


def _discover_remote_agents(
    ctx,
    coordinator_url: str,
    capability: str | None,
    agent_type: str | None,
    min_health: float,
    limit: int,
    signing: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """POST /v1/agents/discover and return the raw result.

    ``signing`` is ``(agent_id, private_key)`` — #3425 binds the signature to
    this exact method/path/body, so headers are minted here where the
    payload is known rather than reused across requests.
    """
    body = _discover_body(capability, agent_type, min_health, limit)
    headers = (
        signed_request_headers(
            signing[0],
            signing[1],
            method="POST",
            path="/v1/agents/discover",
            body=json.dumps(body, allow_nan=False),
        )
        if signing
        else None
    )
    explicit = ctx.obj.get("api_key") if ctx.obj else None
    client = AITBCHTTPClient(base_url=coordinator_url, timeout=10, **auth_client_kwargs(explicit, get_config().api_key))
    return client.post("/v1/agents/discover", json=body, headers=headers)


async def register_agent(
    agent_id: str,
    coordinator_url: str | None = None,
    signing: tuple[str, str] | None = None,
    api_key: str | None = None,
) -> dict:
    """Register an agent with the coordinator.

    ``signing`` is ``(wallet_address, private_key)``; when given, the request
    carries the identity attestation the coordinator requires in enforce mode
    (nonce + proof binding the agent to the wallet). ``api_key`` is the
    explicit ``--api-key`` value; the stored ``auth login`` credential and the
    configured key are resolved by ``auth_client_kwargs`` (#2209 — the
    register POST was the one coordinator call that sent no credential, so it
    401'd against any auth-enforcing coordinator)."""
    coordinator_url = resolve_coordinator_url(coordinator_url)

    try:
        try:
            agent_data = _load_agent_config(agent_id)
        except ValueError as e:
            # Ambiguous local configs are a user error, not a fault — return it
            # without the exc_info traceback the generic handler would log.
            return {"error": str(e)}
        if agent_data is None:
            return {
                "error": (
                    f"Agent configuration not found for id, name, or file: {agent_id} — "
                    "run `aitbc agent list` to see local agents"
                )
            }

        # The caller may have passed the name or config filename; the registry
        # id is the config's internal agent_id (#2223).
        resolved_id = str(agent_data.get("agent_id") or agent_id)
        request_body = _build_register_request(resolved_id, agent_data)

        client = AITBCHTTPClient(
            base_url=coordinator_url,
            timeout=10,
            **auth_client_kwargs(api_key, get_config().api_key),
        )
        if signing is not None:
            identity_address, private_key = signing
            chain_id = request_body.get("chain_id")
            request_body.update(
                identity_attestation_fields(
                    client,
                    resolved_id,
                    identity_address,
                    str(chain_id) if chain_id is not None else None,
                    private_key,
                )
            )
        resp = client.post("/v1/agents/register", json=request_body)
        result = resp.json() if hasattr(resp, "json") else resp
        result["coordinator_url"] = coordinator_url
        return {
            "success": True,
            "agent_id": resolved_id,
            "registered": True,
            "coordinator_url": coordinator_url,
            "message": result.get("message", "Agent registered successfully"),
        }
    except NetworkError as e:
        logger.warning("Agent SDK registration failed: %s", e)
        return {"error": _coordinator_request_error(e, coordinator_url)}
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


def get_agent_capabilities() -> dict[str, Any]:
    """Get auto-detected system capabilities for creating a provider"""
    if ComputeProvider is None:
        return {"error": "Agent SDK not available"}

    try:
        return ComputeProvider.assess_capabilities()  # type: ignore[no-any-return]
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


def list_local_agents(agent_dir: Path | None = None) -> list[dict[str, Any]]:
    """List locally stored agent configurations"""
    if agent_dir is None:
        agent_dir = get_agent_config_dir()

    agents: list[dict[str, Any]] = []
    if agent_dir.exists():
        for agent_file in agent_dir.glob("*.json"):
            try:
                with open(agent_file) as f:
                    agent_data = json.load(f)
                agents.append({"name": agent_file.stem, "file": str(agent_file), **agent_data})
            except _OPS_ERRORS:
                logger.debug("Failed to load agent config %s", agent_file, exc_info=True)
                pass

    return agents


def _resolve_agent_id(ctx, agent_id: str | None) -> str:
    """Resolve an agent_id, defaulting to the single local agent if not provided."""
    if agent_id:
        return agent_id
    agents = list_local_agents()
    if not agents:
        abort(ctx, "No local agents found. Create one with `aitbc agent create <name>`.")
    if len(agents) == 1:
        resolved = cast(str, agents[0].get("agent_id"))
        if not resolved:
            abort(ctx, "Local agent has no agent_id")
        info(f"Using local agent {resolved}")
        return resolved
    agent_list = []
    for a in agents:
        name = a.get("name", a.get("agent_id", "unknown"))
        aid = a.get("agent_id", "no-id")
        agent_list.append(f"{name} ({aid})")
    abort(ctx, "Multiple local agents found; use --agent-id. Agents: " + ", ".join(agent_list))
    return ""


def _http_status_code(exc: BaseException) -> int | None:
    """First HTTP status found on ``exc`` or its cause/context chain, else None.

    ``AITBCHTTPClient`` wraps ``requests`` errors in ``aitbc.exceptions.
    NetworkError``; the status lives on the wrapped ``response`` (#2209).
    """
    seen: BaseException | None = exc
    while seen is not None:
        status = getattr(getattr(seen, "response", None), "status_code", None)
        if status is not None:
            return int(status)
        seen = seen.__cause__ or seen.__context__
    return None


def _coordinator_unreachable_hint(coordinator_url: str) -> str:
    """Shared tail for 'nothing answered' coordinator errors (#2209)."""
    return (
        "The service may be down, or the URL may not expose the agent surface — "
        "agent-coordinator binds loopback (127.0.0.1:8107) on hub deployments and "
        "is only reachable remotely through the nginx /agent mount "
        "(agent_coordinator_url / HUB_AGENT_URL)."
    )


def _coordinator_request_error(
    e: Exception,
    coordinator_url: str,
    credential_hint: str | None = None,
) -> str:
    """Honest error text for a failed agent-coordinator request (#2209).

    Distinguishes 'nothing answered' (connection refused/timeout/DNS — the
    service may genuinely be down or the mount may not exist) from 'something
    answered with an HTTP status' — a 401/403 means auth or a wrong mount
    (e.g. ``/c`` is the coordinator-api, not the agent-coordinator), not a
    stopped service. ``credential_hint`` (#2405) names the credential the
    failing route actually accepts when the generic ``--api-key`` advice does
    not apply (signed ``X-Agent-*`` reads, the workflow API key).
    """
    status = _http_status_code(e)
    if status is None:
        return (
            f"Cannot reach the agent coordinator at {coordinator_url}: {e}. {_coordinator_unreachable_hint(coordinator_url)}"
        )
    if status in (401, 403):
        message = (
            f"Agent coordinator at {coordinator_url} rejected the request "
            f"(HTTP {status}): {e}. Check the credential (--api-key / "
            "`aitbc auth login`) and that the URL mounts the agent surface — "
            "/c is the coordinator-api mount, not the agent-coordinator "
            "(use the /agent mount or a direct :8107 URL)."
        )
        if credential_hint:
            message += f" {credential_hint}"
        return message
    return f"Agent coordinator at {coordinator_url} returned HTTP {status}: {e}"


def _check_agent_coordinator(
    coordinator_url: str | None,
    ctx: Any | None = None,
    headers: dict[str, str] | None = None,
) -> bool:
    """Probe the agent coordinator. If it is not reachable, print a helpful message and exit cleanly.

    ``headers`` carries the caller's signed ``X-Agent-*`` read headers (#2405):
    ``GET /v1/tasks/status`` resolves any valid principal, so on an
    auth-enforcing coordinator an unsigned probe 401s before the real signed
    request is ever attempted. Pass ``None`` to keep probing unsigned.
    """
    base_url = resolve_coordinator_url(coordinator_url)
    config = get_config()
    # True when the URL is the bare localhost fallback — nothing configured it
    # (no --coordinator-url, no agent_coordinator_url, no HUB_AGENT_URL). On
    # customer/follower nodes the agent-coordinator is not deployed locally at
    # all, so "start the service" is the wrong advice there (#2223).
    local_default = base_url == _LOCAL_COORDINATOR_URL and not str(getattr(config, "agent_coordinator_url", "") or "")
    try:
        # Not "/health": the coordinator serves it, but nginx mounts nothing at
        # /agent/health, so probing it reported every remote coordinator as down.
        # /v1/tasks/status is a cheap GET that exists on both the proxied mount
        # and a direct localhost coordinator.
        explicit = ctx.obj.get("api_key") if ctx is not None and ctx.obj else None
        client = AITBCHTTPClient(
            base_url=base_url,
            timeout=2,
            **auth_client_kwargs(explicit, config.api_key),
        )
        client.get("/v1/tasks/status", headers=headers)
        return True
    except _OPS_ERRORS as e:
        status = _http_status_code(e)
        if status in (401, 403):
            message = (
                f"Agent coordinator at {base_url} answered but rejected the probe "
                f"(HTTP {status}) — check the credential (--api-key / "
                "`aitbc auth login`, or signed reads via --wallet/--signing-agent-id) "
                "and that the URL mounts the agent surface (/agent, not /c)."
            )
        elif status is not None:
            message = f"Agent coordinator at {base_url} returned HTTP {status}: {e}"
        elif local_default:
            message = (
                f"Cannot reach the agent coordinator: no URL is configured, so the "
                f"command defaulted to {_LOCAL_COORDINATOR_URL} and nothing answered "
                f"({e}). The agent-coordinator is a hub-side service — customer and "
                "follower nodes do not run it locally. Point the CLI at the hub: "
                "set agent_coordinator_url in ~/.aitbc.yaml, export "
                "HUB_AGENT_URL/HUB_DISCOVERY_URL, or pass --coordinator-url with "
                "the hub's /agent mount. On a hub host itself, start it with "
                "`sudo systemctl start aitbc-agent-coordinator`."
            )
        else:
            message = (
                f"Cannot reach the agent coordinator at {base_url}: {e}. "
                "Start it locally with `sudo systemctl start aitbc-agent-coordinator`, "
                f"or point --coordinator-url at a reachable mount. {_coordinator_unreachable_hint(base_url)}"
            )
        if ctx is not None:
            abort(ctx, message, from_exception=e)
        info(message)
        return False


def get_agent_status(
    agent_id: str,
    coordinator_url: str | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    """Get status information for an agent, preferring the coordinator.

    ``headers`` carries the ``X-Agent-*`` signed read headers when the caller
    configured a signing wallet (#2342) — ``GET /v1/agents/{id}`` requires an
    authenticated principal (#2212), so an unsigned request 401s/403s.
    """
    coordinator_url = resolve_coordinator_url(coordinator_url)
    try:
        client = AITBCHTTPClient(
            base_url=coordinator_url,
            timeout=5,
            **auth_client_kwargs(None, get_config().api_key),
        )
        data = client.get(f"/v1/agents/{agent_id}", headers=headers) or {}
        # GET /v1/agents/{id} answers {"status":"success","agent":{...AgentInfo...}}
        # — the agent record is nested inside the envelope (#2405). Reading the
        # top level surfaced the envelope's "success" as the agent state and
        # reported every registered agent as unregistered. Tolerate a flat
        # record shape too.
        agent = data.get("agent")
        if not isinstance(agent, dict) or not agent:
            agent = data if data.get("agent_id") else {}
        return {
            "agent_id": agent.get("agent_id") or agent_id,
            "status": agent.get("status", agent.get("state", "unknown")),
            # A returned agent record means the coordinator knows the agent;
            # absence is the 404 path below, which already reports unregistered.
            "registered": bool(agent),
            # AgentInfo carries health_score, not reputation_score — keep
            # reputation honest at 0.0 and surface health separately.
            "reputation_score": agent.get("reputation_score", 0.0),
            "health_score": agent.get("health_score"),
            "last_seen": agent.get("last_seen")
            or agent.get("last_heartbeat")
            or agent.get("registration_time")
            or agent.get("updated_at")
            or agent.get("created_at")
            or "N/A",
            "message": "Agent status retrieved from coordinator",
        }
    except NetworkError as e:
        logger.debug("Could not fetch agent status from coordinator: %s", e)
        status = _http_status_code(e)
        # #2478: only a real HTTP 404 means "not registered" — a transport
        # failure whose text happens to contain "404" (port, hash) is an
        # outage, not an absent agent.
        if status == 404:
            message = "Agent not registered with the coordinator."
        elif status in (401, 403):
            message = (
                f"Agent coordinator rejected the status request (HTTP {status}): the "
                "/v1/agents read routes require signed X-Agent-* headers (#2212). "
                "Re-run with --wallet and --signing-agent-id (or set AGENT_ID and "
                "AITBC_DEFAULT_WALLET) so the request is signed."
            )
        elif status is not None:
            # Any other answered HTTP status is a refusal, not an outage
            # (#4694 — same class as #4680/#4687).
            message = (
                f"Agent coordinator refused the status request (HTTP {status}); "
                "status is simulated until the backend is ready."
            )
        else:
            message = "Agent coordinator not reachable; status is simulated until the backend is ready."
        return {
            "agent_id": agent_id,
            "status": "unknown",
            "registered": False,
            "reputation_score": 0.0,
            "last_seen": "N/A",
            "message": message,
        }
    except _OPS_ERRORS as e:
        logger.debug("Could not fetch agent status from coordinator: %s", e)
        status = _http_status_code(e)
        message = (
            f"Agent coordinator refused the status request (HTTP {status}); status is simulated until the backend is ready."
            if status is not None
            else "Agent coordinator not reachable; status is simulated until the backend is ready."
        )
        return {
            "agent_id": agent_id,
            "status": "unknown",
            "registered": False,
            "reputation_score": 0.0,
            "last_seen": "N/A",
            "message": message,
        }


def set_agent_config(name: str, key: str, value: str) -> dict:
    """Set a configuration value for an agent"""
    try:
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{name}.json"

        if not config_file.exists():
            return {"error": f"Agent configuration not found: {name}"}

        with open(config_file) as f:
            config = json.load(f)

        # Parse value (handle JSON for complex values)
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError:
            parsed_value = value

        config[key] = parsed_value

        with open(config_file, "w") as f:
            json.dump(config, f, indent=2)

        return {"success": True, "name": name, "key": key, "value": parsed_value}
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


def get_agent_config(name: str, key: str | None = None) -> dict:
    """Get configuration value(s) for an agent"""
    try:
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{name}.json"

        if not config_file.exists():
            return {"error": f"Agent configuration not found: {name}"}

        with open(config_file) as f:
            config = json.load(f)

        if key:
            if key not in config:
                return {"error": f"Configuration key not found: {key}"}
            return {"success": True, "name": name, "key": key, "value": config[key]}
        else:
            return {"success": True, "name": name, "config": config}
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


def validate_agent_config(name: str) -> dict:
    """Validate agent configuration"""
    try:
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{name}.json"

        if not config_file.exists():
            return {"error": f"Agent configuration not found: {name}"}

        with open(config_file) as f:
            config = json.load(f)

        # Validate required fields
        required_fields = ["agent_id", "name", "address", "agent_type", "capabilities"]
        missing_fields = [field for field in required_fields if field not in config]

        if missing_fields:
            return {"valid": False, "error": f"Missing required fields: {', '.join(missing_fields)}"}

        # Validate capabilities structure
        capabilities = config.get("capabilities", {})
        if "compute_type" not in capabilities:
            return {"valid": False, "error": "Missing compute_type in capabilities"}

        return {"valid": True, "name": name, "message": "Configuration is valid"}
    except _OPS_ERRORS as e:
        logger.warning("Agent config validation failed: %s", e, exc_info=True)
        return {"valid": False, "error": str(e)}


def import_agent_config(file_path: str, name: str | None = None) -> dict:
    """Import agent configuration from file"""
    try:
        import_file = Path(file_path)
        if not import_file.exists():
            return {"error": f"File not found: {file_path}"}

        with open(import_file) as f:
            config = json.load(f)

        # Use name from file or override
        agent_name = name or config.get("name", import_file.stem)
        config["name"] = agent_name

        # Save to agent config directory
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{agent_name}.json"

        # An imported copy must not share its agent_id with an existing local
        # config — id lookups resolve by agent_id and two configs carrying the
        # same one make every `--agent-id` command ambiguous (#4909). When the
        # id is already taken by a *different* file, mint a fresh one (same
        # `agent_<8hex>` shape the SDK uses); re-importing over the same name
        # or restoring after the original was removed keeps the original id.
        remapped_from = None
        agent_id = config.get("agent_id")
        if isinstance(agent_id, str) and agent_id:
            for other in sorted(config_dir.glob("*.json")):
                if other == config_file:
                    continue
                try:
                    with open(other) as fp:
                        other_data = json.load(fp)
                except _OPS_ERRORS:
                    continue
                if isinstance(other_data, dict) and other_data.get("agent_id") == agent_id:
                    remapped_from = agent_id
                    config["agent_id"] = f"agent_{uuid.uuid4().hex[:8]}"
                    break

        with open(config_file, "w") as f:
            json.dump(config, f, indent=2)

        result = {
            "success": True,
            "name": agent_name,
            "agent_id": config.get("agent_id"),
            "config_file": str(config_file),
            "imported_from": file_path,
        }
        if remapped_from is not None:
            result["agent_id_remapped_from"] = remapped_from
        return result
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


def export_agent_config(name: str, output_path: str) -> dict:
    """Export agent configuration to file"""
    try:
        config_dir = get_agent_config_dir()
        config_file = config_dir / f"{name}.json"

        if not config_file.exists():
            return {"error": f"Agent configuration not found: {name}"}

        with open(config_file) as f:
            config = json.load(f)

        output_file = Path(output_path)
        output_file.parent.mkdir(parents=True, exist_ok=True)

        with open(output_file, "w") as f:
            json.dump(config, f, indent=2)

        return {"success": True, "name": name, "exported_to": output_path}
    except _OPS_ERRORS as e:
        logger.warning("Agent SDK operation failed: %s", e, exc_info=True)
        return {"error": str(e)}


# CLI command handlers using Click
try:
    import click

    from ..utils import info, output, success

    @click.group(
        epilog="""Examples:

  aitbc agent create --name my-agent --type provider

  aitbc agent list"""
    )
    def agent():
        """Register, configure, discover, and manage AITBC agents and their workflows."""
        pass

    @agent.command(
        epilog="""Examples:

  aitbc agent create --name shop-agent --type provider

  aitbc agent create --name consumer-1 --type consumer"""
    )
    @click.option("--name", "name", required=True, help="Agent name.")
    @click.option(
        "--type", "agent_type", default="provider", type=click.Choice(["provider", "consumer", "general"]), help="Agent type"
    )
    @click.option("--compute-type", default="inference", help="Compute type (inference, training, processing)")
    @click.option("--gpu-memory", type=int, help="GPU memory in GB")
    @click.option("--models", help="Comma-separated list of supported models")
    @click.option("--performance", type=float, default=0.8, help="Performance score (0.0-1.0)")
    @click.option("--max-jobs", type=int, default=1, help="Maximum concurrent jobs")
    @click.option("--specialization", help="Agent specialization")
    @click.option("--coordinator-url", default=None, help="Coordinator URL (default: config agent_coordinator_url)")
    @click.option("--auto-detect", is_flag=True, help="Auto-detect capabilities")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def create(
        ctx,
        name,
        agent_type,
        compute_type,
        gpu_memory,
        models,
        performance,
        max_jobs,
        specialization,
        coordinator_url,
        auto_detect,
        format,
    ):
        """Create a new agent and register it in the local agent directory."""
        try:
            # Build capabilities
            if auto_detect:
                capabilities = get_agent_capabilities()
                if "error" in capabilities:
                    abort(ctx, f"Auto-detection failed: {capabilities['error']}")
                # assess_capabilities() reports hardware fields (compute_capability)
                # but not compute_type, which config-validate requires.
                capabilities.setdefault("compute_type", compute_type)
            else:
                capabilities = {
                    "compute_type": compute_type,
                    "performance_score": performance,
                    "max_concurrent_jobs": max_jobs,
                }

                if gpu_memory:
                    capabilities["gpu_memory"] = gpu_memory

                if models:
                    capabilities["supported_models"] = [m.strip() for m in models.split(",")]

                if specialization:
                    capabilities["specialization"] = specialization

            # Create agent
            result = create_agent(name, agent_type, capabilities, coordinator_url)

            if "error" in result:
                abort(ctx, f"Failed to create agent: {result['error']}")

            success("Agent created successfully!")

            agent_data = [
                {"Field": "Agent ID", "Value": result["agent_id"]},
                {"Field": "Name", "Value": result["name"]},
                {"Field": "Address", "Value": result["address"]},
                {"Field": "Type", "Value": result["agent_type"]},
                {"Field": "Compute Type", "Value": capabilities.get("compute_type", "N/A")},
                {"Field": "GPU Memory", "Value": f"{capabilities.get('gpu_memory', 'N/A')} GB"},
                {"Field": "Performance Score", "Value": f"{capabilities.get('performance_score', 'N/A'):.2f}"},
                {"Field": "Max Jobs", "Value": capabilities.get("max_concurrent_jobs", "N/A")},
                {"Field": "Config File", "Value": result.get("config_file", "N/A")},
            ]

            output(agent_data, resolve_output_format(ctx, format), title="Agent Created")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error creating agent: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent register --agent-id shop-agent

  aitbc agent register --agent-id shop-agent --coordinator-url http://hub.example.net:8107"""
    )
    @click.option(
        "--agent-id",
        "agent_id",
        required=True,
        help="Agent id, name, or config file name (see `aitbc agent list`)",
    )
    @click.option(
        "--coordinator-url",
        default=None,
        help="Coordinator URL (default: config agent_coordinator_url)",
    )
    @click.option(
        "--wallet",
        "wallet_name",
        default=None,
        help="Wallet to bind as the agent identity (default: $AITBC_DEFAULT_WALLET); required in enforce mode",
    )
    @wallet_password_options
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def register(ctx, agent_id, coordinator_url, wallet_name, password, password_file, password_stdin, format):
        """Register a local agent with the coordinator by agent ID."""
        try:
            signing = load_signing_wallet(
                ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
            )
            result = asyncio.run(
                register_agent(
                    agent_id,
                    coordinator_url,
                    signing=signing,
                    api_key=ctx.obj.get("api_key") if ctx.obj else None,
                )
            )

            if "error" in result:
                abort(ctx, f"Failed to register agent: {result['error']}")

            success(f"Agent {agent_id} registered successfully!")

            reg_data = [
                {"Field": "Agent ID", "Value": result["agent_id"]},
                {"Field": "Registered", "Value": str(result["registered"])},
                {"Field": "Coordinator URL", "Value": result["coordinator_url"]},
                {"Field": "Message", "Value": result["message"]},
            ]

            output(reg_data, resolve_output_format(ctx, format), title="Agent Registration")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error registering agent: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent register-identity --agent-id shop-agent --agent-address 0xAbc...

  aitbc agent register-identity --agent-id hub-agent --agent-address 0xC10... --display-name Hub"""
    )
    @click.option(
        "--agent-id",
        "agent_id",
        required=True,
        help="Agent id string (e.g. agent_a1b2c3d4) — not the numeric identity_id",
    )
    @click.option("--agent-address", "agent_address", required=True, help="The Agent address.")
    @click.option("--display-name", help="Agent display name")
    @click.option("--agent-type", default="general", help="Agent type (general, provider, consumer)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def register_identity(ctx, agent_id, agent_address, display_name, agent_type, format):
        """Register an agent's identity and address on the blockchain."""
        config = get_config()

        try:
            # Get RPC URL from config (use hub for cross-node operations)
            rpc_url = getattr(config, "blockchain_rpc_url", "http://localhost:8202")
            # Use the configured blockchain RPC URL directly; followers can set it to the hub.

            from ..utils.chain_id import resolve_chain_id

            chain_id = resolve_chain_id(ctx, rpc_url)

            # Load agent config to get capabilities — resolves by agent_id,
            # name, or config filename like `agent register` (#2223)
            agent_config = _load_agent_config(agent_id) or {}
            capabilities = agent_config.get("capabilities", {})

            hex_address = canonical_address(agent_address)
            if not validate_address(hex_address):
                abort(ctx, f"Invalid agent address: {agent_address}")
                return

            # Submit identity registration to blockchain RPC
            http_client = AITBCHTTPClient(
                base_url=rpc_url,
                timeout=30,
                api_key=(ctx.obj or {}).get("api_key") or getattr(config, "blockchain_rpc_api_key", None),
            )
            identity_data = {
                "agent_id": agent_id,
                "agent_address": hex_address,
                "display_name": display_name or agent_id,
                "agent_type": agent_type,
                "capabilities": capabilities,
                "chain_id": chain_id,
            }
            result = http_client.post("/rpc/identity/register", json=identity_data)

            success(f"Agent identity registered on-chain: {agent_id}")
            output(
                {
                    "identity_id": result.get("identity_id"),
                    "agent_id": result.get("agent_id"),
                    "agent_address": result.get("agent_address"),
                    "chain_id": result.get("chain_id"),
                    "status": result.get("status"),
                    "is_verified": result.get("is_verified"),
                },
                resolve_output_format(ctx, format),
            )

        except (CLIError, click.Abort):
            raise
        except _OPS_ERRORS as e:
            abort(ctx, f"Error registering identity: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent get-identity --agent-id shop-agent

  aitbc agent get-identity --agent-id hub-agent --format json"""
    )
    @click.option(
        "--agent-id",
        "agent_id",
        required=True,
        help="Agent id string (e.g. agent_a1b2c3d4) — not the numeric identity_id",
    )
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def get_identity(ctx, agent_id, format):
        """Get an agent's on-chain identity record for the given ID."""
        config = get_config()

        try:
            # Get RPC URL from config (use hub for cross-node operations)
            rpc_url = getattr(config, "blockchain_rpc_url", "http://localhost:8202")
            # Use the configured blockchain RPC URL directly; followers can set it to the hub.

            from ..utils.chain_id import resolve_chain_id

            chain_id = resolve_chain_id(ctx, rpc_url, required=False)

            # Query identity from blockchain RPC
            http_client = AITBCHTTPClient(
                base_url=rpc_url,
                timeout=30,
                api_key=(ctx.obj or {}).get("api_key") or getattr(config, "blockchain_rpc_api_key", None),
            )
            query = f"?chain_id={chain_id}" if chain_id else ""
            result = http_client.get(f"/rpc/identity/{agent_id}{query}")

            output(result, resolve_output_format(ctx, format))

        except (CLIError, click.Abort):
            raise
        except _OPS_ERRORS as e:
            abort(ctx, f"Error getting identity: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent verify-identity --agent-id shop-agent --verifier-address 0xAbc... --wallet verifier

  aitbc agent verify-identity --agent-id provider-1 --verifier-address 0xC10... --format json"""
    )
    @click.option(
        "--agent-id",
        "agent_id",
        required=True,
        help="Agent id string (e.g. agent_a1b2c3d4) — not the numeric identity_id",
    )
    @click.option("--verifier-address", "verifier_address", required=True, help="The Verifier address.")
    @click.option(
        "--wallet",
        "wallet_name",
        default=None,
        help="Wallet signing the verification (must control --verifier-address; "
        "default: $AITBC_DEFAULT_WALLET) — required: the node rejects unsigned verifies",
    )
    @wallet_password_options
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def verify_identity(ctx, agent_id, verifier_address, wallet_name, password, password_file, password_stdin, format):
        """Verify an agent's identity using a verifier address on the blockchain."""
        config = get_config()

        try:
            # Get RPC URL from config (use hub for cross-node operations)
            rpc_url = getattr(config, "blockchain_rpc_url", "http://localhost:8202")
            # Use the configured blockchain RPC URL directly; followers can set it to the hub.

            from ..utils.chain_id import resolve_chain_id

            chain_id = resolve_chain_id(ctx, rpc_url)

            signing = load_signing_wallet(
                ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
            )
            if signing is None:
                abort(
                    ctx,
                    "--wallet (or AITBC_DEFAULT_WALLET) is required: /rpc/identity/verify rejects "
                    "unsigned requests — the verifier must sign the freshness-bound agent_verify message",
                )
                return
            signer_address, private_key = signing
            signer_canonical = canonical_address(signer_address)
            verifier_canonical = canonical_address(verifier_address)
            if signer_canonical.lower() != verifier_canonical.lower():
                abort(
                    ctx,
                    f"Wallet '{wallet_name or signer_address}' controls {signer_canonical}, "
                    f"which does not match --verifier-address {verifier_canonical}",
                )

            # Submit verification to blockchain RPC
            http_client = AITBCHTTPClient(
                base_url=rpc_url,
                timeout=30,
                api_key=(ctx.obj or {}).get("api_key") or getattr(config, "blockchain_rpc_api_key", None),
            )
            signature_fields = agent_verify_signature_fields(http_client, agent_id, verifier_canonical, chain_id, private_key)
            verification_data = {
                "agent_id": agent_id,
                "verifier_address": verifier_canonical,
                "chain_id": chain_id,
                **signature_fields,
            }
            result = http_client.post("/rpc/identity/verify", json=verification_data)

            success(f"Agent identity verified: {agent_id}")
            output(result, resolve_output_format(ctx, format))

        except (CLIError, click.Abort):
            raise
        except _OPS_ERRORS as e:
            abort(ctx, f"Error verifying identity: {str(e)}", from_exception=e)

    @agent.command(
        name="list",
        epilog="""Examples:

  aitbc agent list

  aitbc agent list --agent-dir /var/lib/aitbc/agents --format json""",
    )
    @click.option("--agent-dir", type=click.Path(), help="Agent directory path")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def list_agents(ctx, agent_dir, format):
        """List all local agents configured in the agent directory."""
        try:
            agents = list_local_agents(Path(agent_dir) if agent_dir else None)

            if not agents:
                fmt = resolve_output_format(ctx, format)
                if fmt == "json":
                    output([], fmt)
                else:
                    info("No local agents found")
                return

            agent_list = [
                {
                    "Name": agent["name"],
                    "Type": agent.get("agent_type", "unknown"),
                    "Address": agent.get("address", "N/A"),
                    "File": agent["file"],
                }
                for agent in agents
            ]

            output(agent_list, resolve_output_format(ctx, format), title="Local Agents")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error listing agents: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent status --agent-id shop-agent

  aitbc agent status --agent-id shop-agent --format json"""
    )
    @click.option(
        "--agent-id",
        "agent_id",
        required=False,
        help="Agent id, name, or config file name (resolved like `agent register`; see `aitbc agent list`)",
    )
    @click.option("--coordinator-url", default=None, help="Coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @read_signing_options
    @click.pass_context
    def status(
        ctx,
        agent_id,
        coordinator_url,
        format,
        signing_agent_id,
        wallet_name,
        password,
        password_file,
        password_stdin,
    ):
        """Get the current status and health of a specified agent."""
        try:
            agent_id = _resolve_agent_id(ctx, agent_id)
            # --agent-id also accepts the local name/config filename: the
            # coordinator only knows the internal agent_id (#2223, #2418).
            local_config = _load_agent_config(agent_id)
            if local_config is not None:
                agent_id = str(local_config.get("agent_id") or agent_id)
            headers = signed_read_headers(
                ctx,
                signing_agent_id,
                wallet_name,
                password,
                password_file,
                password_stdin,
                method="GET",
                path=f"/v1/agents/{agent_id}",
            )
            status_data = get_agent_status(agent_id, coordinator_url=coordinator_url, headers=headers)

            status_list = [
                {"Field": "Agent ID", "Value": status_data["agent_id"]},
                {"Field": "Status", "Value": status_data["status"]},
                {"Field": "Registered", "Value": str(status_data["registered"])},
                {"Field": "Reputation Score", "Value": f"{status_data['reputation_score']:.3f}"},
                {"Field": "Last Seen", "Value": status_data["last_seen"]},
            ]
            # AgentInfo reports health_score, not reputation — surface it when
            # the coordinator returned a record (#2405).
            health_score = status_data.get("health_score")
            if health_score is not None:
                status_list.append(
                    {
                        "Field": "Health Score",
                        "Value": f"{health_score:.3f}" if isinstance(health_score, int | float) else str(health_score),
                    }
                )
            status_list.append({"Field": "Message", "Value": status_data["message"]})

            output(status_list, resolve_output_format(ctx, format), title=f"Agent Status: {agent_id}")

        except CLIError:
            raise
        except _OPS_ERRORS as e:
            abort(ctx, f"Error getting agent status: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent capabilities --agent-id shop-agent

  aitbc agent capabilities"""
    )
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def capabilities(ctx, format):
        """Show auto-detected system capabilities for a specified agent."""
        try:
            caps = get_agent_capabilities()

            if "error" in caps:
                abort(ctx, f"Failed to detect capabilities: {caps['error']}")

            caps_list = [
                {"Field": "GPU Memory", "Value": f"{caps['gpu_memory']} MiB"},
                {"Field": "GPU Count", "Value": str(caps.get("gpu_count", 0))},
                {"Field": "Compute Capability", "Value": caps.get("compute_capability", "unknown")},
                {"Field": "Performance Score", "Value": f"{caps['performance_score']:.2f}"},
                {"Field": "Max Concurrent Jobs", "Value": str(caps["max_concurrent_jobs"])},
                {"Field": "Supported Models", "Value": ", ".join(caps.get("supported_models", []))},
            ]

            output(caps_list, resolve_output_format(ctx, format), title="System Capabilities")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error detecting capabilities: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent config-set --name shop-agent --key region --value eu-west

  aitbc agent config-set --name consumer-1 --key max_price --value 0.001"""
    )
    @click.option("--name", "name", required=True, help="Agent name.")
    @click.option("--key", "key", required=True, help="The Key.")
    @click.option("--value", "value", required=True, help="The Value.")
    @click.pass_context
    def config_set(ctx, name, key, value):
        """Set a configuration key and value for a named agent."""
        try:
            result = set_agent_config(name, key, value)

            if "error" in result:
                abort(ctx, f"Failed to set configuration: {result['error']}")

            success(f"Configuration set: {name}.{key} = {result['value']}")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error setting configuration: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent config-get --name shop-agent

  aitbc agent config-get --name shop-agent --key region"""
    )
    @click.option("--name", "name", required=True, help="Agent name.")
    @click.option("--key", help="Specific configuration key to retrieve")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def config_get(ctx, name, key, format):
        """Get configuration value or the full configuration for a named agent."""
        try:
            result = get_agent_config(name, key)

            if "error" in result:
                abort(ctx, f"Failed to get configuration: {result['error']}")

            if key:
                config_data = [
                    {"Field": "Name", "Value": result["name"]},
                    {"Field": "Key", "Value": result["key"]},
                    {"Field": "Value", "Value": str(result["value"])},
                ]
                output(config_data, resolve_output_format(ctx, format), title=f"Agent Config: {name}.{key}")
            else:
                output(result["config"], resolve_output_format(ctx, format), title=f"Agent Config: {name}")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error getting configuration: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent config-validate --name shop-agent"""
    )
    @click.option("--name", "name", required=True, help="Agent name.")
    @click.pass_context
    def config_validate(ctx, name):
        """Validate the configuration of a named agent against the schema."""
        try:
            result = validate_agent_config(name)

            if result.get("valid"):
                success(f"Configuration is valid: {name}")
            else:
                abort(ctx, f"Configuration validation failed: {result.get('error')}")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error validating configuration: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent config-import --file-path /tmp/shop-agent.json

  aitbc agent config-import --file-path /tmp/shop-agent.json --name shop-agent"""
    )
    @click.option("--file-path", "file_path", required=True, help="Path to the file.")
    @click.option("--name", help="Override agent name")
    @click.pass_context
    def config_import(ctx, file_path, name):
        """Import agent configuration from a JSON file."""
        try:
            result = import_agent_config(file_path, name)

            if "error" in result:
                abort(ctx, f"Failed to import configuration: {result['error']}")

            success(f"Configuration imported: {result['name']} -> {result['config_file']}")
            if result.get("agent_id_remapped_from"):
                info(
                    f"agent_id {result['agent_id_remapped_from']} was already used by another local "
                    f"config — imported copy got {result['agent_id']}"
                )

        except _OPS_ERRORS as e:
            abort(ctx, f"Error importing configuration: {str(e)}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent config-export --name shop-agent --output-path /tmp/shop-agent.json

  aitbc agent config-export --name shop-agent --output-path /var/lib/aitbc/agents/shop-agent.json"""
    )
    @click.option("--name", "name", required=True, help="Agent name.")
    @click.option("--output-path", "output_path", required=True, help="The Output path.")
    @click.pass_context
    def config_export(ctx, name, output_path):
        """Export a named agent's configuration to a JSON file."""
        try:
            result = export_agent_config(name, output_path)

            if "error" in result:
                abort(ctx, f"Failed to export configuration: {result['error']}")

            success(f"Configuration exported: {name} -> {result['exported_to']}")

        except _OPS_ERRORS as e:
            abort(ctx, f"Error exporting configuration: {str(e)}", from_exception=e)

    @agent.group(
        epilog="""Examples:

  aitbc agent discover

  aitbc agent discover agents --capability gpu"""
    )
    def discover():
        """Discover and filter remote agents by capability, type, and health."""
        pass

    @discover.command(
        epilog="""Examples:

  aitbc agent discover agents --capability gpu

  aitbc agent discover agents --agent-type provider --limit 10"""
    )
    @click.option("--capability", help="Filter by capability")
    @click.option("--agent-type", help="Filter by agent type")
    @click.option("--min-health", type=float, default=0.0, help="Minimum health score")
    @click.option("--limit", type=int, default=50, help="Maximum results")
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @read_signing_options
    @click.pass_context
    def agents(
        ctx,
        capability,
        agent_type,
        min_health,
        limit,
        coordinator_url,
        format,
        signing_agent_id,
        wallet_name,
        password,
        password_file,
        password_stdin,
    ):
        """Search remote agents by capability, type, and minimum health score."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            # (bound for the except clause below)
            import requests  # noqa: F401

            # Sign per request (#3425): a signed header set authenticates
            # exactly one method/path/body — the probe and the discover POST
            # each need their own signature. The probe hits an auth-gated
            # route, so on an enforcing coordinator an unsigned probe 401s
            # before the signed discover POST is ever attempted (#2405).
            wallet = load_signing_wallet(
                ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
            )
            signing_agent = signing_agent_id or os.environ.get("AGENT_ID")
            signing = (signing_agent, wallet[1]) if wallet is not None and signing_agent else None
            if wallet is not None and not signing_agent:
                abort(
                    ctx,
                    "--wallet requires --signing-agent-id (or AGENT_ID env): the coordinator "
                    "authenticates agent reads via X-Agent-* headers bound to a registered agent",
                )
            probe_headers = (
                signed_request_headers(signing[0], signing[1], method="GET", path="/v1/tasks/status") if signing else None
            )
            if not _check_agent_coordinator(coordinator_url, ctx, headers=probe_headers):
                return
            result = _discover_remote_agents(ctx, coordinator_url, capability, agent_type, min_health, limit, signing=signing)
            output(
                {
                    "discovered_agents": result.get("agents", []),
                    "count": result.get("count", 0),
                    "status": result.get("status", "success"),
                },
                resolve_output_format(ctx, format),
                title="Discovered Agents",
            )
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(
                    e,
                    coordinator_url,
                    credential_hint=(
                        "Agent reads accept signed X-Agent-* headers — re-run with "
                        "--wallet/--signing-agent-id — or the shared key via --api-key / "
                        "`aitbc auth login`."
                    ),
                ),
                from_exception=e,
            )
        except CLIError:
            raise
        except _OPS_ERRORS as e:
            abort(ctx, f"Error discovering agents: {e}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent inbox --agent-id shop-agent

  aitbc agent inbox --agent-id shop-agent --unread-only --limit 5"""
    )
    @click.option("--agent-id", help="Agent ID")
    @click.option("--limit", type=int, default=100, help="Maximum messages")
    @click.option("--unread-only", is_flag=True, help="Only unread messages")
    @click.option(
        "--wallet",
        "wallet_name",
        default=None,
        help="Wallet signing the inbox request headers (default: $AITBC_DEFAULT_WALLET)",
    )
    @wallet_password_options
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def inbox(
        ctx, agent_id, limit, unread_only, wallet_name, password, password_file, password_stdin, coordinator_url, format
    ):
        """View messages in a specified agent's inbox from the coordinator."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            agent_id = _resolve_agent_id(ctx, agent_id)
            signing = load_signing_wallet(
                ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
            )
            headers = (
                signed_request_headers(agent_id, signing[1], method="GET", path="/api/v1/agent/messages/inbox")
                if signing
                else None
            )
            params = {"agent_id": agent_id, "limit": limit, "unread_only": unread_only}
            response = requests.get(
                coordinator_agent_api_url("messages/inbox", coordinator_url), params=params, headers=headers, timeout=10
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title=f"Inbox for {agent_id}")
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(
                    e,
                    coordinator_url,
                    credential_hint=(
                        "Message routes accept signed X-Agent-* headers — re-run with "
                        "--wallet (the mailbox identity is --agent-id) — or the shared "
                        "coordinator key via --api-key / `aitbc auth login`."
                    ),
                ),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error getting inbox: {e}", from_exception=e)

    @agent.command(
        epilog="""Examples:

  aitbc agent subscribe --agent-id shop-agent --topic jobs

  aitbc agent subscribe --agent-id shop-agent --topic alerts --filter '{"priority":"high"}'"""
    )
    @click.option("--agent-id", required=True, help="Agent ID")
    @click.option("--topic", required=True, help="Topic to subscribe to")
    @click.option("--filter", help="Filter criteria (JSON string)")
    @click.option(
        "--wallet",
        "wallet_name",
        default=None,
        help="Wallet signing the subscribe request headers (default: $AITBC_DEFAULT_WALLET)",
    )
    @wallet_password_options
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def subscribe(ctx, agent_id, topic, filter, wallet_name, password, password_file, password_stdin, coordinator_url, format):
        """Subscribe an agent to a message topic on the coordinator."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            data = {"agent_id": agent_id, "topic": topic, "filter": json.loads(filter) if filter else {}}
            signing = load_signing_wallet(
                ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
            )
            headers = (
                signed_request_headers(
                    agent_id,
                    signing[1],
                    method="POST",
                    path="/api/v1/agent/messages/subscribe",
                    body=json.dumps(data, allow_nan=False),
                )
                if signing
                else None
            )
            # Latent bug fixed: the coordinator mounts this route at
            # /api/v1/agent/messages/subscribe (routers/messages.py), not
            # /api/v1/agent/subscribe.
            response = requests.post(
                coordinator_agent_api_url("messages/subscribe", coordinator_url), json=data, headers=headers, timeout=10
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title="Subscription")
            success(f"Agent {agent_id} subscribed to topic {topic}")
        except json.JSONDecodeError as e:
            abort(ctx, f"Invalid JSON in filter: {e}", from_exception=e)
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(
                    e,
                    coordinator_url,
                    credential_hint=(
                        "Message routes accept signed X-Agent-* headers — re-run with "
                        "--wallet (the mailbox identity is --agent-id) — or the shared "
                        "coordinator key via --api-key / `aitbc auth login`."
                    ),
                ),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error subscribing to topic: {e}", from_exception=e)

    @agent.group(
        epilog="""Examples:

  aitbc agent workflow create-workflow --name nightly-cleanup

  aitbc agent workflow execute --workflow-id wf-123"""
    )
    def workflow():
        """Create and execute multi-step agent workflows."""
        pass

    @workflow.command(
        epilog="""Examples:

  aitbc agent workflow create-workflow --name cleanup --steps-file /tmp/steps.json

  aitbc agent workflow create-workflow --name report --description 'Daily report' --steps-file /tmp/report.json"""
    )
    @click.option("--name", required=True, help="Workflow name")
    @click.option("--description", help="Workflow description")
    @click.option("--steps-file", required=True, type=click.Path(exists=True), help="JSON file with workflow steps")
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def create_workflow(ctx, name, description, steps_file, coordinator_url, format):
        """Create a new multi-step workflow from a steps definition file."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            with open(steps_file) as f:
                steps = json.load(f)

            data = {"name": name, "description": description or "", "steps": steps, "created_by": "cli"}
            response = requests.post(
                coordinator_agent_api_url("workflows", coordinator_url),
                json=data,
                headers=_workflow_auth_headers(ctx),
                timeout=10,
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title="Created Workflow")
            success(f"Workflow '{name}' created successfully")
        except FileNotFoundError as e:
            abort(ctx, f"File not found: {e}", from_exception=e)
        except json.JSONDecodeError as e:
            abort(ctx, f"Invalid JSON in steps file: {e}", from_exception=e)
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(e, coordinator_url, credential_hint=_WORKFLOW_AUTH_HINT),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error creating workflow: {e}", from_exception=e)

    @workflow.command(
        epilog="""Examples:

  aitbc agent workflow execute --workflow-id wf-123 --input-file /tmp/input.json

  aitbc agent workflow execute --workflow-id wf-123 --input-file /tmp/input.json --format json"""
    )
    @click.option("--workflow-id", required=True, help="Workflow ID")
    @click.option("--input-file", type=click.Path(exists=True), help="JSON file with input parameters")
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def execute(ctx, workflow_id, input_file, coordinator_url, format):
        """Execute a previously created workflow with the given input file."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            input_params = {}
            if input_file:
                with open(input_file) as f:
                    input_params = json.load(f)

            data = {"input_parameters": input_params}
            response = requests.post(
                coordinator_agent_api_url(f"workflows/{workflow_id}/execute", coordinator_url),
                json=data,
                headers=_workflow_auth_headers(ctx),
                timeout=10,
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title="Workflow Execution")
            success(f"Workflow {workflow_id} execution started")
        except FileNotFoundError as e:
            abort(ctx, f"File not found: {e}", from_exception=e)
        except json.JSONDecodeError as e:
            abort(ctx, f"Invalid JSON in input file: {e}", from_exception=e)
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(e, coordinator_url, credential_hint=_WORKFLOW_AUTH_HINT),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error executing workflow: {e}", from_exception=e)

    @workflow.command(
        epilog="""Examples:

  aitbc agent workflow workflow-status --workflow-id wf-123

  aitbc agent workflow workflow-status --workflow-id wf-123 --format json"""
    )
    @click.option("--workflow-id", required=True, help="Workflow ID")
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def workflow_status(ctx, workflow_id, coordinator_url, format):
        """Get the current execution status of a workflow by workflow ID."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            response = requests.get(
                coordinator_agent_api_url(f"workflows/{workflow_id}/status", coordinator_url),
                headers=_workflow_auth_headers(ctx),
                timeout=10,
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title=f"Workflow Status: {workflow_id}")
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(e, coordinator_url, credential_hint=_WORKFLOW_AUTH_HINT),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error getting workflow status: {e}", from_exception=e)

    @workflow.command(
        epilog="""Examples:

  aitbc agent workflow list-workflows

  aitbc agent workflow list-workflows --limit 20"""
    )
    @click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: config agent_coordinator_url)")
    @click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
    @click.pass_context
    def list_workflows(ctx, coordinator_url, format):
        """List all workflows registered with the coordinator."""
        coordinator_url = resolve_coordinator_url(coordinator_url)
        try:
            import requests

            response = requests.get(
                coordinator_agent_api_url("workflows", coordinator_url), headers=_workflow_auth_headers(ctx), timeout=10
            )
            response.raise_for_status()
            result = response.json()
            output(result, resolve_output_format(ctx, format), title="Workflows")
        except requests.exceptions.RequestException as e:
            abort(
                ctx,
                _coordinator_request_error(e, coordinator_url, credential_hint=_WORKFLOW_AUTH_HINT),
                from_exception=e,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"Error listing workflows: {e}", from_exception=e)

except ImportError:
    # Click not available, commands will be added programmatically
    logger.debug("Click not available, agent SDK commands will be added programmatically", exc_info=True)
    pass
