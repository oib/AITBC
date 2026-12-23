"""Governance CLI commands (v0.7.3).

Provides commands for on-chain governance operations:
- ``governance propose`` — create a governance proposal
- ``governance vote`` — cast an advisory vote on a proposal (V-7)
- ``governance list`` — list proposals (with optional status filter)
- ``governance execute`` — execute a passed proposal after timelock
- ``governance status`` — get governance service status
- ``governance get`` — get a specific proposal by ID

These commands talk to the governance service REST API (port 8105)
rather than non-existent blockchain RPC endpoints. The governance
service handles on-chain tx submission when ``enable_onchain_submission``
is enabled in its config.
"""

import builtins
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import Sequence

import click
import httpx

from aitbc.exceptions import AITBCError
from ..auth import ExpiredAdminToken
from ..config import get_config
from ..utils import DECIMAL, NONEMPTY, output, resolve_output_format
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    auth_client_kwargs,
    http_error_detail,
    http_response_status,
)
from ..utils.wallet_secret import wallet_password_options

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

logger = logging.getLogger(__name__)

GOVERNANCE_SERVICE_URL = "http://localhost:8105"


def _governance_rpc(ctx: click.Context) -> tuple[AITBCHTTPClient, str]:
    """Return an RPC client for the node's transaction endpoint + chain_id."""
    from aitbc_cli.commands.wallet.staking import _get_chain_id, _get_rpc_url

    rpc_url = _get_rpc_url(ctx)
    return AITBCHTTPClient(base_url=rpc_url, timeout=10), _get_chain_id(ctx, rpc_url)


def _get_governance_account(http_client: AITBCHTTPClient, address: str, chain_id: str) -> dict:
    """Fetch the on-chain account (nonce + balance) for the signing address."""
    try:
        return http_client.get(f"/rpc/account/{address}?chain_id={chain_id}")
    # #4406: degrading to {} made the signing path fabricate nonce 0 (and a
    # zero voting-power snapshot) — a failed lookup must abort, not sign.
    except Exception as e:  # noqa: BLE001
        logger.debug("governance account lookup failed for %s: %s", address, type(e).__name__)
        raise click.ClickException(f"cannot fetch account {address} on chain {chain_id}: {e}") from e


def _abort_sealed_proposal_fetch(ctx: click.Context, proposal_id: str, exc: NetworkError) -> None:
    """Abort honestly for a failed sealed-proposal fetch (#2213).

    ``AITBCHTTPClient`` wraps transport failures and HTTP error statuses in
    the same ``NetworkError``. When the chain RPC actually answered — any
    status is reachable through the wrapped ``requests.HTTPError`` — report
    the status and the body's detail (e.g. the definitive 404 ``No sealed
    GOVERNANCE_PROPOSE`` for a service-recorded-but-unsealed proposal)
    instead of mislabeling it a network outage. ``abort`` always raises.
    """
    status = http_response_status(exc)
    if status is not None:
        detail = http_error_detail(exc)
        message = f"cannot fetch sealed proposal {proposal_id}: HTTP {status}"
        if detail:
            message = f"{message} — {detail}"
        abort(ctx, message, from_exception=exc)
    abort(ctx, f"Network error: {exc}", from_exception=exc)


def _get_sealed_execution_payload(http_client: AITBCHTTPClient, proposal_id: str, chain_id: str) -> dict:
    """Fetch the ``execution_payload`` a proposal's GOVERNANCE_PROPOSE sealed (#1214).

    The v13 chain binding requires GOVERNANCE_EXECUTE's ``payload.execution_payload``
    to equal the dict committed at propose time; signing without it produces a tx
    the node always rejects. Refuses rather than signs an unbindable EXECUTE.
    """
    try:
        sealed = http_client.get(f"/rpc/governance/sealed-proposal/{proposal_id}", params={"chain_id": chain_id})
    except _OPS_ERRORS as e:
        raise click.ClickException(f"cannot fetch sealed proposal {proposal_id}: {e}") from e
    # #5118: refuse to sign a stranger-substituted payload. When the node
    # carries the additive lineage fields, ``reproposal_sender_consistent``
    # False means the newest-sealed propose is not the original sender's —
    # signing its payload executes whatever the stranger substituted.
    # Absent fields (pre-#5118 node) fail open: the v42 consensus gate is
    # the real refusal, this layer is defence in depth.
    if sealed.get("reproposal_sender_consistent") is False:
        raise click.ClickException(
            f"proposal {proposal_id} on {chain_id} carries a re-proposal from a different sender "
            "than the original — the newest sealed payload is not the original proposer's. "
            "Refusing to sign it; investigate before executing manually."
        )
    payload = sealed.get("execution_payload")
    if not isinstance(payload, dict):
        inner = (sealed.get("payload") or {}).get("execution_payload")
        payload = inner if isinstance(inner, dict) else None
    if payload is None:
        raise click.ClickException(
            f"proposal {proposal_id} has no sealed execution_payload on {chain_id} — "
            "an EXECUTE without it is rejected by the v13 binding"
        )
    return payload


def _sign_governance_tx(
    http_client: AITBCHTTPClient,
    chain_id: str,
    private_key: str,
    signer_address: str,
    tx_type: str,
    payload: dict,
    account: dict | None = None,
) -> dict:
    """Build and wallet-sign a governance tx for relay by the service (GAP-50).

    The service holds no per-user keys; the wallet signs here and the service
    verifies recover(signer) == from == to before relaying to /rpc/transaction.
    Signed bytes mirror ``submit_governance_tx``: canonical JSON of the signed
    fields (from/to/amount/fee/nonce/payload/type/chain_id), keccak, secp256k1.
    """
    from aitbc.crypto.signature_recovery import canonical_address
    from aitbc.utils.units import DEFAULT_TX_FEE_UNITS
    from aitbc_cli.commands.wallet.staking import _sign_transaction

    address = canonical_address(signer_address)
    if account is None:
        account = _get_governance_account(http_client, address, chain_id)
    # #4406: refuse a missing nonce rather than sign at a fabricated 0.
    nonce = account.get("nonce") if isinstance(account, dict) else None
    if nonce is None:
        raise click.ClickException(f"account {address} response carried no nonce — refusing to sign at a guessed nonce")
    tx = {
        "from": address,
        "to": address,
        "amount": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": int(nonce),
        "payload": {"to": address, "amount": 0, "type": tx_type, **payload, "chain_id": chain_id},
        "type": tx_type,
        "chain_id": chain_id,
    }
    tx["signature"] = _sign_transaction({"private_key": private_key}, tx)
    return tx


def _get_proposal_record(client: AITBCHTTPClient, proposal_id: str) -> dict:
    """Fetch the proposal record the cross-chain signed txs must mirror (#4182)."""
    try:
        proposal = client.get(f"/v1/governance/proposals/{proposal_id}")
    except _OPS_ERRORS as e:
        raise click.ClickException(f"cannot fetch proposal {proposal_id}: {e}") from e
    if not isinstance(proposal, dict):
        raise click.ClickException(f"proposal {proposal_id} not found")
    return proposal


def _cross_chain_signing_context(
    ctx: click.Context,
    client: AITBCHTTPClient,
    proposal_id: str,
    signer_address: str,
) -> tuple[dict, AITBCHTTPClient, str]:
    """Shared setup for propagate/execute-cross-chain signed-tx building.

    Returns ``(proposal, node_rpc_client, hub_chain_id)``. Refuses early when
    the signing wallet is not the proposal's proposer — the service binds
    caller == proposer_id (#1178) and every signed tx claims that identity.
    """
    proposal = _get_proposal_record(client, proposal_id)
    proposer_id = str(proposal.get("proposer_id") or "")
    if proposer_id and proposer_id.lower() != signer_address.lower():
        raise click.ClickException(f"--wallet address {signer_address} does not match proposal proposer_id {proposer_id}")
    http_client, hub_chain_id = _governance_rpc(ctx)
    return proposal, http_client, hub_chain_id


def _proposal_actor(proposal: dict, signer_address: str) -> str:
    """The address the signed txs claim — the record's proposer_id verbatim
    (payload compares are case-sensitive in ``_verify_cross_chain_payload``)."""
    return str(proposal.get("proposer_id") or "") or signer_address


def _propagate_signed_txs(
    ctx: click.Context,
    client: AITBCHTTPClient,
    proposal_id: str,
    chains: Sequence[str],
    signer_address: str,
    private_key: str,
) -> dict[str, dict]:
    """Build one client-signed GOVERNANCE_PROPOSE tx per target chain (#4182).

    The service requires ``signed_txs[chain_id]`` whose payload mirrors the
    proposal's own fields verbatim (``_verify_cross_chain_payload``) plus an
    ``execution_payload`` object for v13 node admission. The execution intent
    comes from the proposal's *sealed* payload on the hub chain — the same
    source execute-cross-chain later binds against.
    """
    proposal, http_client, hub_chain_id = _cross_chain_signing_context(ctx, client, proposal_id, signer_address)
    actor = _proposal_actor(proposal, signer_address)
    hub_chain = str(proposal.get("chain_id") or "") or hub_chain_id
    exec_payload = _get_sealed_execution_payload(http_client, proposal_id, hub_chain)
    parameters = proposal.get("proposal_value")
    parameters = parameters if isinstance(parameters, dict) else {}
    signed_txs: dict[str, dict] = {}
    for chain_id in chains:
        payload = {
            "proposal_id": proposal_id,
            "proposer": actor,
            "title": proposal.get("title"),
            "description": proposal.get("description"),
            "proposal_type": proposal.get("proposal_type"),
            "parameters": parameters,
            "execution_payload": exec_payload,
        }
        signed_txs[chain_id] = _sign_governance_tx(
            http_client, chain_id, private_key, signer_address, "GOVERNANCE_PROPOSE", payload
        )
    return signed_txs


def _execute_cross_chain_signed_txs(
    ctx: click.Context,
    client: AITBCHTTPClient,
    proposal_id: str,
    signer_address: str,
    private_key: str,
) -> dict[str, dict]:
    """Build one client-signed GOVERNANCE_EXECUTE tx per pending target chain.

    Targets come from ``proposal_value.target_chains`` (service default: the
    hub chain). Each tx's ``execution_payload`` must equal the payload sealed
    at PROPOSE *on that chain* — chains without a sealed proposal are skipped
    here and land in the service's ``failed[]`` like any other submit error.
    #5194: the sealed payload must additionally equal the governance record —
    what voters approved — or the command refuses rather than sign a payload
    nobody voted on; the signer is shown the payload before anything is
    signed.
    """
    proposal, http_client, hub_chain_id = _cross_chain_signing_context(ctx, client, proposal_id, signer_address)
    actor = _proposal_actor(proposal, signer_address)
    parameters = proposal.get("proposal_value")
    parameters = parameters if isinstance(parameters, dict) else {}
    raw_targets = parameters.get("target_chains")
    # builtins.*: the module-level ``def list`` command shadows the builtin.
    if isinstance(raw_targets, (builtins.list, builtins.tuple)):
        chains = [str(c).strip() for c in raw_targets if isinstance(c, str) and str(c).strip()]
    else:
        chains = [str(proposal.get("chain_id") or "") or hub_chain_id]
    # #5194: the builder compared nothing with the record — it signed
    # whatever each chain held for the id, so a chain carrying only a
    # stranger's PROPOSE had the honest proposer sign the stranger's payload.
    # The record is what voters saw; compare before signing anything, and an
    # empty record is not a match — empty + non-empty diverges by definition
    # (only empty + empty passes). Unlike a missing sealed payload — one
    # chain not propagated yet, a benign skip — a divergence means the chain
    # carries something nobody voted on: refuse the whole command rather
    # than sign around it.
    record_payload = proposal.get("execution_payload")
    record_payload = record_payload if isinstance(record_payload, dict) else {}
    signed_txs: dict[str, dict] = {}
    for chain_id in chains:
        try:
            sealed = _get_sealed_execution_payload(http_client, proposal_id, chain_id)
        except click.ClickException as e:
            click.echo(f"warning: skipping {chain_id}: {e}", err=True)
            continue
        if sealed != record_payload:
            raise click.ClickException(
                f"the sealed execution_payload for proposal {proposal_id} on {chain_id} diverges from the payload voters "
                "approved in the governance record — either a re-proposal attack or a post-voting amendment. "
                "Refusing to sign; both require human review and a legitimate amendment deserves a fresh vote."
            )
        payload = {
            "proposal_id": proposal_id,
            "executor": actor,
            "execution_payload": sealed,
        }
        # the signer sees exactly what they are about to sign, per chain (#5194)
        click.echo(f"execution payload being signed on {chain_id}: {json.dumps(sealed, sort_keys=True)}")
        signed_txs[chain_id] = _sign_governance_tx(
            http_client, chain_id, private_key, signer_address, "GOVERNANCE_EXECUTE", payload
        )
    return signed_txs


def _wallet_signer(
    ctx: click.Context,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> tuple[str, str] | None:
    """Resolve the signing wallet when --wallet/AITBC_DEFAULT_WALLET is set."""
    from ..utils.agent_signing import load_signing_wallet

    try:
        return load_signing_wallet(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
    except _OPS_ERRORS as e:
        raise click.ClickException(str(e)) from e


def _sign_body(private_key: str, payload: dict) -> str:
    """secp256k1 signature over the canonical JSON of ``payload``.

    Matches the governance service's write-route check (#1091): keccak256 of
    the sorted compact JSON encoding, signed by the caller's wallet. Used so
    the CLI's signed write bodies pass the route gate (#1131).
    """
    import json as _json

    from eth_keys import keys
    from eth_utils import keccak

    msg = _json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(str(private_key).removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _governance_voting_period_blocks(client: AITBCHTTPClient, proposal_type: str) -> int:
    """Return the service's live voting window in blocks (#770).

    The sealed ``GOVERNANCE_PROPOSE`` payload and the service's stored
    ``voting_ends_block`` must describe the same window, so the value comes
    from ``/v1/governance/status`` — never from an assumed block cadence.
    There is deliberately no fallback: a propose that cannot read the
    service's window is refused rather than sealing a guessed one.
    """
    key = "emergency_voting_period_blocks" if proposal_type == "emergency" else "voting_period_blocks"
    try:
        status = client.get("/v1/governance/status")
    except _OPS_ERRORS as e:
        raise click.ClickException(f"cannot read the governance voting window from /v1/governance/status: {e}") from e
    value = status.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise click.ClickException(
            f"governance service did not report a usable {key} ({value!r}); refusing to seal a guessed voting window"
        )
    return value


def _proposal_request_body(
    *,
    title: str,
    description: str,
    proposal_type: str,
    category: str,
    proposer_id: str,
    proposer_address: str,
    proposal_value: dict,
    execution_payload: dict,
    voting_days: int | None,
) -> dict:
    """Assemble the ``/v1/governance/proposals`` request body.

    The wall-clock window is only sent as an explicit ``--voting-days``
    override; by default the service derives ``voting_ends`` from the same
    ``voting_period_blocks`` that bound the sealed block window (#770).
    ``execution_payload`` is recorded on the proposal (#4767) — it is the
    payload the v13 chain seals at PROPOSE and GOVERNANCE_EXECUTE must echo.
    """
    from datetime import UTC, datetime, timedelta

    body = {
        "title": title,
        "description": description,
        "proposal_type": proposal_type,
        "category": category,
        "proposer_id": proposer_id,
        "proposer_address": proposer_address,
        "proposal_value": proposal_value,
        "execution_payload": execution_payload,
        "voting_starts": datetime.now(UTC).isoformat(),
    }
    if voting_days is not None:
        body["voting_ends"] = (datetime.now(UTC) + timedelta(days=voting_days)).isoformat()
    return body


def _warn_parameter_change_missing_value(execution_payload_value: dict) -> None:
    """Warn when a parameter_change payload lacks the chain-required ``value`` key.

    The chain seals whatever the PROPOSE carries and rejects the later
    GOVERNANCE_EXECUTE for a missing ``value`` — surface it at propose time
    rather than at execute (#4767).
    """
    if (
        execution_payload_value.get("action", "parameter_change") == "parameter_change"
        and "value" not in execution_payload_value
    ):
        click.echo(
            "warning: execution payload has no 'value' key — the chain will reject "
            "GOVERNANCE_EXECUTE for this parameter_change proposal; pass "
            '--execution-payload \'{"action":"parameter_change","parameter":...,"value":...}\'',
            err=True,
        )


def _prepare_signed_proposal(
    ctx: click.Context,
    signer_address: str,
    private_key: str,
    proposer_address: str,
    proposal_data: dict,
    tx_payload: dict,
    voting_period_blocks: int,
) -> None:
    """Bind the proposer to the signer and attach the client-signed
    GOVERNANCE_PROPOSE tx to ``proposal_data`` in place."""
    if proposer_address and proposer_address.lower() != signer_address.lower():
        raise click.ClickException("--proposer-address does not match the --wallet address")
    proposer_address = proposer_address or signer_address
    proposal_data["proposal_id"] = f"prop_{uuid.uuid4().hex[:8]}"
    proposal_data["proposer_address"] = proposer_address
    # Route gate (#1091): proposer_id must equal the signing address;
    # the service binds and stores it.
    proposal_data["proposer_id"] = proposer_address
    http_client, chain_id = _governance_rpc(ctx)
    proposal_data["chain_id"] = chain_id
    try:
        height = int(http_client.get(f"/rpc/height?chain_id={chain_id}").get("height", 0))
    # height probe failure falls back to 0
    except Exception as e:  # noqa: BLE001
        logger.debug("governance height probe failed: %s", type(e).__name__)
        height = 0
    # The sealed window is the service's own voting_period_blocks (#770) —
    # the service re-derives and stores the same value, so the payload can
    # never disagree with what the service enforces.
    tx_payload.update(
        {
            "proposal_id": proposal_data["proposal_id"],
            "proposer": proposer_address,
            "voting_starts_block": height,
            "voting_ends_block": height + voting_period_blocks,
        }
    )
    proposal_data["signed_tx"] = _sign_governance_tx(
        http_client, chain_id, private_key, signer_address, "GOVERNANCE_PROPOSE", tx_payload
    )


def _get_client(ctx: click.Context | None = None, url: str | None = None) -> AITBCHTTPClient:
    """Create an HTTP client for the governance service."""
    import os

    base_url: str = url or os.getenv("GOVERNANCE_SERVICE_URL") or GOVERNANCE_SERVICE_URL
    if ctx is not None and not url:
        config = ctx.obj.get("config") or get_config()
        if getattr(config, "governance_service_url", ""):
            base_url = config.governance_service_url
    # Mutating routes require X-Api-Key since #1873. Explicit flag/env win;
    # then prefer the tightly-permissioned service-local key over the generic
    # configured key, which may belong to coordinator-api or another service.
    api_key = (ctx.obj.get("api_key") if ctx is not None and ctx.obj else None) or os.getenv("GOVERNANCE_API_KEY")
    if not api_key:
        api_key = _service_env_api_key()
    if not api_key:
        cfg = (ctx.obj.get("config") if ctx is not None and ctx.obj else None) or get_config()
        api_key = getattr(cfg, "api_key", None)
    # 60s headroom: execute now waits for the chain to confirm the EXECUTE tx
    # (execute_confirm_timeout_seconds, default 25s) before answering (#4767).
    return AITBCHTTPClient(base_url=base_url, timeout=60, api_key=api_key or None)


_GOVERNANCE_ENV_FILE = Path("/etc/aitbc/aitbc-governance.env")


def _service_env_api_key() -> str | None:
    """Read ``GOVERNANCE_API_KEY`` from the local service env file (#2411).

    The governance unit runs ``EnvironmentFile=/etc/aitbc/aitbc-governance.env``;
    on a node where the CLI and service share the host, that file is the
    canonical place the operator provisioned the write key. Reading it here
    keeps ``aitbc governance`` writes working without a second copy in the
    CLI config or shell env. Returns None when the file/key is absent.
    """
    env_file = _GOVERNANCE_ENV_FILE
    try:
        st = env_file.stat()
    except OSError:
        return None
    # AUDIT-EDGE-CLI-GOV-SERVICE-KEY (#2885): only adopt the service key from
    # a tightly-permissioned file — the same bar island_credentials enforces.
    # A group/other-readable env file, or one owned by someone else, would
    # turn `aitbc governance` into a confused deputy: any local user gets
    # admin API calls without ever handling the key. Refuse and let the
    # caller pass --api-key / GOVERNANCE_API_KEY explicitly.
    if st.st_mode & 0o077 or (st.st_uid != os.geteuid() and os.geteuid() != 0):
        logger.warning(
            "Not adopting GOVERNANCE_API_KEY from %s: mode/owner too permissive "
            "(need 0600 and owned by you or root); pass --api-key explicitly",
            env_file,
        )
        return None
    try:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("GOVERNANCE_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _coordinator_client(ctx: click.Context) -> AITBCHTTPClient:
    """HTTP client for the coordinator API (DAO governance profiles, #2337).

    The profile routes live on coordinator-api — not the :8105 governance
    service ``_get_client`` targets — and authenticate with the ``auth
    login`` JWT. ``credential="admin"`` resolves the admin slot first and
    falls back to the client JWT; the token's role claim decides what the
    server allows, so client callers still get the ownership-checked path.
    """
    ctx_obj = ctx.obj or {}
    config = ctx_obj.get("config") or get_config()
    url = ctx_obj.get("url") or config.coordinator_api_url or os.getenv("COORDINATOR_API_URL", "")
    url = str(url).rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    if not url:
        abort(ctx, "Coordinator API URL not configured (coordinator_api_url / COORDINATOR_API_URL)")
    explicit = ctx_obj.get("api_key")
    try:
        kwargs = auth_client_kwargs(explicit, getattr(config, "api_key", None), credential="admin")
    except ExpiredAdminToken as e:
        abort(ctx, str(e))
    return AITBCHTTPClient(base_url=url, timeout=30, **kwargs)


@click.group(
    epilog="""Examples:

  aitbc governance propose --title 'Increase block reward' --description '...'

  aitbc governance list"""
)
def governance():
    """Create, vote, execute, and inspect OpenClaw DAO governance proposals."""
    pass


@governance.command(
    epilog="""Examples:

  aitbc governance propose --title 'Increase block reward' --description 'Raise reward to 12 AIT'

  aitbc governance propose --title 'Update fee' --description 'Lower tx fee' --category economics"""
)
@click.option("--title", required=True, help="Proposal title")
@click.option("--description", required=True, help="Proposal description")
@click.option(
    "--type", "proposal_type", default="parameter_change", help="Proposal type (parameter_change, fund_allocation, etc.)"
)
@click.option("--category", default="general", help="Proposal category")
@click.option(
    "--proposer-id", required=True, help="Proposer profile ID (with --wallet the signed value is the wallet address)"
)
@click.option("--proposer-address", default="", help="Proposer wallet address (for on-chain submission)")
@click.option("--params", default=None, help="JSON-encoded parameters for parameter_change proposals")
@click.option(
    "--execution-payload",
    default=None,
    help="JSON the EXECUTE binds to (v13). Defaults to --params; required for any non-parameter_change proposal",
)
@click.option(
    "--voting-days",
    type=int,
    default=None,
    help="Wall-clock voting window override in days; the sealed block window always uses the service's voting_period_blocks",
)
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet to sign the on-chain GOVERNANCE_PROPOSE tx (client-signed submission)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def propose(
    ctx,
    title: str,
    description: str,
    proposal_type: str,
    category: str,
    proposer_id: str,
    proposer_address: str,
    params: str | None,
    execution_payload: str | None,
    voting_days: int,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Create a new governance proposal with title, description, and optional category."""
    try:
        proposal_value = {}
        if params:
            proposal_value = json.loads(params)
        execution_payload_value = proposal_value
        if execution_payload:
            execution_payload_value = json.loads(execution_payload)
            if not isinstance(execution_payload_value, dict):
                abort(ctx, "--execution-payload must be a JSON object")
        # #4767: v13 seals this payload at PROPOSE and GOVERNANCE_EXECUTE must
        # echo it verbatim. The chain reads a missing "action" as
        # parameter_change, so a bare --params body would seal an apply step
        # rejects for missing "value" — resolve the action default here so
        # non-parameter_change proposals seal as record-only executions.
        from aitbc.governance.onchain import resolve_execution_payload

        execution_payload_value = resolve_execution_payload(proposal_type, execution_payload_value)

        client = _get_client(ctx)
        proposal_data = _proposal_request_body(
            title=title,
            description=description,
            proposal_type=proposal_type,
            category=category,
            proposer_id=proposer_id,
            proposer_address=proposer_address,
            proposal_value=proposal_value,
            execution_payload=execution_payload_value,
            voting_days=voting_days,
        )
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            _warn_parameter_change_missing_value(execution_payload_value)
            signer_address, private_key = signer
            # v13 binds GOVERNANCE_EXECUTE to the sealed execution_payload — a
            # missing field 400s every propose. The params JSON is the execution
            # intent unless --execution-payload overrides it.
            _prepare_signed_proposal(
                ctx,
                signer_address,
                private_key,
                proposer_address,
                proposal_data,
                {
                    "title": title,
                    "description": description,
                    "proposal_type": proposal_type,
                    "parameters": proposal_value,
                    "execution_payload": execution_payload_value,
                },
                _governance_voting_period_blocks(client, proposal_type),
            )
        if signer:
            proposal_data["timestamp"] = time.time()
            proposal_data["signature"] = _sign_body(private_key, {k: v for k, v in proposal_data.items() if k != "signature"})
        result = client.post("/v1/governance/proposals", json=proposal_data)
        output(result, resolve_output_format(ctx, format))
    except json.JSONDecodeError:
        abort(ctx, "Invalid JSON in --params")
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except click.ClickException:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error creating proposal: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance vote --proposal-id prop-123 --vote for

  aitbc governance vote --proposal-id prop-123 --vote against --voting-power 100"""
)
@click.option("--proposal-id", required=True, type=NONEMPTY, help="Proposal ID to vote on")
@click.option("--voter-id", required=True, help="Voter profile ID")
@click.option("--vote", type=click.Choice(["for", "against", "abstain"]), required=True, help="Vote choice")
@click.option("--voter-address", default="", help="Voter wallet address (for on-chain voting power)")
@click.option("--reason", default="", help="Reason for the vote")
@click.option(
    "--voting-power", type=float, default=0.0, help="Voting power (auto-calculated from on-chain balance if enabled)"
)
@click.option(
    "--wallet", "wallet_name", default=None, help="Wallet to sign the on-chain GOVERNANCE_VOTE tx (client-signed submission)"
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def vote(
    ctx,
    proposal_id: str,
    voter_id: str,
    vote: str,
    voter_address: str,
    reason: str,
    voting_power: float,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Vote for, against, or abstain on a governance proposal. Votes are advisory (V-7) — the tally informs but does not decide execution; GOVERNANCE_EXECUTE is gated only by the governance_executors chain parameter."""
    try:
        client = _get_client(ctx)
        vote_data = {
            "proposal_id": proposal_id,
            "voter_id": voter_id,
            "voter_address": voter_address,
            "vote_type": vote,
            "voting_power": voting_power,
            "reason": reason,
        }
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            if voter_address and voter_address.lower() != signer_address.lower():
                raise click.ClickException("--voter-address does not match the --wallet address")
            voter_address = voter_address or signer_address
            vote_data["voter_address"] = voter_address
            from aitbc.crypto.signature_recovery import canonical_address

            http_client, chain_id = _governance_rpc(ctx)
            vote_data["chain_id"] = chain_id
            account = _get_governance_account(http_client, canonical_address(voter_address), chain_id)
            onchain_power = account.get("balance", 0) or 0
            vote_data["signed_tx"] = _sign_governance_tx(
                http_client,
                chain_id,
                private_key,
                signer_address,
                "GOVERNANCE_VOTE",
                {
                    "proposal_id": proposal_id,
                    "voter": voter_address,
                    "vote_type": vote,
                    # The on-chain record must carry the real balance snapshot —
                    # the service verifies it against a fresh query.
                    "voting_power": onchain_power,
                    "reason": reason,
                },
                account=account,
            )
        if signer:
            vote_data["voter_id"] = voter_address
            vote_data["timestamp"] = time.time()
            vote_data["signature"] = _sign_body(private_key, {k: v for k, v in vote_data.items() if k != "signature"})
        result = client.post("/v1/governance/votes", json=vote_data)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error casting vote: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance list

  aitbc governance list --status active --category economics"""
)
@click.option("--status", default=None, help="Filter by status (draft, active, succeeded, defeated, executed, cancelled)")
@click.option("--category", default=None, help="Filter by category")
@click.option("--proposer-id", default=None, help="Filter by proposer ID")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def list(ctx, status: str | None, category: str | None, proposer_id: str | None, format: str):
    """List governance proposals with optional status, category, and proposer filters."""
    try:
        client = _get_client(ctx)
        params: dict[str, str] = {}
        if status:
            params["status"] = status
        if category:
            params["category"] = category
        if proposer_id:
            params["proposer_id"] = proposer_id
        # GET /v1/governance/proposals returns a bare JSON array; get()
        # narrows via expect_object and raises TypeError on non-object
        # bodies (#552).
        result = client.get_json("/v1/governance/proposals", params=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error listing proposals: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance execute --proposal-id prop-123

  aitbc governance execute --proposal-id prop-123 --executor-address 0x..."""
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option("--executor-address", default="", help="Executor wallet address (for on-chain execution)")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet to sign the on-chain GOVERNANCE_EXECUTE tx (client-signed submission)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def execute(
    ctx,
    proposal_id: str,
    executor_address: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Execute a governance proposal on-chain as a governance executor (the vote tally is advisory and does not decide execution; V-7)."""
    try:
        client = _get_client(ctx)
        query = ""
        body: dict | None = None
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            if executor_address and executor_address.lower() != signer_address.lower():
                raise click.ClickException("--executor-address does not match the --wallet address")
            executor_address = executor_address or signer_address
            http_client, chain_id = _governance_rpc(ctx)
            execute_fields: dict = {"proposal_id": proposal_id, "executor": executor_address}
            # v13: EXECUTE must carry the execution_payload sealed at PROPOSE (#1214).
            execute_fields["execution_payload"] = _get_sealed_execution_payload(http_client, proposal_id, chain_id)
            # #5155: the lineage check is blind exactly where the audit bites —
            # one sealed propose reads null, a same-sender amendment reads
            # consistent. The service record is what voters saw; compare the
            # sealed payload against it before signing anything. A proposal
            # the service has no record for refuses here — it cannot execute
            # through the service anyway, so this is the honest early answer.
            record = _get_proposal_record(client, proposal_id)
            # #5194: an empty record is not a match — the non-empty guard here
            # let empty-record proposals skip the comparison, so empty-record +
            # stranger-sealed signed freely. Empty + empty is the only empty
            # case that passes.
            record_payload = record.get("execution_payload")
            record_payload = record_payload if isinstance(record_payload, dict) else {}
            if record_payload != execute_fields["execution_payload"]:
                raise click.ClickException(
                    f"the sealed execution_payload for proposal {proposal_id} diverges from the payload voters "
                    "approved in the governance record — either a re-proposal attack or a post-voting amendment. "
                    "Refusing to sign; both require human review and a legitimate amendment deserves a fresh vote."
                )
            # the signer sees exactly what they are about to sign (#5155)
            click.echo(f"execution payload being signed: {json.dumps(execute_fields['execution_payload'], sort_keys=True)}")
            body = {
                "signed_tx": _sign_governance_tx(
                    http_client,
                    chain_id,
                    private_key,
                    signer_address,
                    "GOVERNANCE_EXECUTE",
                    execute_fields,
                )
            }
        if executor_address:
            query = f"?executor_address={executor_address}"
        if signer:
            body = body or {}
            body["caller_address"] = executor_address
            body["timestamp"] = time.time()
            body["signature"] = _sign_body(
                private_key,
                {
                    "action": "execute",
                    "proposal_id": proposal_id,
                    "executor_address": executor_address,
                    "timestamp": body["timestamp"],
                },
            )
        result = client.post(f"/v1/governance/proposals/{proposal_id}/execute{query}", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error executing proposal: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance close --proposal-id prop-123

  aitbc governance close --proposal-id prop-123 --format json"""
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option("--wallet", "wallet_name", default=None, help="Wallet to sign the close request (required by the service)")
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def close(
    ctx,
    proposal_id: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Close a governance proposal and tally the final votes."""
    try:
        client = _get_client(ctx)
        body: dict | None = None
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            body = {
                "caller_address": signer_address,
                "timestamp": time.time(),
            }
            body["signature"] = _sign_body(
                private_key, {"action": "close", "proposal_id": proposal_id, "timestamp": body["timestamp"]}
            )
        result = client.post(f"/v1/governance/proposals/{proposal_id}/close", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error closing proposal: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance status

  aitbc governance status --format json"""
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def status(ctx, format: str):
    """Show the global status of the governance system."""
    try:
        client = _get_client(ctx)
        result = client.get("/v1/governance/status")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting governance status: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance get --proposal-id prop-123

  aitbc governance get --proposal-id prop-123 --format json"""
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def get(ctx, proposal_id: str, format: str):
    """Get details of a specific governance proposal."""
    try:
        client = _get_client(ctx)
        # The governance service answers an object for this route, but has
        # also been observed returning a JSON array of proposals — accept
        # both shapes and pick the one matching the requested id.
        payload = client.get_json(f"/v1/governance/proposals/{proposal_id}")
        result: dict[str, Any] | None = payload if isinstance(payload, dict) else None
        if result is None and isinstance(payload, builtins.list):
            candidates: builtins.list[Any] = payload
            for p in candidates:
                if isinstance(p, dict) and p.get("proposal_id") == proposal_id:
                    result = p
                    break
        if result is None:
            abort(ctx, f"Proposal {proposal_id} not found")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting proposal: {e}", from_exception=e)


@governance.group(
    epilog="""Examples:

  aitbc governance proposal show --proposal-id prop-123"""
)
def proposal():
    """Inspect a proposal's sealed on-chain record."""
    pass


# ============================================================================
# #4759: service-recorded voting power (stake / unstake / voting-power)
#
# The governance tally counts only power recorded in the governance service —
# ``calculate_voting_power`` is stake-backed and capped by the on-chain
# balance (#3062); a raw balance or an on-chain ``aitbc stake`` does not
# count. These commands wrap the service's ``/v1/governance/stake``,
# ``/unstake`` and ``/voting-power`` routes that previously had no canonical
# CLI caller (the deprecated ``aitbc operations governance`` group reached
# them, but is hidden). ``stake`` here is a service-side record, NOT an
# on-chain lock — ``aitbc stake`` remains the canonical real stake.
# ============================================================================


@governance.command(
    epilog="""Examples:

  aitbc governance stake --wallet treasury --amount 4000 --days 30

  aitbc governance stake --address 0xAbC... --amount 100.5 --days 7 --wallet staker"""
)
@click.option("--address", default=None, help="Staker address (defaults to the --wallet address)")
@click.option("--amount", type=DECIMAL, required=True, help="Amount of AIT to stake toward voting power")
@click.option("--days", "--lock-days", "lock_days", type=int, default=30, help="Lock period in days")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet that signs the request — required; the service verifies the caller signature",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def stake(
    ctx,
    address: str | None,
    amount: Any,
    lock_days: int,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Record a service-side stake that backs voting power until its lock lapses.

    This writes a ``token_stakes`` row on the governance service — it does
    not lock balance on-chain and returns no transaction hash. For a real
    wallet-signed on-chain stake use ``aitbc stake`` / ``aitbc wallet stake``.
    """
    try:
        client = _get_client(ctx)
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer is None:
            raise click.ClickException("governance stake requires --wallet: the service verifies a caller signature")
        signer_address, private_key = signer
        staker_address = address or signer_address
        if staker_address.lower() != signer_address.lower():
            raise click.ClickException("--address does not match the --wallet address")
        body: dict[str, Any] = {
            "staker_address": staker_address,
            # StakeRequest.amount is Decimal: the service signs the model
            # dump, where it is a string — post and sign the string form
            # (#1133, same contract as the deprecated operations command).
            "amount": str(amount),
            "lock_period_days": lock_days,
            "timestamp": time.time(),
        }
        body["signature"] = _sign_body(private_key, dict(body))
        result = client.post("/v1/governance/stake", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error staking tokens: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance unstake --wallet treasury

  aitbc governance unstake --wallet treasury --stake-id stake_1a2b3c4d"""
)
@click.option("--address", default=None, help="Staker address (defaults to the --wallet address)")
@click.option("--stake-id", "stake_id", default=None, help="Unstake one stake only (default: all active stakes)")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet that signs the request — required; the service verifies the caller signature",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def unstake(
    ctx,
    address: str | None,
    stake_id: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Deactivate the caller's service-side stakes before their lock lapses.

    This ends the voting-power backing early — it is not an on-chain
    withdrawal. For a real STAKE_LOCK position use ``aitbc unstake``.
    """
    try:
        client = _get_client(ctx)
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer is None:
            raise click.ClickException("governance unstake requires --wallet: the service verifies a caller signature")
        signer_address, private_key = signer
        staker_address = address or signer_address
        if staker_address.lower() != signer_address.lower():
            raise click.ClickException("--address does not match the --wallet address")
        # UnstakeRequest always carries stake_id in its model dump — null
        # included — so the signed payload must keep the key even when the
        # caller unstakes all active stakes (#4759).
        body: dict[str, Any] = {
            "staker_address": staker_address,
            "stake_id": stake_id,
            "timestamp": time.time(),
        }
        body["signature"] = _sign_body(private_key, dict(body))
        result = client.post("/v1/governance/unstake", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error unstaking tokens: {e}", from_exception=e)


@governance.command(
    epilog="""Examples:

  aitbc governance voting-power --address 0xabc123def456...

  aitbc governance voting-power --address 0xabc123def456... --format json"""
)
@click.option("--address", "address", required=True, help="Address to query service-recorded voting power for")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def voting_power(ctx, address: str, format: str):
    """Show the governance service's recorded voting power for an address.

    This is the number ``governance vote`` tallies against — service-side
    stake and delegation records only; it does not read on-chain ``aitbc
    stake`` locks.
    """
    try:
        client = _get_client(ctx)
        result = client.get(f"/v1/governance/voting-power/{address}")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting voting power: {e}", from_exception=e)


@proposal.command(
    name="show",
    epilog="""Examples:

  aitbc governance proposal show --proposal-id prop-123

  aitbc governance proposal show --proposal-id prop-123 --format json""",
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def proposal_show(ctx, proposal_id: str, format: str):
    """Show the sealed GOVERNANCE_PROPOSE record for a proposal id.

    Reads the canonical transaction table on the node's blockchain RPC — the
    same source the v13 EXECUTE precheck binds to — and returns the sealed
    payload including ``execution_payload``, plus whether an EXECUTE already
    sealed. ``governance get`` reads the governance *service* view instead;
    this command answers what the chain itself committed (GAP-PROPOSAL-SHOW-1).
    """
    try:
        client, chain_id = _governance_rpc(ctx)
        result = client.get(f"/rpc/governance/sealed-proposal/{proposal_id}", params={"chain_id": chain_id})
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        _abort_sealed_proposal_fetch(ctx, proposal_id, e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting sealed proposal: {e}", from_exception=e)


# ============================================================================
# v0.7.4 §B8: Cross-chain governance CLI commands
# ============================================================================


@governance.command(
    epilog="""Examples:

  aitbc governance propagate --proposal-id prop-123 --target-chains ait-side-1,ait-side-2

  aitbc governance propagate --proposal-id prop-123 --target-chains ait-side-1"""
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option("--target-chains", required=True, help="Comma-separated list of target chain IDs")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet that signs the call — must be the proposal's proposer_address (service-enforced, #1178)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def propagate(
    ctx,
    proposal_id: str,
    target_chains: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Propagate a governance proposal to a comma-separated list of target chains."""
    try:
        chains = [c.strip() for c in target_chains.split(",") if c.strip()]
        if not chains:
            abort(ctx, "--target-chains must specify at least one chain ID")
            return
        client = _get_client(ctx)
        body: dict[str, Any] = {"target_chains": chains}
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            body["caller_address"] = signer_address
            body["timestamp"] = time.time()
            # #4182: the service relays only client-signed per-chain txs —
            # build them before signing the call envelope so the signature
            # covers signed_txs too.
            body["signed_txs"] = _propagate_signed_txs(ctx, client, proposal_id, chains, signer_address, private_key)
            body["signature"] = _sign_body(private_key, {k: v for k, v in body.items() if k != "signature"})
        result = client.post(
            f"/v1/governance/proposals/{proposal_id}/propagate",
            json=body,
        )
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error propagating proposal: {e}", from_exception=e)


@governance.command(
    name="aggregate-votes",
    epilog="""Examples:

  aitbc governance aggregate-votes --proposal-id prop-123

  aitbc governance aggregate-votes --proposal-id prop-123 --format json""",
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet that signs the call (service-enforced caller signature, #1178)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def aggregate_votes(
    ctx,
    proposal_id: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Aggregate and tally votes for a proposal (informational only — votes are advisory, V-7)."""
    try:
        client = _get_client(ctx)
        body: dict[str, Any] = {}
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            body["caller_address"] = signer_address
            body["timestamp"] = time.time()
            body["signature"] = _sign_body(private_key, {k: v for k, v in body.items() if k != "signature"})
        result = client.post(f"/v1/governance/proposals/{proposal_id}/aggregate-votes", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error aggregating votes: {e}", from_exception=e)


@governance.command(
    name="execute-cross-chain",
    epilog="""Examples:

  aitbc governance execute-cross-chain --proposal-id prop-123

  aitbc governance execute-cross-chain --proposal-id prop-123 --format json""",
)
@click.option("--proposal-id", "proposal_id", required=True, type=NONEMPTY, help="The Proposal id.")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet that signs the call — must be the proposal's proposer_address (service-enforced, #1178)",
)
@wallet_password_options
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def execute_cross_chain(
    ctx,
    proposal_id: str,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    format: str,
):
    """Execute a governance proposal across target chains."""
    try:
        client = _get_client(ctx)
        body: dict[str, Any] = {}
        signer = _wallet_signer(ctx, wallet_name, password, password_file=password_file, password_stdin=password_stdin)
        if signer:
            signer_address, private_key = signer
            body["caller_address"] = signer_address
            body["timestamp"] = time.time()
            # #4182: same signed_txs contract as propagate — one client-signed
            # GOVERNANCE_EXECUTE per pending target chain.
            body["signed_txs"] = _execute_cross_chain_signed_txs(ctx, client, proposal_id, signer_address, private_key)
            body["signature"] = _sign_body(private_key, {k: v for k, v in body.items() if k != "signature"})
        result = client.post(f"/v1/governance/proposals/{proposal_id}/execute-cross-chain", json=body)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error executing cross-chain: {e}", from_exception=e)


# ============================================================================
# #2337: DAO governance profile bootstrap (coordinator API)
#
# Economic-proposal votes tally effective_voting_power(profile); a fresh
# user gets voting_power=0.0 and every vote adds nothing. These commands
# wrap the coordinator-api profile routes — init/delegate are the #1847
# authz surface, power is the admin escape hatch for profiles auto-created
# at 0. Unlike the commands above they do NOT talk to the :8105 service.
# ============================================================================


@governance.group(
    epilog="""Examples:

  aitbc governance profile init --user-id 0xAlice --voting-power 100

  aitbc governance profile delegate --profile-id prof-1 --delegatee-id prof-2

  aitbc governance profile power --profile-id prof-1 --voting-power 250

  aitbc governance profile show --user-id 0xAlice"""
)
def profile():
    """Manage DAO governance profiles on the coordinator API (voting-power bootstrap)."""
    pass


@profile.command(
    "init",
    epilog="""Examples:

  aitbc governance profile init --user-id 0xAlice --voting-power 100""",
)
@click.option("--user-id", required=True, help="User ID (JWT sub or wallet address) the profile belongs to")
@click.option(
    "--voting-power",
    type=float,
    default=0.0,
    help="Initial voting power (admin only; ignored when the profile already exists)",
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def profile_init(ctx, user_id: str, voting_power: float, format: str):
    """Create or fetch a DAO governance profile (POST /v1/governance/profiles, admin)."""
    try:
        client = _coordinator_client(ctx)
        result = client.post(
            "/v1/governance/profiles",
            json={"user_id": user_id, "initial_voting_power": voting_power},
        )
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error initializing governance profile: {e}", from_exception=e)


@profile.command(
    "delegate",
    epilog="""Examples:

  aitbc governance profile delegate --profile-id prof-1 --delegatee-id prof-2""",
)
@click.option("--profile-id", required=True, help="Delegator profile ID")
@click.option("--delegatee-id", required=True, help="Profile ID receiving the delegated power")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def profile_delegate(ctx, profile_id: str, delegatee_id: str, format: str):
    """Delegate a profile's voting power to another profile (caller-bound or admin)."""
    try:
        client = _coordinator_client(ctx)
        result = client.post(
            f"/v1/governance/profiles/{profile_id}/delegate",
            json={"delegatee_id": delegatee_id},
        )
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error delegating voting power: {e}", from_exception=e)


@profile.command(
    "power",
    epilog="""Examples:

  aitbc governance profile power --profile-id prof-1 --voting-power 250""",
)
@click.option("--profile-id", required=True, help="Profile ID to update")
@click.option("--voting-power", type=float, required=True, help="New own voting power (>= 0; admin only)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def profile_power(ctx, profile_id: str, voting_power: float, format: str):
    """Set a profile's own voting power (admin; fixes profiles stuck at 0)."""
    try:
        client = _coordinator_client(ctx)
        result = client.post(
            f"/v1/governance/profiles/{profile_id}/voting-power",
            json={"voting_power": voting_power},
        )
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error setting voting power: {e}", from_exception=e)


@profile.command(
    "show",
    epilog="""Examples:

  aitbc governance profile show --user-id 0xAlice""",
)
@click.option("--user-id", required=True, help="User ID the profile belongs to")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def profile_show(ctx, user_id: str, format: str):
    """Show a DAO governance profile by user ID (coordinator API read)."""
    try:
        client = _coordinator_client(ctx)
        result = client.get_json(f"/v1/governance-enhanced/profiles/{user_id}")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting governance profile: {e}", from_exception=e)


__all__ = ["governance"]
