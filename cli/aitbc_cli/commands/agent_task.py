"""Paid agent-to-agent task delegation for AITBC CLI (v0.25 Phase 3).

A buyer agent hires a provider agent through the hub agent-coordinator:

    hire   → payload to island IPFS → signed escrow lock → /v1/tasks/submit
             → TaskRequest message → provider quotes → TaskAccept
             → provider executes → TaskResult (result CID) → escrow release
    status → escrow state + negotiation messages for a task
    result → fetch the task result CID via the local island IPFS daemon

The negotiation messages ride ``/api/v1/agent/messages`` unencrypted — they
carry CIDs and prices, not secrets. Escrow settlement goes through the same
``/rpc/escrow/*`` chain routes the market uses.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import click
import httpx

from aitbc.utils.units import ait_to_units

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils.wallet_secret import wallet_password_options
from ..utils import error, info, output, success, warning
from aitbc.crypto.signature_recovery import canonical_address
from ..utils.agent_signing import (
    identity_attestation_fields,
    load_signing_wallet,
    scan_agents_for_identity,
    sign_send_envelope,
    signed_request_headers,
)
from ..utils.http_client import (
    AITBCHTTPClient,
    auth_client_kwargs,
    get_logger,
    http_error_detail,
    http_response_status,
    origin_base_url,
)
from ..utils.job_id import job_kind
from ..utils.wallet_loader import load_wallet_for_payment
from .ipfs import _daemon_available, _ipfs_add_file, _is_cid
from .market.escrow import _get_blockchain_rpc_url
from .market.host import _resolve_ipfs_api
from ..utils.error_handling import CLIError, abort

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

DEFAULT_COORDINATOR_URL = "https://hub.aitbc.invalid"


def _coordinator_url(ctx, coordinator_url: str | None) -> str:
    url = coordinator_url or os.environ.get("AGENT_COORDINATOR_URL") or get_config().agent_coordinator_url
    # Every call site in this module carries its own absolute path
    # (``/v1/...``, ``/api/v1/agent/messages/...``), and nginx mounts those at
    # the origin root — so reduce the configured URL to scheme://host[:port].
    # ``get_config().agent_coordinator_url`` resolves via ``hub_agent_url()``
    # to the ``/agent`` mount; appending absolute paths onto it would produce
    # ``/agent/v1/agents/...`` (registry mount, wrong surface) instead of the
    # root-mounted ``/api/v1/agent/...`` route.
    return origin_base_url(url, DEFAULT_COORDINATOR_URL)


def _explicit_buyer_agent(from_agent: str | None) -> str | None:
    """The operator-chosen buyer agent id, or ``None`` when unset."""
    return from_agent or os.environ.get("AGENT_ID") or None


def _resolve_buyer_agent(
    client: AITBCHTTPClient,
    from_agent: str | None,
    wallet_address: str | None,
) -> str:
    """Buyer agent id for inbox polls and negotiation envelopes.

    Explicit ``--from-agent``/``$AGENT_ID`` wins. Otherwise, when a signing
    wallet is loaded, prefer the agent bound to that wallet's identity
    address: the hostname default (``buyer-<host>``) mismatches the
    wallet-bound principal under ``AGENT_MSG_SIGNATURE_MODE=enforce`` and
    produced the round-3 ``agent_mismatch`` inbox-poll failure (#2271).
    Registry lookup failures fall back to the hostname default.
    """
    explicit = _explicit_buyer_agent(from_agent)
    if explicit:
        return explicit
    if wallet_address:
        bound, scan_error = scan_agents_for_identity(client, wallet_address)
        if bound:
            return bound
        if scan_error is not None:
            # #2732: the discover scan needs an authenticated principal; a
            # silent fallback to buyer-<host> produces a guaranteed 401 at
            # the provider lookup under advisory/enforce modes.
            warning(
                f"Agent registry scan failed ({scan_error}) — cannot resolve the agent "
                f"bound to wallet {wallet_address}; falling back to buyer-{os.uname().nodename}. "
                "Pass --from-agent or authenticate with --api-key/`aitbc auth login` if the "
                "coordinator enforces agent auth."
            )
    return f"buyer-{os.uname().nodename}"


def _register_buyer_agent(client: AITBCHTTPClient, agent_id: str, address: str, private_key: str) -> str | None:
    """Self-register ``agent_id`` bound to ``address``; ``None`` on success.

    Only reached for *implicit* buyer agents (see ``_ensure_buyer_agent_binding``)
    — the fallback ``buyer-<host>`` identity is CLI-owned, so a minimal payload
    has no operator metadata to preserve. Returns an operator-facing note on
    failure; the downstream signed read then produces the authoritative error.
    """
    try:
        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "agent_type": "worker",
            "capabilities": [],
            "services": [],
            "endpoints": {},
            "metadata": {"name": agent_id, "reputation": 0.5, "version": "1.0.0", "wallet": address},
            "chain_id": None,
            "island_id": "",
        }
        payload.update(identity_attestation_fields(client, agent_id, address, None, private_key))
        result = client.post("/v1/agents/register", json=payload)
    except _OPS_ERRORS as e:
        return f"buyer agent auto-registration failed: {e}"
    if isinstance(result, dict) and result.get("status") == "success":
        info(f"Registered buyer agent {agent_id} bound to wallet {address}")
        return None
    return f"buyer agent auto-registration rejected: {result}"


def _ensure_buyer_agent_binding(
    client: AITBCHTTPClient,
    agent_id: str,
    address: str,
    private_key: str,
    *,
    auto_register: bool,
) -> str | None:
    """``None`` when ``agent_id`` authenticates as ``address``; else a note.

    The signed ``GET /v1/agents/{id}`` resolves a principal only when the
    agent is registered *and* bound to the signing wallet — the precondition
    every later signed read (provider lookup, escrow, inbox, submit) needs.
    On auth failure an implicit buyer agent (``auto_register``) is
    self-registered bound to the wallet: ``POST /v1/agents/register`` is
    unauthenticated and the identity attestation proves key ownership, so
    hire no longer dead-ends on "register first" (#2983/#2979). Explicit
    ``--from-agent`` identities are never auto-registered — the operator
    named them, and a foreign binding must surface as guidance, not a
    silent rebind attempt. Transient lookup failures stay soft: advisory
    coordinators still accept unsigned traffic.
    """
    headers = signed_request_headers(agent_id, private_key, method="GET", path=f"/v1/agents/{agent_id}")
    try:
        data = client.get(f"/v1/agents/{agent_id}", headers=headers)
    except _OPS_ERRORS as e:
        status = http_response_status(e)
        if status in (401, 403, 404):
            if auto_register:
                return _register_buyer_agent(client, agent_id, address, private_key)
            if status == 404:
                return (
                    f"Agent '{agent_id}' is not registered with the coordinator — register it first with "
                    f"`aitbc agent-comm register --agent-id {agent_id} --wallet ...`, or pass --from-agent "
                    "for an already-registered buyer agent"
                )
        return None
    agent = data.get("agent", {}) if isinstance(data, dict) else {}
    bound = agent.get("identity_address")
    if not bound:
        if auto_register:
            return _register_buyer_agent(client, agent_id, address, private_key)
        return (
            f"Agent '{agent_id}' is registered but has no bound identity — it cannot authenticate "
            "signed requests; bind a wallet via `aitbc agent-comm register --update --wallet ...`"
        )
    try:
        if canonical_address(bound) == canonical_address(address):
            return None
    except (AttributeError, TypeError, ValueError, ImportError):
        pass
    return (
        f"Agent '{agent_id}' is bound to identity {bound} but the signing wallet is {address} — "
        "use the bound wallet (or rotate via PUT /v1/agents/{agent_id}/identity)"
    )


def _send_task_message(
    client: AITBCHTTPClient,
    sender: str,
    recipient: str,
    message_type: str,
    content: dict[str, Any],
    signing: tuple[str, str] | None = None,
) -> dict[str, Any] | None:
    """POST a task negotiation message, optionally as a §4 signed envelope.

    ``signing`` is ``(signer_address, private_key)`` — the buyer wallet in
    ``hire``. When it is ``None`` the message goes out unsigned, which the
    coordinator still accepts while AGENT_MSG_SIGNATURE_MODE is
    disabled/advisory.
    """
    body: dict[str, Any] = {
        "sender": sender,
        "recipient": recipient,
        "content": content,
        "message_type": message_type,
        "encrypt": False,
        "ttl": 3600,
    }
    if signing is not None:
        address, private_key = signing
        body = sign_send_envelope(body, address, private_key)
    try:
        return client.post("/api/v1/agent/messages/send", json=body)
    except _OPS_ERRORS as e:
        warning(f"Failed to send {message_type}: {e}")
        return None


def _inbox(
    client: AITBCHTTPClient,
    agent_id: str,
    unread_only: bool = False,
    limit: int = 100,
    signing_key: str | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"agent_id": agent_id, "limit": limit}
    if unread_only:
        params["unread_only"] = "true"
    headers = (
        signed_request_headers(agent_id, signing_key, method="GET", path="/api/v1/agent/messages/inbox")
        if signing_key
        else None
    )
    try:
        data = client.get("/api/v1/agent/messages/inbox", params=params, headers=headers)
    except _OPS_ERRORS as e:
        warning(f"Inbox poll failed: {e}")
        return []
    messages = data.get("messages", []) if isinstance(data, dict) else []
    return [m for m in messages if isinstance(m, dict)]


def _task_escrow(
    client: AITBCHTTPClient,
    task_id: str,
    agent_id: str,
    signing_key: str | None = None,
) -> dict[str, Any] | None:
    """GET the task escrow as ``agent_id``; signed when a buyer key exists.

    ``/v1/tasks/{task_id}/escrow`` is principal-gated and party-scoped, so the
    read must carry the same ``X-Agent-*`` headers as the inbox poll whenever
    signing is configured. Unsigned stays unsigned — the coordinator still
    answers 401 under enabled auth rather than exposing escrow metadata.
    """
    headers = (
        signed_request_headers(agent_id, signing_key, method="GET", path=f"/v1/tasks/{task_id}/escrow")
        if signing_key
        else None
    )
    data = client.get(f"/v1/tasks/{task_id}/escrow", headers=headers)
    escrow = data.get("escrow") if isinstance(data, dict) else None
    return escrow if isinstance(escrow, dict) else None


def _message_content(message: dict[str, Any]) -> dict[str, Any] | None:
    import json

    content = message.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    return content if isinstance(content, dict) else None


def _find_task_messages(messages: list[dict[str, Any]], task_id: str) -> dict[str, dict[str, Any]]:
    """Return {message_type: content} for delegation messages about task_id."""
    found: dict[str, dict[str, Any]] = {}
    for message in messages:
        mtype = str(message.get("message_type", ""))
        if not mtype.startswith("task_"):
            continue
        content = _message_content(message)
        if content and content.get("task_id") == task_id:
            found.setdefault(mtype, content)
    return found


def _resolve_provider_wallet(
    client: AITBCHTTPClient,
    agent_id: str,
    signing_agent_id: str | None = None,
    signing_key: str | None = None,
) -> str | None:
    """Provider wallet from the agent registry (executor publishes it).

    ``GET /v1/agents/{id}`` is principal-gated (#2212): under
    AGENT_MSG_SIGNATURE_MODE=enforce an unsigned read 401s before the
    escrow lock is ever built (#2431). When the buyer's signing material
    is at hand the read authenticates as ``signing_agent_id`` — the
    buyer's own registered agent — via ``X-Agent-*`` headers; without it
    the call stays unsigned for disabled/advisory coordinators.
    """
    headers = (
        signed_request_headers(signing_agent_id, signing_key, method="GET", path=f"/v1/agents/{agent_id}")
        if signing_agent_id and signing_key
        else None
    )
    try:
        data = client.get(f"/v1/agents/{agent_id}", headers=headers)
    except _OPS_ERRORS as e:
        if http_response_status(e) in (401, 403):
            # #2732: the read authenticates as the *buyer* agent — a 401 here
            # means that agent is unregistered, unbound to the signing
            # wallet, or the request carried no valid principal at all.
            abort(
                None,
                f"Agent registry rejected the lookup for '{agent_id}' "
                f"(buyer agent: {signing_agent_id or 'unsigned'}). The buyer agent must be "
                "registered and bound to the signing wallet — run `aitbc agent-comm register "
                "--agent-id <id> --wallet ...`, pass --from-agent, or authenticate with "
                "--api-key/`aitbc auth login`.",
            )
        abort(None, f"Could not look up agent {agent_id}: {e}")
        return None
    agent = data.get("agent", {}) if isinstance(data, dict) else {}
    # #3424 directory projection omits metadata.wallet for non-owner callers;
    # identity_address is the bound payout wallet and is safe to use.
    wallet = (
        (agent.get("metadata") or {}).get("wallet")
        or (agent.get("endpoints") or {}).get("wallet")
        or agent.get("identity_address")
    )
    if not wallet:
        abort(None, f"Agent {agent_id} has no wallet in its registry metadata — cannot escrow payment")
        return None
    return cast(str, wallet)


def _resolve_payload_ref(ctx, payload: str) -> str | None:
    """Return a CID for --payload: pass-through for CIDs, `ipfs add` for files."""
    if _is_cid(payload):
        return payload
    path = Path(payload)
    if not path.is_file():
        abort(None, f"--payload must be an IPFS CID or a local file path (got: {payload})")
        return None
    ipfs_api = _resolve_ipfs_api({})
    if not _daemon_available(ipfs_api):
        abort(None, f"No local island IPFS daemon reachable at {ipfs_api} — cannot upload payload")
        return None
    cid = _ipfs_add_file(ipfs_api, path)
    if not cid:
        abort(None, f"IPFS add failed for {path}")
        return None
    info(f"Payload uploaded: {cid}")
    return cid


def _parse_max_price(max_price: str) -> Decimal:
    """Parse --max-price as a positive AIT amount or abort."""
    try:
        max_price_ait = Decimal(str(max_price))
    except (ArithmeticError, TypeError, ValueError):
        error(f"Invalid --max-price: {max_price}")
        raise click.Abort() from None
    if max_price_ait <= 0:
        error("--max-price must be positive")
        raise click.Abort()
    return max_price_ait


def _settlement_wallet(client: AITBCHTTPClient, config, ctx, rpc_url: str) -> str | None:
    """Resolve the escrow settlement wallet, or None when none is configured.

    The coordinator settles through its configured blockchain RPC's node
    wallet. Ask the coordinator first (correct on any node); then the local
    RPC's /health node_wallet (the custody address the chain validates the
    lock `to` against). HUB_PROPOSER_ID — the consensus proposer id, a
    different account — is only a warned last resort (#455).
    """
    settlement_wallet = None
    try:
        esc_conf = client.get("/v1/tasks/escrow-config")
        if isinstance(esc_conf, dict) and esc_conf.get("settlement_wallet"):
            settlement_wallet = str(esc_conf["settlement_wallet"])
    # coordinator probe is best-effort; local fallbacks follow
    except Exception as e:  # noqa: BLE001
        logger.debug("escrow-config probe failed: %s", type(e).__name__)
    if not settlement_wallet:
        from ..utils.escrow import get_node_wallet

        try:
            settlement_wallet = get_node_wallet(ctx, rpc_url)
        # get_node_wallet may abort(); fail-open to proposer fallback
        except Exception as e:  # noqa: BLE001
            logger.debug("node wallet lookup failed, using fallback: %s", type(e).__name__)
            settlement_wallet = None
    if not settlement_wallet:
        settlement_wallet = getattr(config, "hub_proposer_id", None) or None
        if settlement_wallet:
            warning(
                "Using HUB_PROPOSER_ID as escrow destination — it is the consensus proposer, "
                "not the node wallet; the settlement chain may reject the lock"
            )
    return settlement_wallet


def _buyer_signing(
    ctx,
    client: AITBCHTTPClient,
    buyer_agent: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
) -> tuple[str, str, tuple[str, str] | None, str | None, str]:
    """Load the buyer wallet and derive the signing material for this hire.

    Returns (buyer_address, private_key, signing, signing_key, buyer_agent).
    ``buyer_agent=None`` resolves the agent bound to the signing wallet (see
    :func:`_resolve_buyer_agent`). The same wallet signs every negotiation
    envelope (doc §4) and the X-Agent-* inbox-poll headers. ``--no-sign``
    keeps the unsigned behaviour for coordinators still running with
    AGENT_MSG_SIGNATURE_MODE=disabled.
    """
    buyer_address, private_key, _ = load_wallet_for_payment(
        ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
    )
    if not private_key:
        error("Escrow lock requires a buyer wallet with a private key")
        raise click.Abort()

    signing = (buyer_address, private_key) if sign else None
    signing_key = private_key if sign else None
    explicit_agent = buyer_agent
    buyer_agent = _resolve_buyer_agent(client, buyer_agent, buyer_address)
    if signing is not None:
        # Soft check only: the coordinator still accepts while advisory, and a
        # registry lookup failure must not block the escrowed hire. Implicit
        # buyer agents self-register when unauthenticated (#2983/#2979).
        binding_note = _ensure_buyer_agent_binding(
            client, buyer_agent, buyer_address, private_key, auto_register=explicit_agent is None
        )
        if binding_note:
            warning(f"{binding_note} — signed requests may be rejected once the coordinator enforces")
    return buyer_address, private_key, signing, signing_key, buyer_agent


# service_types whose provider-side endpoints sit behind the paid shop gate
# (#803): whisper ``/transcribe`` and ffmpeg ``/process`` require the
# X-Access-Key/X-Access-Secret/X-Job-Id triple verified against a market job
# token. ollama/ipfs handlers do not.
_SHOP_GATED_SERVICE_TYPES = frozenset({"whisper", "ffmpeg"})


def _agent_task_shop_token(service_type: str) -> dict[str, str]:
    """Mint the shop-gate credential triple for gated service types (#2743).

    Paid shop endpoints verify ``X-Access-Key``/``X-Access-Secret`` against
    ``GET /v1/market/access/{key}`` and bind ``X-Job-Id`` to that market job
    — a token only the buyer-side CLI can register (``POST /v1/market/jobs``).
    ``ai submit`` does the same for ``type=transcribe`` (#2316/#2322); the
    agent-task TaskRequest needs the identical triple in its content or the
    provider's whisper/ffmpeg call 401s and the paid task fails.

    The market job id must be minted *before* the ESCROW_LOCK is signed:
    the #2326 alias binding requires the lock payload to name the market
    job (``payload.market_job_id``), so the id is generated here and
    threaded into ``create_signed_escrow_lock`` — the same ordering
    ``ai submit`` uses (#2322). Returns ``{}`` for ungated types.
    """
    if service_type not in _SHOP_GATED_SERVICE_TYPES:
        return {}
    import secrets

    return {
        "market_job_id": f"ataskmkt_{uuid.uuid4().hex[:16]}",
        "access_key": secrets.token_urlsafe(16),
        "access_secret": secrets.token_urlsafe(32),
    }


def _register_agent_task_shop_token(
    ctx: click.Context,
    token: dict[str, str],
    service_type: str,
    task_id: str,
    buyer_address: str,
    provider_wallet: str,
    amount: Decimal,
    model: str | None,
    private_key: str,
) -> dict[str, str]:
    """Register the minted token as a market job bound to the task escrow (#2743).

    The market job id stays distinct from ``task_id`` (the on-chain
    ESCROW_LOCK key) exactly like ``ai submit``: it is a pure token record
    whose ``payload.escrow_job_id`` alias binds it to the atask escrow —
    the #2326 buyer-wallet signature covers that binding. Returns the
    content fields to merge into the TaskRequest, or ``{}`` when ``token``
    is empty / registration fails (the shop's own 401 remains the refusal).
    """
    if not token:
        return {}
    from .market.jobs import _register_paid_market_job, _shop_gate_offer

    # #4450: the token must name the provider's offer — verify answers
    # provider_address/service_type/model from the offer's service row, so
    # an offerless registration mints a token the shop gate 403s. The task
    # flow learns its offer only at quote time, so resolve the provider's
    # live listing for this service_type now.
    offer = _shop_gate_offer(
        provider_address=provider_wallet,
        service_type=service_type,
        model=model,
    )
    registered = _register_paid_market_job(
        ctx,
        token["market_job_id"],
        offer or {"model": model or ""},
        buyer_address,
        provider_wallet,
        service_type,
        amount,
        access_key=token["access_key"],
        access_secret=token["access_secret"],
        escrow_job_id=task_id,
        signer_key=private_key,
        token_only=True,
    )
    if registered is None:
        return {}
    return {
        "access_key": token["access_key"],
        "access_secret": token["access_secret"],
        "access_job_id": token["market_job_id"],
    }


def _submit_task(
    ctx,
    client: AITBCHTTPClient,
    rpc_url: str,
    task_id: str,
    service_type: str,
    model: str | None,
    payload_ref: str,
    to_agent: str,
    buyer_agent: str,
    buyer_address: str,
    provider_wallet: str,
    max_price_ait: Decimal,
    private_key: str,
    settlement_wallet: str,
    timeout_seconds: float,
    signing_key: str | None = None,
    market_job_id: str | None = None,
) -> str:
    """Build the signed escrow lock and POST /v1/tasks/submit; return the escrow id."""
    from ..utils.escrow import create_signed_escrow_lock

    try:
        lock_tx, lock_signature = create_signed_escrow_lock(
            ctx,
            rpc_url,
            task_id,
            buyer_address,
            provider_wallet,
            max_price_ait,
            private_key,
            node_wallet=settlement_wallet,
            market_job_id=market_job_id,
            payload_ref=payload_ref,
        )
    except _OPS_ERRORS as e:
        error(f"Failed to build escrow lock transaction: {e}")
        raise click.Abort() from e

    amount_units = ait_to_units(max_price_ait)
    submit_payload = {
        "task_data": {
            "task_id": task_id,
            "service_type": service_type,
            "model": model,
            "payload_ref": payload_ref,
            "to_agent": to_agent,
            "buyer_agent": buyer_agent,
        },
        "priority": "normal",
        "payment": {
            "requester": buyer_address,
            "agent": provider_wallet,
            "amount": amount_units,
            "timeout_seconds": timeout_seconds,
            # Same shape market escrow uses: signature embedded in the tx.
            "lock_tx": {**lock_tx, "signature": lock_signature},
            "lock_signature": lock_signature,
        },
    }
    # Enforce mode requires a resolvable principal; the buyer's X-Agent-* signed
    # headers carry the same wallet that signs the escrow lock and envelopes.
    # #3425: the signature binds the exact wire body — ``requests`` serializes
    # ``json=`` with ``json.dumps(..., allow_nan=False)``, so sign those bytes.
    headers = (
        signed_request_headers(
            buyer_agent,
            signing_key,
            method="POST",
            path="/v1/tasks/submit",
            body=json.dumps(submit_payload, allow_nan=False),
        )
        if signing_key
        else None
    )
    try:
        submission = client.post(
            "/v1/tasks/submit",
            headers=headers,
            json=submit_payload,
        )
    except _OPS_ERRORS as e:
        # #2738: a 502 here can still leave a persisted escrow (and sometimes a
        # sealed on-chain lock) behind. Look the task up before aborting so the
        # operator sees the real state instead of "nothing happened".
        escrow_state = None
        try:
            escrow_state = _task_escrow(client, task_id, buyer_agent, signing_key)
        except _OPS_ERRORS:
            escrow_state = None
        detail = http_error_detail(e) or str(e)
        status = http_response_status(e)
        answered = f"HTTP {status}" if status is not None else "a network error"
        if escrow_state:
            warning(
                f"Submit for task {task_id} failed ({answered}) but an escrow already exists "
                f"(escrow_id={escrow_state.get('escrow_id')} status={escrow_state.get('escrow_status')}). "
                "Do not re-hire blindly — inspect with `agent-task status` and resubmit the same "
                "task_id only if the escrow is still unresolved."
            )
        error(f"Task submission failed for {task_id}: {detail}")
        raise click.Abort() from e
    escrow_id = submission.get("escrow_id") if isinstance(submission, dict) else None
    if not escrow_id:
        error(f"Task submitted but no escrow was created — is TASK_PAYMENT_ESCROW_ENABLED on the coordinator? {submission}")
        raise click.Abort()
    return cast(str, escrow_id)


_RESULT_MAX_BYTES = 64 * 1024 * 1024


def _valid_result_ref(result_ref: object) -> str:
    """Bare-CID gate shared by both result fetch paths (#1971/#1939)."""
    import re as _re

    if not isinstance(result_ref, str) or not _re.fullmatch(r"[A-Za-z0-9]{1,256}", result_ref):
        error(f"Refusing malformed result_ref from provider: {result_ref!r}")
        raise click.Abort()
    return result_ref


# #2967: the local swarm read is the fast path when the buyer↔provider
# bitswap leg works — but when it is broken the read hangs to whatever
# timeout we set, so the fuse is short and the control-plane fallback
# takes over. 20s mirrors the miner executor's payload fuse (#2955).
_RESULT_LOCAL_FUSE_SECONDS = 20


def _fetch_result_capped(ipfs_api: str, result_ref: object, fuse: int = _RESULT_LOCAL_FUSE_SECONDS) -> bytes:
    """Fetch a provider-named result from the local Kubo daemon (#1971).

    result_ref is provider-controlled and Kubo resolves cat args as IPFS
    *paths*, so only a bare alphanumeric CID may reach the daemon (same gate as
    the miner's payload_ref check, #1939); the read is streamed and size-capped.
    Raises on failure — callers decide whether a fallback path exists.
    """
    import requests as _requests

    cid = _valid_result_ref(result_ref)
    with _requests.post(f"{ipfs_api}/api/v0/cat", params={"arg": cid}, timeout=(5, fuse), stream=True) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > _RESULT_MAX_BYTES:
                raise ValueError(f"result exceeds {_RESULT_MAX_BYTES} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def _fetch_result_via_coordinator(
    client: AITBCHTTPClient,
    task_id: str,
    agent_id: str,
    signing_key: str | None,
    result_ref: str | None = None,
) -> bytes:
    """Fetch the result through the coordinator's party-scoped proxy (#2967).

    The proxy streams the task's recorded result CID from the hub island
    daemon — the propagation-independent path when the direct buyer↔provider
    bitswap leg is broken. Signed with the same ``X-Agent-*`` headers as the
    inbox poll; the read is streamed and capped exactly like the local cat.
    #3138: ``result_ref`` is sent as ``?expect=`` so the proxy refuses to
    substitute a different escrow-bound ref, and the echoed served-ref
    header is asserted when present.
    """
    import requests as _requests

    headers = dict(client.headers or {})
    if signing_key:
        headers.update(signed_request_headers(agent_id, signing_key, method="GET", path=f"/v1/tasks/{task_id}/result"))
    params = {"expect": result_ref} if result_ref else None
    url = f"{client.base_url}/v1/tasks/{task_id}/result"
    with _requests.get(url, headers=headers, params=params, timeout=(5, 120), stream=True) as resp:
        resp.raise_for_status()
        served_ref = resp.headers.get("X-Aitbc-Served-Ref")
        if result_ref and served_ref and served_ref != result_ref:
            raise ValueError(f"coordinator proxy served ref {served_ref}, expected {result_ref}")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > _RESULT_MAX_BYTES:
                raise ValueError(f"result exceeds {_RESULT_MAX_BYTES} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def _post_software_job_record(
    config,
    *,
    job_id: str,
    offer_id: str,
    buyer_address: str,
    provider_address: str,
    result_hash: str,
    actual_cost_ait: str,
    private_key: str,
) -> str | None:
    """Post the buyer-signed ``software_job`` completion record; return its tx hash (#3080).

    Same GPU_MARKET record shape the market job flow seals
    (``market/jobs.py:_software_job_tx_hash``): the chain's escrow release
    verifies ``job_tx_hash`` resolves to a sealed record whose sender is the
    escrow buyer and whose payload binds this job's buyer/provider and a
    ``result_hash``. ``actual_cost`` carries the accepted quote — the
    coordinator caps the release at it, so it must be the price the buyer
    agreed in ``task_accept``, not the lock maximum.
    """
    from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

    from .market import get_chain_id, get_next_nonce
    from .market.jobs import _record_job_on_chain

    job_data = {
        "from": buyer_address,
        "to": "0x0000000000000000000000000000000000000000",
        "amount": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": get_next_nonce(buyer_address),
        "type": "GPU_MARKET",
        "chain_id": get_chain_id(),
        "payload": {
            "action": "software_job",
            "job_id": job_id,
            "offer_id": offer_id or "",
            "buyer_address": buyer_address,
            "provider_address": provider_address or buyer_address,
            "result_hash": result_hash,
            "actual_duration_minutes": 0.0,
            "actual_cost": actual_cost_ait,
            "status": "completed",
            "completed_at": datetime.now(UTC).isoformat(),
        },
    }
    return _record_job_on_chain(config, job_data, private_key)


def _attest_task_result(
    client: AITBCHTTPClient,
    config,
    *,
    buyer_agent: str,
    provider_agent: str,
    task_id: str,
    result_hash: str,
    actual_cost_ait: str,
    offer_id: str,
    buyer_address: str,
    provider_wallet: str,
    private_key: str,
    signing: tuple[str, str] | None,
) -> bool:
    """Seal the buyer's software_job record and send ``task_attest`` (#3080).

    The provider cannot release an on-chain escrow without this attestation;
    returns True when the record sealed AND the message was delivered.
    """
    job_tx_hash = _post_software_job_record(
        config,
        job_id=task_id,
        offer_id=offer_id,
        buyer_address=buyer_address,
        provider_address=provider_wallet,
        result_hash=result_hash,
        actual_cost_ait=actual_cost_ait,
        private_key=private_key,
    )
    if not job_tx_hash:
        warning(f"Could not seal the software_job attestation for {task_id} — the escrow will refund on expiry")
        return False
    info(f"Buyer attestation sealed on-chain: {job_tx_hash}")
    sent = _send_task_message(
        client,
        buyer_agent,
        provider_agent,
        "task_attest",
        {"task_id": task_id, "job_tx_hash": job_tx_hash, "result_hash": result_hash},
        signing=signing,
    )
    if sent is None:
        # #3085: the sealed record alone is enough — the coordinator's
        # attestation sweep discovers it on-chain and releases the escrow
        # even when this message never reaches the provider.
        info(
            f"task_attest for {task_id} was not delivered — the coordinator attestation sweep still releases on the sealed record"
        )
    return sent is not None


def _maybe_attest_task_result(
    client: AITBCHTTPClient,
    config,
    *,
    buyer_agent: str,
    provider_agent: str,
    task_id: str,
    result: dict[str, Any],
    accepted_price: Decimal | None,
    max_price_ait: Decimal,
    offer_id: str | None,
    buyer_address: str,
    provider_wallet: str,
    private_key: str | None,
    signing: tuple[str, str] | None,
    signing_key: str | None = None,
    verify_attempts: int = 1,
    verify_retry_seconds: float = 10.0,
) -> bool:
    """#3080 (CRIT-1): seal the buyer's software_job record and send
    ``task_attest`` for a successful result so the provider can release the
    on-chain escrow. Without a signing key there is nothing to attest with;
    the escrow refunds on expiry instead of paying out unverified work.

    #3138 (AUDIT-IPFS-1): attestation is the payment trigger, so it now
    requires the review it claims to prove — the result bytes are fetched
    and ``result_hash`` recomputed first. A provider that cannot produce
    matching bytes does not get paid; the escrow refunds on expiry.

    #4624: returns True when the attestation went out. ``verify_attempts``
    retries the fetch+hash check — the result CID can still be propagating
    when ``task_result`` lands, and a one-shot check used to skip
    attestation entirely (escrow stayed locked until a manual
    ``agent-task attest``). Retries stop at the first verified fetch; the
    seal itself still happens exactly once.
    """
    if result.get("status") != "success" or not result.get("result_hash"):
        return False
    if not private_key:
        warning(
            "No buyer signing key (--no-sign or wallet without key) — cannot attest the result; "
            "the escrow will refund on expiry instead of releasing payment"
        )
        return False
    verified = False
    reason = ""
    for attempt in range(max(1, verify_attempts)):
        verified, reason = _result_verified_for_attestation(client, task_id, buyer_agent, signing_key, result)
        if verified:
            break
        if attempt + 1 < verify_attempts:
            info(f"Result verification attempt {attempt + 1} failed ({reason}) — retrying in {verify_retry_seconds}s")
            time.sleep(verify_retry_seconds)
    if not verified:
        warning(
            f"Result for task {task_id} failed verification ({reason}) — NOT attesting; "
            "the escrow will refund on expiry instead of releasing payment"
        )
        return False
    attested_cost = str(accepted_price if accepted_price is not None else max_price_ait)
    return _attest_task_result(
        client,
        config,
        buyer_agent=buyer_agent,
        provider_agent=provider_agent,
        task_id=task_id,
        result_hash=str(result["result_hash"]),
        actual_cost_ait=attested_cost,
        offer_id=offer_id or "",
        buyer_address=buyer_address,
        provider_wallet=provider_wallet,
        private_key=private_key,
        signing=signing,
    )


def _wait_for_task_result(
    ctx,
    client: AITBCHTTPClient,
    config,
    buyer_agent: str,
    to_agent: str,
    task_id: str,
    escrow_id: str,
    max_price_ait: Decimal,
    signing: tuple[str, str] | None,
    signing_key: str | None,
    wait_seconds: float,
    provider_wallet: str,
    buyer_address: str,
    private_key: str,
) -> None:
    """Poll the buyer inbox: auto-accept an affordable quote, attest the result, report it."""
    deadline = time.time() + wait_seconds
    accepted = False
    accepted_price: Decimal | None = None
    offer_id: str | None = None
    while time.time() < deadline:
        found = _find_task_messages(_inbox(client, buyer_agent, signing_key=signing_key), task_id)
        if "task_reject" in found:
            abort(ctx, f"Provider rejected the task: {found['task_reject'].get('reason', '')}")
        if not accepted and "task_quote" in found:
            quote = found["task_quote"]
            try:
                quoted = Decimal(str(quote.get("price", "0")))
            except (ArithmeticError, TypeError, ValueError):
                quoted = max_price_ait
            if quoted <= max_price_ait:
                info(f"Quote received: {quoted} AIT — accepting")
                _send_task_message(
                    client,
                    buyer_agent,
                    to_agent,
                    "task_accept",
                    {"task_id": task_id, "escrow_id": escrow_id, "offer_id": quote.get("offer_id")},
                    signing=signing,
                )
                accepted = True
                accepted_price = quoted
                offer_id = str(quote.get("offer_id") or "") or None
            else:
                warning(f"Quote {quoted} exceeds max price — leaving escrow to expire")
                return
        if "task_result" in found:
            result = found["task_result"]
            paid = found.get("task_paid", {})
            success(f"Task {task_id} finished: {result.get('status')}")
            # #4624: the result CID can still be propagating when task_result
            # lands — give the verify+attest step a bounded retry budget
            # drawn from the remaining wait window instead of a one-shot
            # check that silently skipped attestation and left the escrow
            # locked.
            remaining = max(0.0, deadline - time.time())
            verify_attempts = 1 + min(9, int(remaining // 15))
            attested = _maybe_attest_task_result(
                client,
                config,
                buyer_agent=buyer_agent,
                provider_agent=to_agent,
                task_id=task_id,
                result=result,
                accepted_price=accepted_price,
                max_price_ait=max_price_ait,
                offer_id=offer_id,
                buyer_address=buyer_address,
                provider_wallet=provider_wallet,
                private_key=private_key,
                signing=signing,
                signing_key=signing_key,
                verify_attempts=verify_attempts,
            )
            if result.get("status") == "success" and not attested:
                warning(
                    f"Attestation for {task_id} did not complete — the escrow stays locked until "
                    f"`aitbc agent-task attest --task-id {task_id}` seals it (or it refunds on expiry)"
                )
            # #2955: a failed task refunds through the provider-signed fail
            # path (or the timeout sweeper as a backstop) — surface the
            # escrow state so the buyer sees where the money is without a
            # separate `agent-task status` call.
            escrow_state: dict[str, Any] = {}
            try:
                escrow = _task_escrow(client, task_id, buyer_agent, signing_key)
                if escrow:
                    escrow_state = {
                        "escrow_status": escrow.get("escrow_status"),
                        "tx_hash_refund": escrow.get("tx_hash_refund"),
                        "tx_hash_release": escrow.get("tx_hash_release"),
                    }
            except _OPS_ERRORS:
                escrow_state = {}
            output(
                {
                    "task_id": task_id,
                    "status": result.get("status"),
                    "result_ref": result.get("result_ref"),
                    "result_hash": result.get("result_hash"),
                    "attested": attested,
                    "tx_hash": paid.get("tx_hash"),
                    **escrow_state,
                },
                ctx.obj.get("output_format", "table"),
            )
            return
        time.sleep(5)
    warning(f"Timed out waiting for result after {wait_seconds}s — escrow will refund on expiry")
    output({"task_id": task_id, "escrow_id": escrow_id, "status": "waiting"}, ctx.obj.get("output_format", "table"))


def _try_retrieve_result_bytes(
    client: AITBCHTTPClient,
    task_id: str,
    buyer_agent: str,
    signing_key: str | None,
    result_ref: str,
) -> tuple[bytes | None, str, str | None]:
    """Non-aborting variant of ``_retrieve_result_bytes`` (#3138).

    Returns ``(data, served_by, error)`` — the attestation gate needs the
    failure as a value, not a ``click.Abort`` that would kill the wait loop.
    """
    ipfs_api = _resolve_ipfs_api({})
    data: bytes | None = None
    served_by = ""
    local_error: Exception | None = None
    if _daemon_available(ipfs_api):
        try:
            data = _fetch_result_capped(ipfs_api, result_ref)
            served_by = "local-swarm"
        except _OPS_ERRORS as e:
            local_error = e
    if data is None:
        try:
            data = _fetch_result_via_coordinator(client, task_id, buyer_agent, signing_key, result_ref=result_ref)
            served_by = "coordinator-proxy"
        except _OPS_ERRORS as e:
            if local_error is not None:
                return None, "", f"local swarm failed ({local_error}); proxy failed ({e})"
            return None, "", f"proxy failed ({e})"
    return data, served_by, None


def _retrieve_result_bytes(
    client: AITBCHTTPClient,
    task_id: str,
    buyer_agent: str,
    signing_key: str | None,
    result_ref: str,
) -> tuple[bytes, str]:
    """Fetch result bytes: local swarm fast path, coordinator-proxy fallback (#2967).

    The local swarm read is the fast path when the buyer↔provider bitswap
    leg works; when it is broken (or no local daemon runs at all) the
    coordinator's party-scoped proxy serves the same bytes over the
    authenticated control plane after a short fuse. result_hash verification
    at the call site is path-independent. Returns ``(data, served_by)``;
    aborts when both paths fail.
    """
    data, served_by, fetch_error = _try_retrieve_result_bytes(client, task_id, buyer_agent, signing_key, result_ref)
    if data is None:
        error(f"Could not fetch result {result_ref}: {fetch_error}")
        raise click.Abort() from None
    return data, served_by


def _result_verified_for_attestation(
    client: AITBCHTTPClient,
    task_id: str,
    buyer_agent: str,
    signing_key: str | None,
    result: dict[str, Any],
) -> tuple[bool, str]:
    """#3138 (AUDIT-IPFS-1 CRIT): the buyer-review gate, made real.

    Attestation releases escrowed funds, so it may only follow an actual
    review: fetch the result bytes and recompute ``result_hash``. Returns
    ``(ok, reason)`` — ``reason`` is empty on success.
    """
    result_ref = result.get("result_ref")
    expected = result.get("result_hash")
    if not result_ref or not expected:
        return False, "task_result carries no result_ref/result_hash to verify against"
    data, _served_by, fetch_error = _try_retrieve_result_bytes(client, task_id, buyer_agent, signing_key, str(result_ref))
    if data is None:
        return False, f"result fetch failed: {fetch_error}"
    actual = hashlib.sha256(data).hexdigest()
    if actual != str(expected):
        return False, f"sha256 mismatch — result_hash={expected}, fetched bytes hash to {actual}"
    return True, ""


@click.group(
    name="agent-task",
    epilog="""Examples:

  aitbc agent-task hire --to-agent aitbc-miner-1 --service-type whisper --payload ./audio.wav --max-price 0.05

  aitbc agent-task status --task-id <id>

  aitbc agent-task result --task-id <id> --out transcript.json""",
)
def agent_task():
    """Hire provider agents for paid tasks (agent-to-agent delegation)."""
    pass


@agent_task.command()
@click.option("--to-agent", "to_agent", required=True, help="Provider agent ID (registry)")
@click.option("--service-type", required=True, help="Service to run (whisper, ffmpeg, ollama, ipfs)")
@click.option("--model", default=None, help="Model/variant (e.g. base, llama3.2:3b)")
@click.option("--payload", "payload", required=True, help="Task input: IPFS CID or local file path")
@click.option("--max-price", "max_price", required=True, help="Maximum price in AIT")
@click.option("--wallet", "wallet_name", default=None, help="Buyer wallet name (signs the escrow lock)")
@wallet_password_options
@click.option("--from-agent", "from_agent", default=None, help="Buyer agent ID (default: $AGENT_ID or buyer-<hostname>)")
@click.option("--timeout", "timeout_seconds", type=float, default=1800.0, show_default=True, help="Escrow timeout in seconds")
@click.option("--wait/--no-wait", default=True, show_default=True, help="Wait for the task result")
@click.option("--wait-seconds", type=float, default=900.0, show_default=True, help="Max time to wait for a result")
@click.option(
    "--sign/--no-sign",
    default=True,
    show_default=True,
    help="Sign negotiation envelopes and inbox polls with the buyer wallet",
)
@click.option("--coordinator-url", default=None, help="Agent coordinator URL (default: $AGENT_COORDINATOR_URL or hub)")
@click.pass_context
def hire(
    ctx,
    to_agent: str,
    service_type: str,
    model: str | None,
    payload: str,
    max_price: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    from_agent: str | None,
    timeout_seconds: float,
    wait: bool,
    wait_seconds: float,
    sign: bool,
    coordinator_url: str | None,
):
    """Hire a provider agent: escrow locks on-chain, task runs, result returns as a CID."""
    config = get_config()
    base_url = _coordinator_url(ctx, coordinator_url)
    client = AITBCHTTPClient(
        base_url=base_url,
        timeout=30,
        **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, get_config().api_key),
    )
    max_price_ait = _parse_max_price(max_price)

    # 1. Payload → CID on the buyer's island daemon.
    payload_ref = _resolve_payload_ref(ctx, payload)
    if not payload_ref:
        raise click.Abort()

    # 2. Buyer wallet + signing material — resolved before the provider
    #    lookup because the registry read is principal-gated (#2431) and
    #    the X-Agent-* headers need the buyer agent + key.
    buyer_address, private_key, signing, signing_key, buyer_agent = _buyer_signing(
        ctx, client, _explicit_buyer_agent(from_agent), wallet_name, password, password_file, password_stdin, sign
    )

    # 3. Provider wallet from the agent registry, read as the buyer agent.
    provider_wallet = _resolve_provider_wallet(client, to_agent, signing_agent_id=buyer_agent, signing_key=signing_key)
    if not provider_wallet:
        raise click.Abort()

    # 4. Settlement wallet: see _settlement_wallet for the lookup order.
    rpc_url = _get_blockchain_rpc_url(config)
    settlement_wallet = _settlement_wallet(client, config, ctx, rpc_url)
    if not settlement_wallet:
        error(
            "No escrow settlement wallet available — coordinator /v1/tasks/escrow-config unreachable and HUB_PROPOSER_ID unset"
        )
        raise click.Abort()

    task_id = f"atask_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"

    # 5a. Shop-gate token for gated service types (#2743): the market job id
    # must be minted before the ESCROW_LOCK is signed — the #2326 alias
    # binding requires the lock payload to name it (``payload.market_job_id``),
    # same ordering ``ai submit`` uses (#2322). Registration happens after the
    # escrow locks; a failure degrades to the shop's own 401.
    shop_token = _agent_task_shop_token(service_type)

    # 5a. Register the shop-gate token BEFORE the escrow locks (#4450): the
    # market refuses a token that names no resolvable offer (422), and a
    # gated task without a verifiable token can only fail at the provider —
    # surface that here instead of locking escrow for a doomed task. The
    # registration still only needs ``task_id`` (the on-chain escrow key),
    # which is known pre-lock; ``payload.escrow_job_id`` + the #2326 buyer
    # signature bind it exactly as before.
    shop_access = _register_agent_task_shop_token(
        ctx,
        shop_token,
        service_type,
        task_id,
        buyer_address,
        provider_wallet,
        max_price_ait,
        model,
        private_key,
    )
    if shop_token and not shop_access:
        abort(
            ctx,
            "shop access token registration failed — the provider's gated endpoint would refuse "
            "the task; escrow was not locked. Check market connectivity and the provider's offer.",
        )

    # 5. Submit task + payment: the coordinator locks the escrow on-chain.
    escrow_id = _submit_task(
        ctx,
        client,
        rpc_url,
        task_id,
        service_type,
        model,
        payload_ref,
        to_agent,
        buyer_agent,
        buyer_address,
        provider_wallet,
        max_price_ait,
        private_key,
        settlement_wallet,
        timeout_seconds,
        signing_key,
        market_job_id=shop_token.get("market_job_id"),
    )
    success(f"Task {task_id} submitted — escrow {escrow_id} locked on-chain ({max_price_ait} AIT)")

    # 6. Send the TaskRequest negotiation message.
    request_msg = {
        "task_id": task_id,
        "service_type": service_type,
        "model": model,
        "payload_ref": payload_ref,
        "max_price": str(max_price_ait),
        "deadline": None,
        "escrow_id": escrow_id,
        **shop_access,
    }
    if not _send_task_message(client, buyer_agent, to_agent, "task_request", request_msg, signing=signing):
        error("Escrow is locked but TaskRequest delivery failed — use `agent-task status` to inspect")
        raise click.Abort()
    info(f"TaskRequest sent to {to_agent}")

    if not wait:
        output(
            {"task_id": task_id, "escrow_id": escrow_id, "payload_ref": payload_ref},
            ctx.obj.get("output_format", "table"),
        )
        return

    # 7. Wait for quote → auto-accept → attest result → provider releases.
    _wait_for_task_result(
        ctx,
        client,
        config,
        buyer_agent,
        to_agent,
        task_id,
        escrow_id,
        max_price_ait,
        signing,
        signing_key,
        wait_seconds,
        provider_wallet,
        buyer_address,
        private_key,
    )


@agent_task.command()
@click.option("--task-id", "task_id", required=True, help="Task identifier")
@click.option("--from-agent", "from_agent", default=None, help="Buyer agent ID (default: $AGENT_ID or buyer-<hostname>)")
@click.option("--wallet", "wallet_name", default=None, help="Wallet signing the inbox poll (default: $AITBC_DEFAULT_WALLET)")
@wallet_password_options
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign the inbox poll when a wallet is configured")
@click.option("--coordinator-url", default=None, help="Agent coordinator URL")
@click.pass_context
def status(
    ctx,
    task_id: str,
    from_agent: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
    coordinator_url: str | None,
):
    """Show escrow state and negotiation progress for a task."""
    base_url = _coordinator_url(ctx, coordinator_url)
    client = AITBCHTTPClient(
        base_url=base_url,
        timeout=15,
        **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, get_config().api_key),
    )
    signing_key = None
    wallet_address = None
    if sign:
        wallet = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if wallet:
            wallet_address, signing_key = wallet
    buyer_agent = _resolve_buyer_agent(client, from_agent, wallet_address)

    escrow: dict[str, Any] | None = None
    try:
        escrow = _task_escrow(client, task_id, buyer_agent, signing_key)
    except _OPS_ERRORS as e:
        warning(f"Escrow lookup failed: {e}")

    found = _find_task_messages(_inbox(client, buyer_agent, signing_key=signing_key), task_id)
    output(
        {
            "task_id": task_id,
            "task_kind": job_kind(task_id),
            "escrow": escrow,
            "negotiation": dict(found.items()),
        },
        ctx.obj.get("output_format", "table"),
        title=f"Agent task {task_id}",
    )


@agent_task.command()
@click.option("--task-id", "task_id", required=True, help="Task identifier")
@click.option("--out", "out_path", default=None, help="Output file path (default: print to stdout)")
@click.option("--from-agent", "from_agent", default=None, help="Buyer agent ID")
@click.option("--wallet", "wallet_name", default=None, help="Wallet signing the inbox poll (default: $AITBC_DEFAULT_WALLET)")
@wallet_password_options
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign the inbox poll when a wallet is configured")
@click.option("--coordinator-url", default=None, help="Agent coordinator URL")
@click.pass_context
def result(
    ctx,
    task_id: str,
    out_path: str | None,
    from_agent: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
    coordinator_url: str | None,
):
    """Fetch a finished task's result payload from island IPFS."""
    base_url = _coordinator_url(ctx, coordinator_url)
    client = AITBCHTTPClient(
        base_url=base_url,
        timeout=15,
        **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, get_config().api_key),
    )
    signing_key = None
    wallet_address = None
    if sign:
        wallet = load_signing_wallet(
            ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if wallet:
            wallet_address, signing_key = wallet
    buyer_agent = _resolve_buyer_agent(client, from_agent, wallet_address)

    found = _find_task_messages(_inbox(client, buyer_agent, signing_key=signing_key), task_id)
    task_result = found.get("task_result")
    if not task_result or not task_result.get("result_ref"):
        error(f"No result for task {task_id} yet (status: {task_result.get('status') if task_result else 'pending'})")
        raise click.Abort()

    result_ref = task_result["result_ref"]
    _valid_result_ref(result_ref)
    data, served_by = _retrieve_result_bytes(client, task_id, buyer_agent, signing_key, result_ref)
    if served_by == "coordinator-proxy":
        info("Result served by the coordinator proxy (local swarm path unavailable)")
    expected = task_result.get("result_hash")
    actual = hashlib.sha256(data).hexdigest()
    if expected and expected != actual:
        # #3138: a mismatched fetch is NOT the attested result — presenting
        # it as such would let substituted bytes pass review. Refuse.
        error(
            f"Result hash mismatch: expected {expected}, fetched bytes hash to {actual}. "
            "The delivered bytes are not the provider-attested result — do not attest them."
        )
        raise click.Abort()
    if out_path:
        Path(out_path).write_bytes(data)
        success(f"Result written to {out_path} ({len(data)} bytes, sha256={actual[:16]}…)")
    else:
        try:
            click.echo(data.decode())
        except UnicodeDecodeError:
            click.echo(data.hex())


def _scan_attest_inbox(messages: list[dict[str, Any]], task_id: str) -> tuple[dict[str, Any] | None, Decimal | None, str]:
    """Find the task_result message plus the first task_quote's price/offer."""
    result_msg: dict[str, Any] | None = None
    quote_price: Decimal | None = None
    offer_id = ""
    for message in messages:
        mtype = str(message.get("message_type", ""))
        content = _message_content(message)
        if not content or content.get("task_id") != task_id:
            continue
        if mtype == "task_result" and result_msg is None:
            result_msg = message
        elif mtype == "task_quote" and quote_price is None:
            try:
                quote_price = Decimal(str(content.get("price", "0")))
            except (ArithmeticError, TypeError, ValueError):
                quote_price = None
            offer_id = str(content.get("offer_id") or "")
    return result_msg, quote_price, offer_id


def _resolve_attested_cost(escrow: dict[str, Any] | None, quote_price: Decimal | None) -> Decimal | None:
    """AIT cost to attest: the accepted quote, else the escrow lock in AIT."""
    if quote_price is not None:
        return quote_price
    from aitbc.utils.units import units_to_ait

    locked_units = int((escrow or {}).get("amount") or 0)
    return units_to_ait(locked_units) if locked_units > 0 else None


def _attest_cost_and_payee(
    client: AITBCHTTPClient,
    task_id: str,
    buyer_agent: str,
    signing_key: str | None,
    quote_price: Decimal | None,
) -> tuple[Decimal, str]:
    """Fetch the escrow once and resolve ``(actual_cost, provider_wallet)``.

    The attested cost caps the release and the software_job record must name
    the provider wallet — abort when either cannot be determined.
    """
    escrow: dict[str, Any] | None = None
    try:
        escrow = _task_escrow(client, task_id, buyer_agent, signing_key)
    except _OPS_ERRORS:
        escrow = None
    actual_cost = _resolve_attested_cost(escrow, quote_price)
    if actual_cost is None or actual_cost <= 0:
        error("Cannot determine the attested cost — no task_quote price or escrow amount found")
        raise click.Abort()
    provider_wallet = str((escrow or {}).get("agent") or "")
    if not provider_wallet:
        error(
            f"Cannot read the escrow payee for {task_id} — the software_job record must name the provider wallet; "
            "check --wallet matches the escrow buyer and retry"
        )
        raise click.Abort()
    return actual_cost, provider_wallet


@agent_task.command()
@click.option("--task-id", "task_id", required=True, help="Task identifier")
@click.option("--to-agent", "to_agent", default=None, help="Provider agent ID (default: sender of the task_result message)")
@click.option("--from-agent", "from_agent", default=None, help="Buyer agent ID (default: $AGENT_ID or wallet-bound)")
@click.option("--wallet", "wallet_name", default=None, help="Buyer wallet that signed the escrow lock")
@wallet_password_options
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign the task_attest envelope")
@click.option(
    "--allow-unverified",
    is_flag=True,
    default=False,
    help="Attest without fetching and hash-verifying the result bytes — "
    "only for content reviewed out-of-band; skips the #3138 review gate",
)
@click.option("--coordinator-url", default=None, help="Agent coordinator URL")
@click.pass_context
def attest(
    ctx,
    task_id: str,
    to_agent: str | None,
    from_agent: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    sign: bool,
    allow_unverified: bool,
    coordinator_url: str | None,
):
    """Attest a delivered task result so the provider can release the escrow (#3080).

    Needed when ``hire`` ran with ``--no-wait`` or the first attestation
    failed: seals the buyer-signed ``software_job`` record on-chain and sends
    ``task_attest`` to the provider. The record's ``actual_cost`` is the
    accepted quote (from the task_quote message), which caps the release.
    """
    config = get_config()
    base_url = _coordinator_url(ctx, coordinator_url)
    client = AITBCHTTPClient(
        base_url=base_url,
        timeout=30,
        **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, config.api_key),
    )
    buyer_address, private_key, _ = load_wallet_for_payment(
        ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
    )
    if not private_key:
        error("Attestation requires the buyer wallet's private key (the escrow lock signer)")
        raise click.Abort()
    signing_key = private_key if sign else None
    buyer_agent = _resolve_buyer_agent(client, from_agent, buyer_address)

    # Find the task_result (and task_quote for the accepted price) in the
    # buyer inbox; the result message's sender is the provider agent id.
    result_msg, quote_price, offer_id = _scan_attest_inbox(_inbox(client, buyer_agent, signing_key=signing_key), task_id)
    if result_msg is None:
        error(f"No task_result for {task_id} in the {buyer_agent} inbox yet")
        raise click.Abort()
    result = _message_content(result_msg) or {}
    if result.get("status") != "success" or not result.get("result_hash"):
        error(f"Task {task_id} has no successful result to attest (status={result.get('status')})")
        raise click.Abort()
    provider_agent = to_agent or str(result_msg.get("sender") or "")
    if not provider_agent:
        error("Cannot determine the provider agent — pass --to-agent")
        raise click.Abort()

    # #3138 (AUDIT-IPFS-1): attestation releases escrowed funds — it requires
    # the review it claims to prove. Fetch the result and recompute
    # result_hash; --allow-unverified is the explicit out-of-band escape.
    if not allow_unverified:
        verified, reason = _result_verified_for_attestation(client, task_id, buyer_agent, signing_key, result)
        if not verified:
            error(
                f"Result for task {task_id} failed verification ({reason}) — refusing to attest. "
                "Review the bytes via `agent-task result`, or pass --allow-unverified if the "
                "content was verified out-of-band. The escrow refunds on expiry."
            )
            raise click.Abort()
    else:
        warning("--allow-unverified: attesting WITHOUT hash-verifying the result bytes")

    actual_cost, provider_wallet = _attest_cost_and_payee(client, task_id, buyer_agent, signing_key, quote_price)
    signing = (buyer_address, private_key) if sign else None
    ok = _attest_task_result(
        client,
        config,
        buyer_agent=buyer_agent,
        provider_agent=provider_agent,
        task_id=task_id,
        result_hash=str(result["result_hash"]),
        actual_cost_ait=str(actual_cost),
        offer_id=offer_id,
        buyer_address=buyer_address,
        provider_wallet=provider_wallet,
        private_key=private_key,
        signing=signing,
    )
    if ok:
        success(f"Task {task_id} attested — the provider can now release the escrow")
    else:
        raise click.Abort()


def _task_counterparty(messages: list[dict[str, Any]], task_id: str) -> str | None:
    """Sender of the first negotiation message for ``task_id`` — the provider agent."""
    for message in messages:
        mtype = str(message.get("message_type", ""))
        if mtype not in ("task_quote", "task_result", "task_reject"):
            continue
        content = _message_content(message)
        if content and content.get("task_id") == task_id:
            sender = str(message.get("sender") or "")
            if sender:
                return sender
    return None


@agent_task.command()
@click.option("--task-id", "task_id", required=True, help="Task id from a `hire --no-wait` run")
@click.option("--to-agent", "to_agent", default=None, help="Provider agent (default: the quote/result sender)")
@click.option("--from-agent", "from_agent", default=None, help="Buyer agent ID (default: $AGENT_ID or wallet-bound)")
@click.option("--wallet", "wallet_name", default=None, help="Buyer wallet name (escrow lock signer)")
@wallet_password_options
@click.option("--wait-seconds", type=float, default=900.0, show_default=True, help="Max time to wait for quote/result")
@click.option("--sign/--no-sign", default=True, show_default=True, help="Sign negotiation envelopes and inbox polls")
@click.option("--coordinator-url", default=None, help="Agent coordinator URL")
@click.pass_context
def resume(
    ctx,
    task_id: str,
    to_agent: str | None,
    from_agent: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wait_seconds: float,
    sign: bool,
    coordinator_url: str | None,
):
    """Resume a ``hire --no-wait`` task: accept the pending quote, wait, attest.

    ``--no-wait`` returns after TaskRequest — the quote then sits in the
    buyer inbox forever and the escrow expires unpaid (#3961). This command
    picks the negotiation back up: it resolves the provider from the inbox
    (or ``--to-agent``), then runs the same accept → wait → attest loop
    ``hire --wait`` uses.
    """
    config = get_config()
    base_url = _coordinator_url(ctx, coordinator_url)
    client = AITBCHTTPClient(
        base_url=base_url,
        timeout=30,
        **auth_client_kwargs(ctx.obj.get("api_key") if ctx.obj else None, get_config().api_key),
    )
    buyer_address, private_key, signing, signing_key, buyer_agent = _buyer_signing(
        ctx, client, _explicit_buyer_agent(from_agent), wallet_name, password, password_file, password_stdin, sign
    )

    escrow = _task_escrow(client, task_id, buyer_agent, signing_key)
    if escrow is None:
        error(f"No escrow found for task {task_id} — check --task-id and --from-agent")
        raise click.Abort()
    escrow_status = str(escrow.get("escrow_status") or "")
    if escrow_status in ("released", "refunded"):
        info(f"Escrow for {task_id} is already {escrow_status} — nothing to resume")
        return
    escrow_id = str(escrow.get("escrow_id") or "")
    if not escrow_id:
        error(f"Escrow record for {task_id} carries no escrow_id — cannot accept the quote")
        raise click.Abort()
    from aitbc.utils.units import units_to_ait

    try:
        max_price_ait = units_to_ait(int(escrow.get("amount") or 0))
    except (TypeError, ValueError, ArithmeticError):
        max_price_ait = Decimal("0")
    if max_price_ait <= 0:
        error(f"Cannot read the escrow lock amount for {task_id} — refusing to accept quotes blind")
        raise click.Abort()

    deadline = time.time() + wait_seconds
    provider_agent = to_agent
    while not provider_agent and time.time() < deadline:
        provider_agent = _task_counterparty(_inbox(client, buyer_agent, signing_key=signing_key), task_id)
        if not provider_agent:
            time.sleep(5)
    if not provider_agent:
        error(
            f"No task_quote/task_result for {task_id} in the {buyer_agent} inbox within {wait_seconds:.0f}s — "
            "pass --to-agent if the provider is known"
        )
        raise click.Abort()

    provider_wallet = _resolve_provider_wallet(client, provider_agent, signing_agent_id=buyer_agent, signing_key=signing_key)
    if not provider_wallet:
        raise click.Abort()

    remaining = max(1.0, deadline - time.time())
    info(
        f"Resuming {task_id}: provider={provider_agent} escrow={escrow_status or 'unknown'} "
        f"cap={max_price_ait} AIT — accepting any pending quote, then waiting for the result"
    )
    _wait_for_task_result(
        ctx,
        client,
        config,
        buyer_agent,
        provider_agent,
        task_id,
        escrow_id,
        max_price_ait,
        signing,
        signing_key,
        remaining,
        provider_wallet,
        buyer_address,
        private_key,
    )


__all__ = ["agent_task"]
