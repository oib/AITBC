"""Cross-chain agent communication commands for AITBC CLI"""

import json
from datetime import datetime
from typing import Any

import click
import httpx

from aitbc.exceptions import AITBCError
from ..utils import info, output, resolve_output_format, success
from ..utils.wallet_secret import wallet_password_options
from ..utils.agent_signing import (
    check_registry_binding,
    identity_attestation_fields,
    load_signing_wallet,
    read_signing_options,
    sign_send_envelope,
    signed_read_headers,
    signed_request_headers,
)
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient, auth_client_kwargs, get_logger, http_response_status, origin_base_url

# Expected failure surface for the command handlers below: filesystem/JSON,
# data-shape, runtime, optional-dependency imports, HTTP-client errors and
# both error hierarchies (CLIError, aitbc_errors.AITBCError). RuntimeError
# covers generic runtime failures; abort() raises CLIError (already listed),
# preserving the previous re-abort behaviour. BaseExceptions still propagate
# (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)

logger = get_logger(__name__)


def _fmt(ctx: click.Context, command_format: str | None) -> str:
    """Respect command --format first, then global --output, then table."""
    return resolve_output_format(ctx, command_format)


def _agent_client(ctx: click.Context) -> AITBCHTTPClient:
    """Build an HTTP client for the agent-coordinator endpoints."""
    config = ctx.obj["config"]
    # agent-comm mixes /v1/agents/* (registry) and /api/v1/agent/* (messaging)
    # under one base — both are served by the agent-coordinator. The hub's nginx
    # exposes that surface under the /agent mount, so agent_coordinator_url wins.
    # Call sites carry absolute /v1/agents/* and /api/v1/agent/* paths, and
    # agent_coordinator_url resolves via hub_agent_url() to a mounted prefix
    # like https://<hub>/api/v1/agent — keeping it would double the prefix, so
    # reduce the configured value to the origin (scheme://host[:port]).
    # An explicit --url on the invocation wins over config — the global
    # option is documented as "Coordinator API URL (overrides config)" and
    # agent-comm previously ignored it.
    base_url = origin_base_url(
        ctx.obj.get("url") or config.agent_coordinator_url or config.coordinator_api_url, "http://localhost:8107"
    )
    # An explicit --api-key on the invocation wins; otherwise a stored JWT
    # from `aitbc auth login` goes out as Bearer, and a plain API key falls
    # back to X-API-Key.
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=30,
        **auth_client_kwargs(ctx.obj.get("api_key"), config.api_key),
    )


_REGISTRY_READ_AUTH_HINT = (
    "registry reads are principal-gated — pass --wallet with --signing-agent-id "
    "(or AGENT_ID) for X-Agent-* headers, or authenticate with --api-key/`aitbc auth login`"
)


def _abort_read_error(ctx: click.Context, prefix: str, e: Exception) -> None:
    """Abort a registry/inbox read; a 401 gets the auth hint (#2980/#2984).

    The agent-coordinator gates ``/v1/agents/discover``, ``/v1/agents/{id}``
    and the message inbox behind ``authorize_any_principal`` /
    ``authorize_agent_scope`` — an anonymous call draws a bare 401 that
    reads like a server fault. Name the credentials that actually open it.
    """
    if http_response_status(e) == 401:
        abort(ctx, f"{prefix}: {_REGISTRY_READ_AUTH_HINT}", from_exception=e)
    abort(ctx, f"{prefix}: {e}", from_exception=e)


def _agent_metadata(agent: dict[str, Any]) -> dict[str, Any]:
    """Metadata view for status output across record shapes (#4874).

    Full records (the agent itself or an admin, #3424) carry ``metadata``;
    the public directory projection (#3131) carries the allowlisted subset
    under ``profile`` instead. Anything else yields ``{}`` so absent fields
    render N/A rather than fabricated defaults.
    """
    metadata = agent.get("metadata")
    if not isinstance(metadata, dict):
        metadata = agent.get("profile")
    return metadata if isinstance(metadata, dict) else {}


def _meta_display(metadata: dict[str, Any], key: str) -> Any:
    """Value for a metadata key, ``"N/A"`` when the record does not carry it."""
    value = metadata.get(key)
    return "N/A" if value is None else value


def _reputation_display(metadata: dict[str, Any]) -> str:
    """Reputation as ``%.3f``; ``"N/A"`` when the record does not carry it."""
    value = metadata.get("reputation")
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.3f}"
    except (TypeError, ValueError):
        return str(value)


def _lookup_registered_agent(client: AITBCHTTPClient, agent_id: str, signing: tuple[str, str] | None) -> dict[str, Any]:
    """Best-effort ``GET /v1/agents/{agent_id}`` for the register pre-flight (#2410).

    Returns ``{"status": "found"|"absent"|"unknown", "agent": dict|None}``.
    ``unknown`` means the lookup itself failed for a non-404 reason (auth,
    transport) — the caller decides whether that blocks the operation. When
    a signing wallet is configured its ``X-Agent-*`` headers authenticate
    the read for an already-bound agent; an unregistered agent simply does
    not resolve and the route answers 401, which lands in ``unknown``.
    """
    headers = signed_request_headers(agent_id, signing[1], method="GET", path=f"/v1/agents/{agent_id}") if signing else None
    try:
        data = client.get(f"/v1/agents/{agent_id}", headers=headers)
    except _OPS_ERRORS as e:
        text = str(e).lower()
        if "404" in text or "not found" in text:
            return {"status": "absent", "agent": None}
        logger.debug("agent-comm register: existence lookup failed for %s: %s", agent_id, e)
        return {"status": "unknown", "agent": None}
    agent = data.get("agent") if isinstance(data, dict) else None
    if not agent:
        return {"status": "absent", "agent": None}
    return {"status": "found", "agent": agent}


def _register_payload(
    ctx: click.Context,
    client: AITBCHTTPClient,
    *,
    agent_id: str,
    name: str,
    chain_id: str,
    endpoint: str,
    capabilities: str | None,
    reputation: float | None,
    version: str | None,
    agent_type: str | None,
    update_existing: bool,
    signing: tuple[str, str] | None,
) -> dict[str, Any]:
    """Existence check, merge and payload assembly for ``agent-comm register``.

    #2410: a second `register` used to silently rebuild the registry record
    from this request's defaulted options, wiping stored metadata.
    Re-registration now requires an explicit ``--update`` and merges every
    optional field the caller did not pass from the existing record. The
    lookup is best-effort: when it cannot determine existence (auth/transport
    failure) the POST stays authoritative — the server's bound-identity
    re-proof still applies.
    """
    lookup = _lookup_registered_agent(client, agent_id, signing)
    if lookup["status"] == "found" and not update_existing:
        abort(
            ctx,
            f"Agent '{agent_id}' is already registered — re-run with --update to overwrite it "
            "(options not passed keep the stored values), or choose a different --agent-id",
        )
    if lookup["status"] == "absent" and update_existing:
        abort(ctx, f"Agent '{agent_id}' is not registered — drop --update for a first registration")
    if lookup["status"] == "unknown" and update_existing:
        abort(
            ctx,
            f"Cannot verify whether agent '{agent_id}' is already registered (registry lookup failed) — "
            "--update needs the stored record to merge; retry, or register without --update",
        )

    existing = lookup["agent"] or {}
    existing_meta = existing.get("metadata") or {}
    updating = lookup["status"] == "found"
    if capabilities is not None:
        cap_list = [c.strip() for c in capabilities.split(",")]
    elif updating:
        cap_list = list(existing.get("capabilities") or [])
    else:
        cap_list = []
    eff_reputation = reputation if reputation is not None else float(existing_meta.get("reputation", 0.5)) if updating else 0.5
    eff_version = version if version is not None else str(existing_meta.get("version", "1.0.0")) if updating else "1.0.0"
    eff_agent_type = agent_type or (existing.get("agent_type") if updating else None) or "worker"

    if updating:
        # Carry forward stored metadata keys the CLI does not own (wallet
        # binding, queue counters, ...) and overwrite only what this
        # registration sets.
        metadata = dict(existing_meta)
        metadata.update({"name": name, "reputation": eff_reputation, "version": eff_version, "endpoint": endpoint})
    else:
        metadata = {"name": name, "reputation": eff_reputation, "version": eff_version, "endpoint": endpoint}
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "agent_type": eff_agent_type,
        "capabilities": cap_list,
        "services": cap_list,
        "endpoints": {"http": endpoint},
        "metadata": metadata,
        "chain_id": chain_id,
        "island_id": "",
    }
    if signing is not None:
        # Phase A §3: bind agent_id to the wallet's secp256k1 identity by
        # signing the canonical registration claim over a one-time nonce.
        address, private_key = signing
        payload.update(identity_attestation_fields(client, agent_id, address, chain_id, private_key))
        # Keep the metadata convention too — agent-task resolves provider
        # payout wallets from registry metadata.
        payload["metadata"]["wallet"] = address
        info(f"Binding agent identity to wallet {address}")
    return payload


@click.group(
    epilog="""Examples:

  aitbc agent-comm list

  aitbc agent-comm status --agent-id agent-1"""
)
def agent_comm():
    """Register, discover, and communicate with AITBC agents across chains."""
    pass


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm register --agent-id agent-1 --name 'Shop Agent' --chain-id ait-mainnet --endpoint http://node2.example.net:8107

  aitbc agent-comm register --agent-id agent-2 --name 'Hub Agent' --chain-id ait-mainnet --endpoint http://hub.example.net:8107 --capabilities gpu,storage

  aitbc agent-comm register --agent-id agent-1 --name 'Shop Agent' --chain-id ait-mainnet --endpoint http://node2.example.net:8107 --update  # re-register: keeps stored values for options not passed"""
)
@click.option("--agent-id", "agent_id", required=True, help="The Agent id.")
@click.option("--name", "name", required=True, help="Display name for the agent.")
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--endpoint", "endpoint", required=True, help="The Endpoint.")
@click.option("--capabilities", default=None, help="Comma-separated list of capabilities")
@click.option("--reputation", type=click.FloatRange(0.0, 1.0), default=None, help="Initial reputation score (0.0-1.0)")
@click.option("--version", default=None, help="Agent version")
@click.option("--agent-type", default=None, help="Agent type (worker, specialist, etc.)")
@click.option(
    "--update",
    "update_existing",
    is_flag=True,
    help="Overwrite an already-registered agent_id; options not passed keep the stored values",
)
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet to bind as the agent identity (default: $AITBC_DEFAULT_WALLET); signs the registration claim",
)
@wallet_password_options
@click.pass_context
def register(
    ctx,
    agent_id,
    name,
    chain_id,
    endpoint,
    capabilities,
    reputation,
    version,
    agent_type,
    update_existing,
    wallet_name,
    password,
    password_file,
    password_stdin,
):
    """Register a new agent in the cross-chain network with its metadata and endpoint."""
    try:
        client = _agent_client(ctx)
        signing = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )

        payload = _register_payload(
            ctx,
            client,
            agent_id=agent_id,
            name=name,
            chain_id=chain_id,
            endpoint=endpoint,
            capabilities=capabilities,
            reputation=reputation,
            version=version,
            agent_type=agent_type,
            update_existing=update_existing,
            signing=signing,
        )
        result = client.post("/v1/agents/register", json=payload)
        if result.get("status") == "success":
            success(f"Agent {agent_id} registered successfully!")
            agent_data = {
                "Agent ID": agent_id,
                "Name": name,
                "Chain ID": chain_id,
                "Status": "active",
                "Capabilities": ", ".join(payload["capabilities"]),
                "Reputation": f"{payload['metadata']['reputation']:.2f}",
                "Endpoint": endpoint,
                "Version": payload["metadata"]["version"],
            }
            output(agent_data, ctx.obj.get("output_format", "table"))
        else:
            abort(ctx, f"Failed to register agent {agent_id}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error registering agent: {str(e)}", from_exception=e)


@agent_comm.command(
    name="list",
    epilog="""Examples:

  aitbc agent-comm list

  aitbc agent-comm list --status active --chain-id ait-mainnet""",
)
@click.option("--chain-id", help="Filter by chain ID")
@click.option("--status", type=click.Choice(["active", "inactive", "busy", "offline"]), help="Filter by status")
@click.option("--capabilities", help="Filter by capabilities (comma-separated)")
@click.option("--format", "output_format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@read_signing_options
@click.pass_context
def list_agents(
    ctx, chain_id, status, capabilities, output_format, signing_agent_id, wallet_name, password, password_file, password_stdin
):
    """List agents registered in the cross-chain network with optional filters."""
    try:
        client = _agent_client(ctx)
        query: dict[str, Any] = {"status": status or "active", "limit": 100}
        if chain_id:
            query["chain_id"] = chain_id
        if capabilities:
            query["capabilities"] = [c.strip() for c in capabilities.split(",")]
        headers = signed_read_headers(
            ctx,
            signing_agent_id,
            wallet_name,
            password,
            password_file,
            password_stdin,
            method="POST",
            path="/v1/agents/discover",
            body=json.dumps(query, allow_nan=False),
        )
        result = client.post("/v1/agents/discover", json=query, headers=headers)
        agents = result.get("agents", [])
        if not agents:
            output({"message": "No agents found"}, _fmt(ctx, output_format))
            return

        agent_data = []
        for agent in agents:
            # #4878: the discover endpoint returns the #3131 public projection
            # (metadata under ``profile``) to non-self/non-admin reads — render
            # absent fields as N/A and name the view, never fabricate values.
            metadata = _agent_metadata(agent)
            last_seen = agent.get("last_heartbeat") or "N/A"
            if isinstance(last_seen, str):
                try:
                    last_seen = datetime.fromisoformat(last_seen).strftime("%Y-%m-%d %H:%M:%S")
                except ValueError:
                    pass
            row = {
                "Agent ID": agent.get("agent_id"),
                "Name": _meta_display(metadata, "name"),
                "Chain ID": agent.get("chain_id") or "N/A",
                "Status": agent.get("status") or "N/A",
                "Reputation": _reputation_display(metadata),
                "Capabilities": ", ".join((agent.get("capabilities") or [])[:3]),
                "Last Seen": last_seen,
            }
            if "identity_verified" in agent:
                auth = "unsigned" if headers is None else "signed"
                row["View"] = f"public ({auth} request)"
            agent_data.append(row)

        output(agent_data, _fmt(ctx, output_format), title="Registered Agents", disable_numparse=True)
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        _abort_read_error(ctx, "Error listing agents", e)


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm discover ait-mainnet

  aitbc agent-comm discover ait-mainnet --capabilities inference"""
)
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--capabilities", help="Required capabilities (comma-separated)")
@click.option("--format", "output_format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@read_signing_options
@click.pass_context
def discover(
    ctx, chain_id, capabilities, output_format, signing_agent_id, wallet_name, password, password_file, password_stdin
):
    """Discover active agents on a specific chain by chain ID."""
    try:
        client = _agent_client(ctx)
        cap_list = [c.strip() for c in capabilities.split(",")] if capabilities else None
        query: dict[str, Any] = {"chain_id": chain_id, "status": "active"}
        if cap_list:
            query["capabilities"] = cap_list
        headers = signed_read_headers(
            ctx,
            signing_agent_id,
            wallet_name,
            password,
            password_file,
            password_stdin,
            method="POST",
            path="/v1/agents/discover",
            body=json.dumps(query, allow_nan=False),
        )
        result = client.post("/v1/agents/discover", json=query, headers=headers)
        agents = result.get("agents", [])
        if not agents:
            output({"message": f"No agents found on chain {chain_id}"}, _fmt(ctx, output_format))
            return

        agent_data = []
        for agent in agents:
            # #4878: same public-projection handling as ``list`` — ``profile``
            # is the metadata source, withheld fields render N/A, View names
            # the reduced record view.
            metadata = _agent_metadata(agent)
            row = {
                "Agent ID": agent.get("agent_id"),
                "Name": _meta_display(metadata, "name"),
                "Status": agent.get("status") or "N/A",
                "Reputation": _reputation_display(metadata),
                "Capabilities": ", ".join(agent.get("capabilities") or []),
                "Endpoint": (agent.get("endpoints") or {}).get("http") or "N/A",
                "Version": _meta_display(metadata, "version"),
            }
            if "identity_verified" in agent:
                auth = "unsigned" if headers is None else "signed"
                row["View"] = f"public ({auth} request)"
            agent_data.append(row)

        output(agent_data, _fmt(ctx, output_format), title=f"Agents on Chain {chain_id}", disable_numparse=True)
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        _abort_read_error(ctx, "Error discovering agents", e)


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm status --agent-id agent-1

  aitbc agent-comm status --agent-id agent-1 --format json"""
)
@click.option("--agent-id", "agent_id", required=True, help="The Agent id.")
@click.option("--format", "output_format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@read_signing_options
@click.pass_context
def status(ctx, agent_id, output_format, signing_agent_id, wallet_name, password, password_file, password_stdin):
    """Get detailed status and metadata for a registered agent."""
    try:
        client = _agent_client(ctx)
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
        result = client.get(f"/v1/agents/{agent_id}", headers=headers)
        agent = result.get("agent", {})
        if not agent:
            abort(ctx, f"Agent {agent_id} not found")

        # #3424/#3131: reads that are not the agent itself or an admin get
        # the public directory projection — allowlisted metadata under
        # ``profile``, no endpoints or queue metrics. ``identity_verified``
        # exists only on that projection, so it marks the reduced view.
        public_view = "identity_verified" in agent
        metadata = _agent_metadata(agent)
        status_data = [
            {"Metric": "Agent ID", "Value": agent.get("agent_id", "N/A")},
            {"Metric": "Name", "Value": _meta_display(metadata, "name")},
            {"Metric": "Chain ID", "Value": agent.get("chain_id", "N/A")},
            {"Metric": "Status", "Value": agent.get("status", "N/A")},
            {"Metric": "Reputation", "Value": _reputation_display(metadata)},
            {"Metric": "Capabilities", "Value": ", ".join(agent.get("capabilities") or [])},
            {"Metric": "Message Queue Size", "Value": _meta_display(metadata, "message_queue_size")},
            {"Metric": "Active Collaborations", "Value": _meta_display(metadata, "active_collaborations")},
            {"Metric": "Last Seen", "Value": agent.get("last_heartbeat", "N/A")},
            {"Metric": "Endpoint", "Value": (agent.get("endpoints") or {}).get("http", "N/A")},
            {"Metric": "Version", "Value": _meta_display(metadata, "version")},
        ]
        if public_view:
            auth = "unsigned" if headers is None else "signed"
            status_data.append({"Metric": "View", "Value": f"public ({auth} request)"})

        output(status_data, _fmt(ctx, output_format), title=f"Agent Status: {agent_id}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        _abort_read_error(ctx, "Error getting agent status", e)


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm network

  aitbc agent-comm network --format json"""
)
@click.option("--format", "output_format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@read_signing_options
@click.pass_context
def network(ctx, output_format, signing_agent_id, wallet_name, password, password_file, password_stdin):
    """Get an overview of the cross-chain agent network and distribution."""
    try:
        client = _agent_client(ctx)
        discover_body = {"status": "active", "limit": 1000}
        headers = signed_read_headers(
            ctx,
            signing_agent_id,
            wallet_name,
            password,
            password_file,
            password_stdin,
            method="POST",
            path="/v1/agents/discover",
            body=json.dumps(discover_body, allow_nan=False),
        )
        result = client.post("/v1/agents/discover", json=discover_body, headers=headers)
        agents = result.get("agents", [])

        total = len(agents)
        active = sum(1 for a in agents if a.get("status") == "active")
        agents_by_chain: dict[str, int] = {}
        active_by_chain: dict[str, int] = {}
        reputation_sum = 0.0
        reputation_count = 0

        for agent in agents:
            chain_id = agent.get("chain_id", "unknown") or "unknown"
            agents_by_chain[chain_id] = agents_by_chain.get(chain_id, 0) + 1
            if agent.get("status") == "active":
                active_by_chain[chain_id] = active_by_chain.get(chain_id, 0) + 1
            # #4878: average only over records that actually carry reputation —
            # the public projection withholds it for some agents, and an
            # absent value must not drag the mean toward 0.
            rep = _agent_metadata(agent).get("reputation")
            if rep is not None:
                try:
                    reputation_sum += float(rep)
                    reputation_count += 1
                except (TypeError, ValueError):
                    pass

        overview_data = [
            {"Metric": "Total Agents", "Value": total},
            {"Metric": "Active Agents", "Value": active},
            # The discover response carries no collaboration/message counters —
            # these were hardcoded 0, i.e. fabricated values in every view.
            {"Metric": "Total Collaborations", "Value": "N/A"},
            {"Metric": "Active Collaborations", "Value": "N/A"},
            {"Metric": "Total Messages", "Value": "N/A"},
            {"Metric": "Queued Messages", "Value": "N/A"},
            {
                "Metric": "Average Reputation",
                "Value": f"{reputation_sum / reputation_count:.3f}" if reputation_count else "N/A",
            },
            {"Metric": "Routing Table Size", "Value": total},
            {"Metric": "Discovery Cache Size", "Value": total},
        ]
        if any("identity_verified" in a for a in agents):
            auth = "unsigned" if headers is None else "signed"
            overview_data.append({"Metric": "View", "Value": f"public ({auth} request)"})
        chain_data = [
            {
                "Chain ID": chain_id,
                "Total Agents": count,
                "Active Agents": active_by_chain.get(chain_id, 0),
            }
            for chain_id, count in agents_by_chain.items()
        ]

        fmt = _fmt(ctx, output_format)
        if fmt == "json":
            # #2410: one parseable document — two back-to-back JSON arrays
            # were not valid JSON output.
            output({"metrics": overview_data, "agents_by_chain": chain_data}, fmt)
        else:
            output(overview_data, fmt, title="Network Overview")
            if agents_by_chain:
                output(chain_data, fmt, title="Agents by Chain")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        _abort_read_error(ctx, "Error getting network overview", e)


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm send --sender-id agent-1 --receiver-id agent-2 --message-type ping --chain-id ait-mainnet

  aitbc agent-comm send --sender-id agent-1 --receiver-id agent-2 --message-type task --chain-id ait-mainnet --payload '{"job":"123"}'"""
)
@click.option("--sender-id", "sender_id", required=True, help="The Sender id.")
@click.option("--receiver-id", "receiver_id", required=True, help="The Receiver id.")
@click.option("--message-type", "message_type", required=True, help="The Message type.")
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--payload", default="{}", help="JSON payload string")
@click.option("--target-chain", help="Target chain for cross-chain messages")
@click.option("--priority", default=5, help="Message priority (1-10)")
@click.option("--ttl", default=3600, help="Time to live in seconds")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet signing the message envelope (default: $AITBC_DEFAULT_WALLET); must be the sender's bound identity",
)
@wallet_password_options
@click.pass_context
def send(
    ctx,
    sender_id,
    receiver_id,
    message_type,
    chain_id,
    payload,
    target_chain,
    priority,
    ttl,
    wallet_name,
    password,
    password_file,
    password_stdin,
):
    """Send a message from a sender to a receiver agent via the coordinator.

    Maps to ``POST /api/v1/agent/messages/send`` — the coordinator routes the
    envelope to the receiver's inbox (and across chains via its routing table).
    """
    try:
        try:
            parsed: Any = json.loads(payload)
        except json.JSONDecodeError:
            parsed = {"message": payload}
        content = parsed if isinstance(parsed, dict) else {"payload": parsed}
        if target_chain:
            content.setdefault("target_chain", target_chain)
        content.setdefault("chain_id", chain_id)

        client = _agent_client(ctx)
        body: dict[str, Any] = {
            "sender": sender_id,
            "recipient": receiver_id,
            "content": content,
            "message_type": message_type,
            "encrypt": False,
            # SendMessageRequest.priority is a string field; keep the 1-10
            # value as a string rather than dropping it.
            "priority": str(priority),
            "ttl": int(ttl),
        }
        signing = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if signing is not None:
            # The coordinator only marks a signed envelope `verified` when the
            # signer equals the sender's bound identity_address — check first
            # so the failure is guidance, not a 403.
            binding_error = check_registry_binding(client, sender_id, signing[0], signing[1])
            if binding_error:
                abort(ctx, binding_error)
            body = sign_send_envelope(body, signing[0], signing[1])
        result = client.post("/api/v1/agent/messages/send", json=body)
        output(result, ctx.obj.get("output_format", "table"))
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error sending message: {str(e)}", from_exception=e)


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm collaborate --agent-ids agent-1 --agent-ids agent-2 --collaboration-type pool

  aitbc agent-comm collaborate --agent-ids agent-1 --agent-ids agent-2 --agent-ids agent-3 --collaboration-type federation --governance '{"quorum":2}'"""
)
@click.option("--agent-ids", "agent_ids", required=True, multiple=True, help="The Agent ids.")
@click.option("--collaboration-type", "collaboration_type", required=True, help="The Collaboration type.")
@click.option("--governance", help="Governance rules (JSON string)")
@click.pass_context
def collaborate(ctx, agent_ids, collaboration_type, governance):
    """Create a multi-agent collaboration with a list of agent IDs."""
    abort(
        ctx,
        "Agent collaboration is not implemented: the coordinator API has no collaboration endpoint (#2152)",
    )


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm reputation --agent-id agent-1 --interaction-result success --feedback 0.95

  aitbc agent-comm reputation --agent-id agent-1 --interaction-result failure"""
)
@click.option("--agent-id", "agent_id", required=True, help="The Agent id.")
@click.option(
    "--interaction-result",
    "interaction_result",
    required=True,
    type=click.Choice(["success", "failure"]),
    help="The Interaction result.",
)
@click.option("--feedback", type=float, help="Feedback score (0.0-1.0)")
@click.pass_context
def reputation(ctx, agent_id, interaction_result, feedback):
    """Update the reputation score for an agent based on an interaction result."""
    abort(
        ctx,
        "Agent reputation update is not implemented: the coordinator API has no reputation endpoint (#2152)",
    )


@agent_comm.command(
    epilog="""Examples:

  aitbc agent-comm monitor

  aitbc agent-comm monitor --realtime --interval 5"""
)
@click.option("--realtime", is_flag=True, help="Real-time monitoring")
@click.option("--interval", default=10, help="Update interval in seconds")
@click.pass_context
def monitor(ctx, realtime, interval):
    """Monitor cross-chain agent communication in real time or at an interval."""
    abort(
        ctx,
        "Real-time agent monitor is not implemented: the coordinator API has no comm-traffic monitor endpoint (#2152)",
    )


@agent_comm.command(
    name="receive",
    epilog="""Examples:

  aitbc agent-comm receive --receiver-id agent-1

  aitbc agent-comm receive --receiver-id agent-1 --limit 20 --format json""",
)
@click.option("--receiver-id", "receiver_id", required=True, help="The Receiver id.")
@click.option("--limit", default=10, help="Maximum number of messages to return")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet signing the inbox request headers (default: $AITBC_DEFAULT_WALLET)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def receive(ctx, receiver_id, limit, wallet_name, password, password_file, password_stdin, format):
    """Receive queued messages for a receiver agent from the coordinator inbox.

    Reads ``GET /api/v1/agent/messages/inbox`` — the old
    ``/v1/agents/{id}/messages`` route does not exist on the coordinator.
    """
    try:
        client = _agent_client(ctx)
        signing = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        headers = (
            signed_request_headers(receiver_id, signing[1], method="GET", path="/api/v1/agent/messages/inbox")
            if signing
            else None
        )
        result = client.get("/api/v1/agent/messages/inbox", params={"agent_id": receiver_id, "limit": limit}, headers=headers)
        output(result, _fmt(ctx, format))
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        _abort_read_error(ctx, "Error receiving messages", e)
