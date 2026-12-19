"""
Agent messaging commands for AITBC CLI
"""

import asyncio as _asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import click
import websockets
import httpx
from websockets.exceptions import WebSocketException

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils.error_handling import CLIError, abort
from ..utils import DECIMAL, error, info, output, success
from ..utils.agent_signing import (
    agent_login_token,
    check_registry_binding,
    find_agent_by_identity,
    load_signing_wallet,
    read_signing_options,
    sign_send_envelope,
    signed_read_headers,
    signed_request_headers,
)
from ..utils.http_client import AITBCHTTPClient, NetworkError, auth_client_kwargs, get_logger, looks_like_jwt
from ..utils.wallet_paths import (
    env_wallet_dir_override_active,
    find_wallet_file,
    read_scoped_active_wallet,
    wallet_search_dirs,
)
from ..utils.wallet_secret import wallet_password_options
from aitbc.utils.units import ait_to_units, format_ait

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


def _build_ws_url(base_url: str, sender: str) -> str:
    """Build WebSocket endpoint URL from HTTP base URL and sender agent ID.

    #3427: no credential in the URL — the JWT travels in the first WS
    "auth" frame after connect (nginx access logs record query strings).
    """
    ws_url = base_url.replace("http://", "ws://").replace("https://", "wss://")
    return f"{ws_url}/api/v1/agent/messages/stream?agent_id={sender}"


async def _send_ws_auth(ws, token: str) -> None:
    """Send the first-frame ``{"type": "auth", "token": ...}`` credential (#3427)."""
    await ws.send(json.dumps({"type": "auth", "token": token}))


async def _consume_connection_frame(ctx, ws, timeout: int, ws_endpoint: str) -> bool:
    """Consume the connection_established frame sent on WebSocket connect.

    Returns True if the frame was consumed successfully, False on error.
    """
    try:
        conn_msg = await _asyncio.wait_for(ws.recv(), timeout=timeout)
        conn_data = json.loads(conn_msg)
        if conn_data.get("type") != "connection_established":
            abort(ctx, f"Unexpected first message: {conn_data.get('type')}")
            return False
        return True
    except _asyncio.TimeoutError:
        abort(ctx, f"No connection confirmation from {ws_endpoint} within {timeout}s")
        return False


_WS_STREAM_AUTH_HINT = (
    "the WebSocket stream requires a JWT — pass --wallet bound to the sender agent "
    "(mints an agent JWT via the coordinator login), an --api-key JWT, or store "
    "`aitbc auth login` / `aitbc auth login --credential-name admin` first"
)


def _jwt_usable_for_stream(token: str, agent_id: str) -> bool:
    """Whether ``token`` can bind to the ``agent_id`` WS stream (#2981).

    Mirrors the coordinator's ``jwt_principal`` + ``_bind_ws_principal``:
    admin/operator JWTs bypass the agent match, agent JWTs must name
    ``agent_id``, and any other JWT binds to its subject — so a stored
    client-role JWT can never open ``agent-msg``'s agent stream and would
    only draw the endpoint's 403. Unparseable tokens return True: the
    endpoint stays the authority.
    """
    try:
        from aitbc.auth import get_jwt_handler

        payload = get_jwt_handler().validate_token(token).get("payload") or {}
    # introspection failure defers to the endpoint
    except Exception:  # noqa: BLE001
        logger.debug("WS token introspection failed", exc_info=True)
        return True
    jwt_agent = payload.get("agent_id")
    if jwt_agent:
        return jwt_agent == agent_id or payload.get("role") == "admin"
    if payload.get("role") in {"admin", "operator"}:
        return True
    subject = payload.get("sub") or payload.get("user_id")
    return subject is not None and str(subject) == agent_id


def _ws_session_token(agent_id: str | None = None) -> str | None:
    """Best stored session JWT for WS auth, or None.

    ``get_admin_token`` prefers the ``admin`` credential slot and falls back
    to ``client``; admin/operator-role JWTs resolve to an ``is_admin``
    principal that bypasses per-agent stream binding. A plain client JWT
    still authenticates but binds to its subject — it only opens a stream
    whose ``agent_id`` matches, so ``agent_id`` filters out tokens that can
    only ever draw the endpoint's 403 (#2981). The shared API key is
    deliberately not a candidate: the WS endpoint no longer accepts it
    (CLI-AGENT-WS-TOKEN-FALLBACK-1).
    """
    try:
        from ..auth import AuthManager

        token = AuthManager().get_admin_token()
    # auth lookup failure is reported to the user, not silent
    except Exception as e:  # noqa: BLE001
        info(f"Stored session credential unusable ({e}) — WS auth needs an agent or admin JWT")
        return None
    if token is not None and agent_id is not None and not _jwt_usable_for_stream(token, agent_id):
        info(
            f"Stored session JWT cannot open the stream as '{agent_id}' — client-role tokens "
            "bind to their subject, not an agent. " + _WS_STREAM_AUTH_HINT
        )
        return None
    return token


def _ws_auth_token(
    ctx,
    base_url: str,
    sender: str,
    wallet_name: str | None,
    password: str | None,
    explicit_token: str | None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> str | None:
    """Resolve the ?token= credential for the WebSocket stream.

    When a signing wallet is configured (--wallet/AITBC_DEFAULT_WALLET)
    and sender is identity-bound to it, mints an agent JWT via the Phase B1
    login endpoint so the stream authenticates as that agent. Otherwise an
    explicit ``--api-key`` value wins, then the stored session JWT
    (admin/operator role preferred). There is no shared-key fallback — the
    endpoint rejects it with 1008 since #1181.
    """
    try:
        signing = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
    except _OPS_ERRORS as e:
        info(f"Wallet login unavailable ({e})")
        signing = None
    if signing is not None:
        address, private_key = signing
        client = AITBCHTTPClient(
            base_url=base_url,
            timeout=10,
            **auth_client_kwargs(ctx.obj.get("api_key") if ctx and ctx.obj else None, get_config().api_key),
        )
        binding_error = check_registry_binding(client, sender, address, private_key)
        if not binding_error:
            token = agent_login_token(client, sender, address, private_key)
            if token is not None:
                return token
            info("Agent login endpoint did not issue a token")
        else:
            info(binding_error)
    if explicit_token:
        if looks_like_jwt(explicit_token):
            return explicit_token
        # The WS endpoint resolves ?token= as a JWT only — a raw API key can
        # only draw its 403, so don't spend the round-trip on it (#2981).
        info("--api-key is not a JWT — the WS stream accepts JWTs only. " + _WS_STREAM_AUTH_HINT)
    return _ws_session_token(sender)


def _default_wallet_name() -> str | None:
    """Resolve the configured default wallet name.

    Checks the AITBC_DEFAULT_WALLET env var first, then the active-wallet
    pointer — the env-scoped file under AITBC_WALLET_DIR (#2729) or
    ``active_wallet`` in ~/.aitbc/config.yaml. Returns None when neither
    is set.
    """
    wallet_name = os.environ.get("AITBC_DEFAULT_WALLET")
    if wallet_name:
        return wallet_name
    if env_wallet_dir_override_active():
        return read_scoped_active_wallet()
    config_file = Path.home() / ".aitbc" / "config.yaml"
    if not config_file.exists():
        return None
    try:
        import yaml

        with open(config_file) as f:
            config = yaml.safe_load(f)
        return config.get("active_wallet") if isinstance(config, dict) else None
    # best-effort probe: optional in-try `import yaml` plus parse failures must degrade to None
    except Exception:  # noqa: BLE001
        logger.debug("Failed to read active_wallet from config.yaml", exc_info=True)
        return None


def _resolve_wallet_address(ctx, wallet_name: str | None) -> str | None:
    """Resolve wallet address from local wallet files.

    Priority: explicit wallet_name arg > AITBC_DEFAULT_WALLET env var >
    active_wallet in ~/.aitbc/config.yaml > first wallet found.
    Searches the configured wallet directory plus the standard service
    directories (e.g. /var/lib/aitbc/wallets).
    """
    search_dirs = wallet_search_dirs()
    if not any(d.exists() for d in search_dirs):
        abort(ctx, f"No wallet directory found in any of {search_dirs}. Create a wallet first: aitbc wallet create")
        return None

    # Resolve wallet name if not explicitly given
    if not wallet_name:
        wallet_name = _default_wallet_name()

    if wallet_name:
        wallet_file = find_wallet_file(wallet_name)
        if wallet_file is None:
            available = sorted({f.stem for d in search_dirs if d.exists() for f in d.glob("*.json")})
            error(f"Available wallets: {', '.join(available)}")
            error("Set AITBC_DEFAULT_WALLET env var or use --wallet to specify one")
            abort(ctx, f"Wallet '{wallet_name}' not found")
            return None
    else:
        # 3. Fall back to first wallet found across all search directories
        wallet_files = sorted({f for d in search_dirs if d.exists() for f in d.glob("*.json")})
        if not wallet_files:
            error("Create a wallet first: aitbc wallet create")
            abort(ctx, f"No wallets found in {search_dirs}")
            return None
        wallet_file = wallet_files[0]
        wallet_name = wallet_file.stem

    try:
        with open(wallet_file) as f:
            data = json.load(f)
        address = data.get("address")
        if not address:
            abort(ctx, f"No address field in wallet file {wallet_file}")
            return None
        success(f"Using wallet '{wallet_name}': {address}")
        return str(address)
    except (json.JSONDecodeError, OSError) as e:
        abort(ctx, f"Failed to read wallet file {wallet_file}: {e}")
        return None


@click.group(
    name="agent",
    epilog="""Examples:

  aitbc agent-msg ping --agent hub-coordinator

  aitbc agent-msg send --message 'hello' --to-agent agent-2""",
)
def messaging():
    """Send and receive messages, pings, and coin requests through the Agent Coordinator."""
    pass


def _resolve_agent_id(from_agent: str | None) -> str | None:
    """Return an explicit --from value or fall back to AGENT_ID."""
    return from_agent or os.getenv("AGENT_ID")


@messaging.command(
    epilog="""Examples:

  aitbc agent-msg send --message 'hello' --to-agent agent-2

  aitbc agent-msg send --message 'urgent' --to-agent agent-2 --priority high --ttl 60"""
)
@click.argument("message")
@click.option("--from-agent", "from_agent", help="Sender agent ID (default: $AGENT_ID)")
@click.option("--to-agent", required=True, help="Target agent ID")
@click.option("--priority", default="normal", show_default=True, help="Message priority")
@click.option("--message-id", help="Client-provided message ID for idempotent sends")
@click.option("--message-type", default="direct", show_default=True, help="Message type")
@click.option("--ttl", type=int, default=300, show_default=True, help="Time to live in seconds")
@click.option(
    "--encrypt/--no-encrypt",
    default=False,
    show_default=True,
    help="Encrypt the message (coordinators without encryption support reject encrypt=true)",
)
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet signing the message envelope (default: $AITBC_DEFAULT_WALLET); must be the sender's bound identity",
)
@wallet_password_options
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign the envelope when a wallet is configured")
@click.option("--coordinator-url", default=None, help="Agent Coordinator URL (default: from config)")
@click.pass_context
def send(
    ctx,
    message: str,
    from_agent: str | None,
    to_agent: str,
    priority: str,
    message_id: str | None,
    message_type: str,
    ttl: int,
    encrypt: bool,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
    coordinator_url: str | None,
):
    """Send a direct or broadcast message to another agent through the coordinator."""
    config = get_config()
    base_url = (coordinator_url or config.agent_coordinator_url or "http://localhost:8107").rstrip("/")

    signing = (
        load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if sign
        else None
    )

    try:
        http_client = AITBCHTTPClient(
            base_url=base_url,
            timeout=10,
            **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, get_config().api_key),
        )
    except _OPS_ERRORS as e:
        abort(None, f"Error creating coordinator client: {e}")
        return

    sender = _resolve_send_sender(ctx, http_client, from_agent, signing)

    _post_agent_message(
        ctx,
        http_client,
        sender=sender,
        to_agent=to_agent,
        message=message,
        message_id=message_id,
        message_type=message_type,
        encrypt=encrypt,
        priority=priority,
        ttl=ttl,
        signing=signing,
    )


def _resolve_send_sender(ctx, http_client: AITBCHTTPClient, from_agent: str | None, signing):
    """Resolve the sender agent id, binding it to the signing wallet when given."""
    sender = _resolve_agent_id(from_agent)
    if signing is not None:
        # The wallet must be the sender's REGISTERED identity (doc §3/§5): the
        # coordinator rejects signed envelopes whose signer is not the bound
        # identity_address. Resolve or verify the binding before posting.
        address, private_key = signing
        if sender:
            binding_error = check_registry_binding(http_client, sender, address, private_key)
            if binding_error:
                abort(None, binding_error)
        else:
            sender = find_agent_by_identity(http_client, address, strict=True)
            if not sender:
                abort(
                    None,
                    f"No --from-agent/$AGENT_ID and no registered agent is bound to wallet {address} — "
                    "pass --from-agent or register with `aitbc agent-comm register --wallet`",
                )
            info(f"Resolved signing wallet to registered agent '{sender}'")
    if not sender:
        abort(None, "--from-agent is required when AGENT_ID is not set")
        return None
    return sender


def _post_agent_message(
    ctx,
    http_client: AITBCHTTPClient,
    *,
    sender: str,
    to_agent: str,
    message: str,
    message_id: str | None,
    message_type: str,
    encrypt: bool,
    priority: str,
    ttl: int,
    signing,
) -> None:
    """Build, sign, and POST the agent message envelope."""
    try:
        message_data: dict[str, Any] = {
            "sender": sender,
            "recipient": to_agent,
            "content": {"message": message},
            "message_type": message_type,
            "encrypt": encrypt,
            "priority": priority,
            "ttl": ttl,
        }
        if message_id:
            message_data["message_id"] = message_id
        if signing is not None:
            message_data = sign_send_envelope(message_data, signing[0], signing[1])

        result = http_client.post("/api/v1/agent/messages/send", json=message_data)
        success("Message sent via Agent Coordinator")
        output(result, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error sending message: {e}")


@messaging.command(
    epilog="""Examples:

  aitbc agent-msg receive

  aitbc agent-msg receive --from-agent agent-1 --unread-only --limit 10"""
)
@click.option("--from-agent", "from_agent", help="Agent ID whose inbox to read (default: $AGENT_ID)")
@click.option("--limit", type=int, default=20, show_default=True, help="Number of messages to return")
@click.option("--unread-only", is_flag=True, help="Only return unread messages")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet signing the inbox request headers (default: $AITBC_DEFAULT_WALLET)",
)
@wallet_password_options
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign the request when a wallet is configured")
@click.option("--coordinator-url", default=None, help="Agent Coordinator URL (default: from config)")
@click.pass_context
def receive(
    ctx,
    from_agent: str | None,
    limit: int,
    unread_only: bool,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
    coordinator_url: str | None,
):
    """Receive messages from the Agent Coordinator inbox for the configured agent."""
    config = get_config()
    agent_id = _resolve_agent_id(from_agent)
    if not agent_id:
        abort(None, "--from-agent is required when AGENT_ID is not set")
        return

    signing = (
        load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if sign
        else None
    )

    base_url = (coordinator_url or config.agent_coordinator_url or "http://localhost:8107").rstrip("/")

    try:
        http_client = AITBCHTTPClient(
            base_url=base_url,
            timeout=10,
            **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, config.api_key),
        )
        params: dict[str, Any] = {"agent_id": agent_id, "limit": limit}
        if unread_only:
            params["unread_only"] = "true"
        headers = (
            signed_request_headers(agent_id, signing[1], method="GET", path="/api/v1/agent/messages/inbox")
            if signing
            else None
        )
        messages_data = http_client.get("/api/v1/agent/messages/inbox", params=params, headers=headers)
        success("Messages:")
        output(messages_data, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error receiving messages: {e}")
        return


@messaging.command(
    epilog="""Examples:

  aitbc agent-msg peers

  aitbc agent-msg peers --coordinator-url http://hub.example.net:8107

  aitbc agent-msg peers --wallet shop-wallet --signing-agent-id shop-agent"""
)
@click.option("--coordinator-url", default=None, help="Agent Coordinator URL (default: from config)")
@read_signing_options
@click.pass_context
def peers(
    ctx,
    coordinator_url: str | None,
    signing_agent_id: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """List the peers currently known to the Agent Coordinator.

    The discover endpoint requires an authenticated principal — pass
    --wallet + --signing-agent-id (or set AGENT_ID) to sign X-Agent-*
    request headers, or rely on a stored 'aitbc auth login' session /
    --api-key.
    """
    config = get_config()
    base_url = (coordinator_url or config.agent_coordinator_url or "http://localhost:8107").rstrip("/")
    headers = signed_read_headers(
        ctx,
        signing_agent_id,
        wallet_name,
        password,
        password_file,
        password_stdin,
        method="GET",
        path="/api/v1/agent/messages/discover",
    )

    try:
        http_client = AITBCHTTPClient(
            base_url=base_url,
            timeout=10,
            **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, config.api_key),
        )
        peers_data = http_client.get("/api/v1/agent/messages/discover", headers=headers)
        success("Agent Coordinator Peers:")
        output(peers_data, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching peers: {e}", from_exception=e)


@messaging.command(
    epilog="""Examples:

  aitbc agent-msg ping --agent hub-coordinator

  aitbc agent-msg ping --agent shop-agent --sender hub-coordinator --timeout 10"""
)
@click.option("--agent", default="hub-coordinator", show_default=True, help="Recipient agent ID to ping")
@click.option(
    "--sender",
    default="follower",
    show_default=True,
    help="Sender agent ID (your agent ID for the WebSocket connection)",
)
@click.option(
    "--coordinator-url",
    default=None,
    help="Agent Coordinator URL. Direct: http://localhost:8107. Via nginx on the hub: https://hub.example.net/agent (default: from config agent_coordinator_url)",
)
@click.option("--timeout", type=int, default=10, show_default=True, help="Seconds to wait for a PONG reply")
@click.option(
    "--wallet",
    default=None,
    envvar="AITBC_DEFAULT_WALLET",
    help="Wallet to authenticate the stream with (mints an agent JWT via the coordinator login endpoint when --sender is bound to it)",
)
@wallet_password_options
@click.pass_context
def ping(
    ctx,
    agent: str,
    sender: str,
    coordinator_url: str | None,
    timeout: int,
    wallet: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Ping a remote agent via WebSocket and wait for its PONG reply."""
    config = get_config()
    base_url = (coordinator_url or config.agent_coordinator_url).rstrip("/")
    # With a configured wallet the stream authenticates as the bound agent via
    # an agent JWT (?token=<jwt>); otherwise an explicit --api-key or the
    # stored session JWT is used. The shared config.api_key is never sent —
    # the WS endpoint rejects it (CLI-AGENT-WS-TOKEN-FALLBACK-1).
    token = _ws_auth_token(
        ctx,
        base_url,
        sender,
        wallet,
        password,
        ctx.obj.get("api_key") if ctx.obj else None,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    if token is None:
        abort(ctx, f"Cannot ping {agent} as '{sender}': " + _WS_STREAM_AUTH_HINT)
    token = cast(str, token)
    ws_endpoint = _build_ws_url(base_url, sender)

    async def _ping() -> None:
        success(f"Connecting to {ws_endpoint}")
        try:
            async with websockets.connect(ws_endpoint, open_timeout=timeout) as ws:
                await _send_ws_auth(ws, token)
                if not await _consume_connection_frame(ctx, ws, timeout, ws_endpoint):
                    return

                # Send PING frame
                ping_frame = {
                    "type": "message",
                    "payload": {"content": "PING", "recipient_id": agent},
                }
                await ws.send(json.dumps(ping_frame))
                success(f"PING sent to {agent}")

                # Read frames until we get PONG
                # Order is: PONG (from ping_handler), then handler_acknowledgment
                try:
                    while True:
                        reply_data = json.loads(await _asyncio.wait_for(ws.recv(), timeout=timeout))
                        if reply_data.get("type") == "PONG":
                            content = reply_data.get("content", "")
                            pong_sender = reply_data.get("sender", agent)
                            success(f"PONG received from {pong_sender}")
                            click.echo(f"  content: {content}")
                            if reply_data.get("timestamp"):
                                click.echo(f"  timestamp: {reply_data['timestamp']}")
                            return
                except _asyncio.TimeoutError:
                    abort(None, f"No PONG from {agent} within {timeout}s")
        except WebSocketException as e:
            abort(None, f"WebSocket error: {e}")
        except OSError as e:
            abort(None, f"Connection failed to {ws_endpoint}: {e}")
            return

    _asyncio.run(_ping())


@messaging.command(
    name="request-coins",
    epilog="""Examples:

  aitbc agent-msg request-coins

  aitbc agent-msg request-coins --wallet genesis --amount 3""",
)
@click.option(
    "--wallet",
    default=None,
    help="Wallet name to send coins to (default: auto-detect first available wallet)",
)
@click.option(
    "--amount",
    type=DECIMAL,
    default="3",
    show_default=True,
    help="Amount of AIT to request, decimal allowed (first request auto-grants 3; subsequent require manual approval)",
)
@click.option(
    "--sender",
    default="follower",
    show_default=True,
    help="Sender agent ID (your agent ID for the WebSocket connection)",
)
@click.option(
    "--coordinator-url",
    default=None,
    help="Agent Coordinator URL. Direct: http://localhost:8107. Via nginx on the hub: https://hub.example.net/agent (default: from config agent_coordinator_url)",
)
@wallet_password_options
@click.option("--timeout", type=int, default=15, show_default=True, help="Seconds to wait for a response")
@click.pass_context
def request_coins(
    ctx,
    wallet: str | None,
    amount: Decimal,
    sender: str,
    coordinator_url: str | None,
    timeout: int,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Request free AIT tokens from the hub via WebSocket for the configured wallet."""
    wallet_address = _resolve_wallet_address(ctx, wallet)

    # The WS frame carries compute-units, not AIT — the same conversion the
    # HTTP coin-requests path applies (#4018). Convert once here so --amount
    # stays a decimal AIT quantity end to end.
    try:
        amount_units = ait_to_units(amount)
    except ValueError as e:
        abort(ctx, str(e))
    if amount_units <= 0:
        abort(ctx, "amount is too small — it rounds to zero compute-units")

    config = get_config()
    base_url = (coordinator_url or config.agent_coordinator_url).rstrip("/")
    # With a configured wallet the stream authenticates as the bound agent via
    # an agent JWT (the same wallet receives the coins); otherwise an explicit
    # --api-key or the stored session JWT is used — never the shared
    # config.api_key (CLI-AGENT-WS-TOKEN-FALLBACK-1). See _ws_auth_token.
    token = _ws_auth_token(
        ctx,
        base_url,
        sender,
        wallet,
        password,
        ctx.obj.get("api_key") if ctx.obj else None,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    if token is None:
        abort(ctx, f"Cannot open the stream as '{sender}': " + _WS_STREAM_AUTH_HINT)
    token = cast(str, token)
    ws_endpoint = _build_ws_url(base_url, sender)

    async def _request() -> None:
        success(f"Connecting to {ws_endpoint}")
        try:
            async with websockets.connect(ws_endpoint, open_timeout=timeout) as ws:
                await _send_ws_auth(ws, token)
                if not await _consume_connection_frame(ctx, ws, timeout, ws_endpoint):
                    return

                await _send_coins_request(ws, amount_units, wallet_address)
                await _await_coin_response(ctx, ws, amount, wallet_address, timeout, wallet)
        except WebSocketException as e:
            abort(None, f"WebSocket error: {e}")
        except OSError as e:
            abort(None, f"Connection failed to {ws_endpoint}: {e}")
            return

    _asyncio.run(_request())


async def _send_coins_request(ws, amount_units: int, wallet_address: str | None) -> None:
    """Send the REQUEST_COINS frame on the open WebSocket.

    ``amount_units`` is compute-units — the coordinator validates it against
    the auto-approve ceiling and pays it directly; sending AIT here stored
    requests at 1/36_000_000 of the intended amount (#4018).
    """
    content = f'REQUEST_COINS {{"amount": {amount_units}, "wallet_address": "{wallet_address}"}}'
    request_frame = {
        "type": "message",
        "payload": {"content": content, "recipient_id": "hub-coordinator"},
    }
    await ws.send(json.dumps(request_frame))
    success(f"REQUEST_COINS sent ({format_ait(amount_units)} AIT to {wallet_address})")


def _print_coins_received(
    amount: Decimal,
    wallet_address: str | None,
    tx_hash: str,
    wallet: str | None = None,
    extra_fields: dict | None = None,
    show_timestamp: bool = False,
) -> None:
    fields = extra_fields or {}
    # The server reports the granted amount in base units; the --amount
    # fallback is already AIT. Never print raw units as AIT (#2364).
    server_amount = fields.get("amount")
    transferred = format_ait(int(server_amount)) if server_amount is not None else format_ait(ait_to_units(amount))
    success(f"Received {transferred}!")
    click.echo(f"  wallet: {fields.get('wallet_address', wallet_address)}")
    click.echo(f"  transaction: {tx_hash}")
    timestamp = fields.get("timestamp")
    if show_timestamp and timestamp:
        click.echo(f"  timestamp: {timestamp}")
    click.echo(f"\nCheck balance: aitbc wallet balance {wallet or ''}".strip())


def _handle_coin_reply(ctx, reply_data: dict, amount: Decimal, wallet_address: str | None, wallet: str | None) -> bool:
    """Handle one reply frame; True when the exchange reached a terminal state."""
    msg_type = reply_data.get("type", "")

    # Pattern 1: COINS_TRANSFERRED (auto-transfer, sent as separate message)
    if msg_type == "COINS_TRANSFERRED":
        _print_coins_received(
            amount,
            wallet_address,
            reply_data.get("transaction_hash", ""),
            wallet=wallet,
            extra_fields=reply_data,
            show_timestamp=True,
        )
        return True

    # Pattern 2: handler_acknowledgment with embedded result
    if msg_type == "handler_acknowledgment":
        results = reply_data.get("handler_results", {}).get("results", [])
        for r in results:
            result = r.get("result", {})
            action = result.get("action", "")

            if action == "coins_transferred":
                _print_coins_received(
                    amount,
                    wallet_address,
                    result.get("transaction_hash", ""),
                    wallet=wallet,
                    extra_fields=result,
                )
                return True

            if action == "coin_request_received" and result.get("status") == "pending_approval":
                request_id = result.get("request_id", "")
                success("Request submitted — pending manual approval")
                if request_id:
                    click.echo(f"  request_id: {request_id}")
                click.echo(f"  message: {result.get('message', '')}")
                click.echo("  The hub operator must approve this request.")
                if request_id:
                    click.echo(f"\n  Hub operator: aitbc coin-requests approve {request_id}")
                return True

            if action == "coin_request_failed":
                err = result.get("error", "unknown error")
                detail = result.get("detail", "")
                if detail:
                    click.echo(f"  detail: {detail}", err=True)
                abort(ctx, f"Coin request failed: {err}")
                return True

    return False


async def _await_coin_response(ctx, ws, amount: Decimal, wallet_address: str | None, timeout: int, wallet: str | None) -> None:
    """Read frames until a terminal coin-transfer response arrives."""
    # Read frames until we get COINS_TRANSFERRED or a status response
    # Two response patterns:
    #   First-time: COINS_TRANSFERRED message (via send_personal_message)
    #   Subsequent: handler_acknowledgment with result.action = coin_request_received/pending_approval
    try:
        while True:
            reply_data = json.loads(await _asyncio.wait_for(ws.recv(), timeout=timeout))
            if _handle_coin_reply(ctx, reply_data, amount, wallet_address, wallet):
                return
    except _asyncio.TimeoutError:
        abort(None, f"No response within {timeout}s")


# Tests in tests/cli/ still import this module as `agent`; the CLI registers
# the same group under the name `agent-msg` in core/main.py.
agent = messaging
