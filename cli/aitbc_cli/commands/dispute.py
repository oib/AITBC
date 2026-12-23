"""Dispute and arbitration commands.

Two surfaces sit behind this group:

* the chain RPC (``/rpc/disputes/*`` on the blockchain node) carries the
  on-chain arbitration system — filing, evidence, arbitrator votes;
* the coordinator admin API (``/v1/admin/disputes/*``) rules on disputed *job
  payments*, which is a different object with its own authorisation. Only an
  operator or arbiter may call it — neither the customer who rejected the work
  nor the provider who did it can rule on their own dispute.

``resolve`` and ``auto-adjudicate`` are the coordinator commands; everything
else talks to the chain.
"""

from __future__ import annotations

import os
from typing import Any

import click
import httpx

from aitbc.blockchain.dispute_auth import (
    ACTION_AUTHORIZE_ARBITRATOR,
    ACTION_EVIDENCE,
    ACTION_FILE,
    ACTION_REVOKE_ARBITRATOR,
    ACTION_RESOLVE_ESCALATED,
    ACTION_VERIFY_EVIDENCE,
    ACTION_VOTE,
    new_dispute_proof_fields,
    sign_dispute_request,
)
from aitbc.crypto.crypto import sign_transaction_data
from aitbc.exceptions import AITBCError
from ..auth import ExpiredAdminToken
from ..config import get_config
from ..utils import output, resolve_output_format
from ..utils.error_handling import CLIError, abort, is_unauthorized
from ..utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    auth_client_kwargs,
    http_error_detail,
    server_answered_status,
)
from ..utils.wallet_loader import find_wallet_by_address, load_wallet_for_payment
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


def _coordinator_base_url(ctx, coordinator_url: str | None = None) -> str:
    """Return the coordinator base URL without a trailing /v1 path."""
    config = get_config()
    url = coordinator_url or ctx.obj.get("url") or config.coordinator_api_url or os.getenv("COORDINATOR_API_URL", "")
    if not url:
        return ""
    url = url.rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url


def _coordinator_client(ctx, coordinator_url: str | None = None, timeout: int | None = None) -> AITBCHTTPClient:
    """Return an HTTP client for the coordinator API."""
    config = get_config()
    url = _coordinator_base_url(ctx, coordinator_url)
    if not url:
        abort(ctx, "Coordinator URL not configured")

    # #2246: explicit --api-key > stored `auth login` credential (admin slot,
    # falling back to client) > config.api_key. The admin dispute routes are
    # JWT-gated; get_admin_token raises ExpiredAdminToken on an expired stored
    # JWT, which the command handlers already catch and abort on.
    return AITBCHTTPClient(
        base_url=url,
        timeout=timeout or config.timeout or 30,
        **auth_client_kwargs(
            ctx.obj.get("api_key") if ctx.obj else None,
            getattr(config, "api_key", None),
            credential="admin",
        ),
    )


def _is_not_found(network_error: NetworkError) -> bool:
    """True when the RPC error's underlying response was a 404.

    ``AITBCHTTPClient`` wraps ``requests.HTTPError`` in ``NetworkError``;
    the status lives on ``__cause__.response.status_code``.
    """
    response = getattr(network_error.__cause__, "response", None)
    return getattr(response, "status_code", None) == 404


def _chain_base_url(node_url: str | None) -> str:
    """Effective chain-RPC base URL: --node-url, config, then loopback."""
    config = get_config()
    return (node_url or config.blockchain_rpc_url or "http://127.0.0.1:8202").rstrip("/")


def _chain_client(
    ctx,
    node_url: str | None = None,
    timeout: int | None = None,
    wallet_address: str | None = None,
) -> AITBCHTTPClient:
    """Return an HTTP client for the blockchain node RPC.

    The read routes are open. The dispute mutations authenticate with a
    wallet signature over the request (#3052): ``X-Wallet-Address`` carries
    the claimed identity and ``signature``/``issued_at``/``nonce`` in the
    body carry the proof — ``TRUST_X_WALLET_ADDRESS`` no longer authorizes
    them, so they work from any client, not just loopback.
    """
    config = get_config()
    url = _chain_base_url(node_url)
    client_kwargs: dict[str, Any] = {"base_url": url, "timeout": timeout or config.timeout or 30}
    key = config.blockchain_rpc_api_key or ""
    if key:
        client_kwargs["api_key"] = key
    if wallet_address:
        client_kwargs["headers"] = {"X-Wallet-Address": wallet_address}
    return AITBCHTTPClient(**client_kwargs)


def _resolve_signing_wallet(
    ctx,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
) -> tuple[str, str]:
    """``(address, private_key)`` that signs dispute mutations (#3052).

    Resolution order — ``--wallet``, then ``AITBC_DEFAULT_WALLET``, then
    ``config.wallet_address`` (for which a matching file wallet is located
    so its key can sign). Unlike the old
    header-only flow a bare address is no longer a credential: without a
    usable private key the command aborts.
    """
    name = wallet_name or os.getenv("AITBC_DEFAULT_WALLET")
    if name:
        address, private_key, _ = load_wallet_for_payment(
            ctx,
            wallet_name=name,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            require_private_key=True,
        )
        if private_key:
            return address, private_key
        abort(ctx, f"Wallet '{name}' has no usable private key for signing dispute requests")
    configured = get_config().wallet_address
    if configured:
        path = find_wallet_by_address(configured)
        if path is not None:
            address, private_key, _ = load_wallet_for_payment(
                ctx,
                wallet_path=str(path),
                password=password,
                password_file=password_file,
                password_stdin=password_stdin,
                require_private_key=True,
            )
            if private_key:
                return address, private_key
    abort(
        ctx,
        "Dispute writes require a signing wallet: pass --wallet <name> (or set "
        "AITBC_DEFAULT_WALLET) naming a keystore that holds the private key. "
        "The node verifies a wallet signature over the request — a bare "
        "X-Wallet-Address header is no longer accepted (#3052).",
    )
    raise AssertionError("unreachable")  # abort always raises


def _resolve_dispute_chain_id(ctx, node_url: str | None) -> str:
    """Chain id of the node that will verify the signature (#3073).

    ``dispute_sign_data`` binds the *serving* node's chain id; the client
    learns it from ``GET /rpc/info`` — the same value the node resolves
    when verifying. An unreachable or chain-less node aborts here with a
    clearer error than a signature-mismatch 403 after the fact.
    """
    client = _chain_client(ctx, node_url)
    try:
        info = client.get("/rpc/info")
    except NetworkError as e:
        status = server_answered_status(e)
        if status is not None:
            abort(ctx, f"Node refused GET /rpc/info (HTTP {status}): {http_error_detail(e) or e}", from_exception=e)
        abort(ctx, f"Cannot reach node for chain id (GET /rpc/info): {e}", from_exception=e)
    chain_id = info.get("chain_id") if isinstance(info, dict) else None
    if not isinstance(chain_id, str) or not chain_id:
        abort(ctx, "Node did not report a chain_id via GET /rpc/info — cannot bind the dispute signature domain (#3073).")
        raise AssertionError("unreachable: abort always raises")
    return chain_id


def _signed_dispute_body(
    ctx,
    node_url: str | None,
    wallet_name: str | None,
    action: str,
    payload: dict[str, Any],
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    *,
    signing: tuple[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return ``(signer_address, body)`` with the signature fields added.

    The signature covers ``dispute_sign_data(action, address, payload,
    issued_at, nonce, chain_id)`` where ``payload`` is exactly the business
    fields posted and ``chain_id`` the serving node's resolved chain id —
    the node rebuilds both sides byte-for-byte (#3073 domain separation).
    ``signing`` lets a caller that already resolved the wallet (e.g. to mint
    a second signature over the same key) skip the second keystore read.
    """
    address, private_key = signing or _resolve_signing_wallet(ctx, wallet_name, password, password_file, password_stdin)
    chain_id = _resolve_dispute_chain_id(ctx, node_url)
    proof = new_dispute_proof_fields()
    signature = sign_dispute_request(
        private_key,
        action=action,
        address=address,
        payload=payload,
        issued_at=int(proof["issued_at"]),
        nonce=str(proof["nonce"]),
        chain_id=chain_id,
    )
    return address, {**payload, "signature": signature, **proof}


_DISPUTE_SIGNATURE_FORBIDDEN_DETAIL = "Invalid wallet signature"


def _chain_error(
    ctx,
    e: NetworkError,
    *,
    signer: str | None = None,
    node_url: str | None = None,
) -> None:
    """Abort on a chain-RPC failure, with the signing hint on auth failures.

    401 and a 403 whose body is exactly ``Invalid wallet signature`` mean the
    wallet proof failed — name the signer, node URL and keystore hint (#3052,
    #3937). Other 403 responses carry definite business refusals (e.g. filer not
    a participant); relay the server ``detail`` alone so a valid signature is
    not blamed on the wrong wallet (#4980). Remaining statuses use the generic
    Blockchain RPC error branch with the node's detail when present.
    """
    detail = http_error_detail(e)
    if is_unauthorized(e) or _is_dispute_signature_forbidden(e, detail):
        context = ""
        if signer:
            context += f" (signed as {signer})"
        context += f" against {_chain_base_url(node_url)}"
        server = f" Server said: {detail}." if detail else ""
        abort(
            ctx,
            f"Authentication failed{context}.{server} Dispute writes require "
            "--wallet <name> whose keystore holds the private key — the node "
            "verifies a wallet signature over the request (#3052); a bare "
            "X-Wallet-Address header is no longer accepted. On a multi-host "
            "fleet each arbitrator votes from the host holding its key — see "
            "docs/scenarios/55_dispute_lifecycle.md.",
            from_exception=e,
        )
    if _is_forbidden(e) and detail:
        abort(ctx, detail, from_exception=e)
    node_said = f" Node said: {detail}" if detail else ""
    abort(ctx, f"Blockchain RPC error: {e}{node_said}", from_exception=e)


def _is_forbidden(network_error: NetworkError) -> bool:
    """True when the RPC error's underlying response was a 403."""
    response = getattr(network_error.__cause__, "response", None)
    return getattr(response, "status_code", None) == 403


def _is_dispute_signature_forbidden(network_error: NetworkError, detail: str | None) -> bool:
    """True when a 403 means the signed proof failed, not a business-rule refusal."""
    return _is_forbidden(network_error) and detail == _DISPUTE_SIGNATURE_FORBIDDEN_DETAIL


NODE_URL_OPTION = click.option("--node-url", "node_url", default=None, help="Blockchain node RPC URL")
WALLET_OPTION = click.option(
    "--wallet",
    "wallet_name",
    default=None,
    help="Wallet name whose key signs this write (sends X-Wallet-Address + signature, #3052).",
)
COORDINATOR_URL_OPTION = click.option("--coordinator-url", "coordinator_url", default=None, help="Coordinator URL")
FORMAT_OPTION = click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")


@click.group(
    epilog="""Examples:

  aitbc dispute active

  aitbc dispute get 42

  aitbc dispute resolve job-7f31 --outcome refund --reason "spot-check mismatch\""""
)
def dispute():
    """File, inspect and rule on disputes: evidence, arbitrator votes, and payment rulings."""
    pass


# --------------------------------------------------------------------------
# chain RPC — filing and inspection
# --------------------------------------------------------------------------


@dispute.command(
    "file",
    epilog="""Examples:

  aitbc dispute file --agreement-id 12 --respondent 0xab07... --dispute-type ServiceQuality \\
      --reason "job never returned a result" --evidence-hash 0x9f2c...""",
)
@click.option("--agreement-id", "agreement_id", type=int, required=True, help="Agreement the dispute is raised against.")
@click.option("--respondent", required=True, help="Address of the party the dispute is filed against.")
# Values mirror DisputeType in
# apps/blockchain-node/src/aitbc_chain/contracts/dispute_resolution.py —
# the node 422s anything else (#4633).
@click.option(
    "--dispute-type",
    "dispute_type",
    type=click.Choice(["Performance", "Payment", "ServiceQuality", "Availability", "Other"]),
    required=True,
    help="Dispute category.",
)
@click.option("--reason", required=True, help="Why the dispute is being filed.")
@click.option("--evidence-hash", "evidence_hash", required=True, help="Hash of the supporting evidence.")
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def file_dispute(
    ctx,
    agreement_id,
    respondent,
    dispute_type,
    reason,
    evidence_hash,
    node_url,
    wallet_name,
    format,
    password,
    password_file,
    password_stdin,
):
    """File a new dispute against an agreement."""
    payload = {
        "agreement_id": agreement_id,
        "respondent": respondent,
        "dispute_type": dispute_type,
        "reason": reason,
        "evidence_hash": evidence_hash,
    }
    address = None
    try:
        address, body = _signed_dispute_body(
            ctx, node_url, wallet_name, ACTION_FILE, payload, password, password_file, password_stdin
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        result = client.post("/rpc/disputes/file", json=body)
        output(result, resolve_output_format(ctx, format), title="Dispute Filed")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error filing dispute against agreement {agreement_id}: {e}", from_exception=e)


@dispute.command(
    "active",
    epilog="""Examples:

  aitbc dispute active

  aitbc dispute active --format json""",
)
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def active(ctx, node_url, format):
    """List every dispute still open for arbitration."""
    try:
        client = _chain_client(ctx, node_url)
        result = client.get("/rpc/disputes/active")
        output(result, resolve_output_format(ctx, format), title="Active Disputes")
    except NetworkError as e:
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error listing active disputes: {e}", from_exception=e)


@dispute.command(
    "get",
    epilog="""Examples:

  aitbc dispute get 42""",
)
@click.argument("dispute_id", type=int)
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def get(ctx, dispute_id, node_url, format):
    """Show one dispute with its evidence and votes."""
    try:
        client = _chain_client(ctx, node_url)
        result = client.get(f"/rpc/disputes/{dispute_id}")
        output(result, resolve_output_format(ctx, format), title=f"Dispute {dispute_id}")
    except NetworkError as e:
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching dispute {dispute_id}: {e}", from_exception=e)


@dispute.command(
    "user",
    epilog="""Examples:

  aitbc dispute user 0xab07d2f4c1e8b95a3d60f7128e4b0c99a51f1d76""",
)
@click.argument("user_address")
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def user(ctx, user_address, node_url, format):
    """List the disputes an address is party to."""
    try:
        client = _chain_client(ctx, node_url)
        result = client.get(f"/rpc/disputes/user/{user_address}")
        output(result, resolve_output_format(ctx, format), title=f"Disputes for {user_address}")
    except NetworkError as e:
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching disputes for {user_address}: {e}", from_exception=e)


@dispute.command(
    "votes",
    epilog="""Examples:

  aitbc dispute votes 42""",
)
@click.argument("dispute_id", type=int)
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def votes(ctx, dispute_id, node_url, format):
    """Show the arbitration votes cast on a dispute."""
    try:
        client = _chain_client(ctx, node_url)
        # GET /rpc/disputes/{id}/votes returns a bare JSON array; get()
        # narrows via expect_object and raises TypeError on non-object
        # bodies (#552).
        result = client.get_json(f"/rpc/disputes/{dispute_id}/votes")
        output(result, resolve_output_format(ctx, format), title=f"Votes on Dispute {dispute_id}")
    except NetworkError as e:
        if _is_not_found(e):
            abort(ctx, f"Dispute {dispute_id} not found", from_exception=e)
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching votes for dispute {dispute_id}: {e}", from_exception=e)


@dispute.command(
    "vote",
    epilog="""Examples:

  aitbc dispute vote --dispute-id 42 --vote plaintiff --reasoning "evidence is conclusive\"""",
)
@click.option("--dispute-id", "dispute_id", type=int, required=True, help="Dispute being voted on.")
@click.option("--vote", type=click.Choice(["plaintiff", "defendant"]), required=True, help="Which side the vote favours.")
@click.option("--reasoning", required=True, help="Why the arbitrator ruled this way; recorded with the vote.")
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def vote(ctx, dispute_id, vote, reasoning, node_url, wallet_name, format, password, password_file, password_stdin):
    """Cast an arbitration vote on a dispute (arbitrators only)."""
    payload = {"dispute_id": dispute_id, "vote": vote, "reasoning": reasoning}
    address = None
    try:
        address, body = _signed_dispute_body(
            ctx, node_url, wallet_name, ACTION_VOTE, payload, password, password_file, password_stdin
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        result = client.post("/rpc/disputes/vote", json=body)
        output(result, resolve_output_format(ctx, format), title="Vote Submitted")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error voting on dispute {dispute_id}: {e}", from_exception=e)


@dispute.command(
    "rule-escalated",
    epilog="""Examples:

  aitbc dispute rule-escalated 8 --winner plaintiff --reason "tie broken by the owner\"""",
)
@click.argument("dispute_id", type=int)
@click.option(
    "--winner",
    type=click.Choice(["plaintiff", "defendant"]),
    required=True,
    help="Which side the ruling favours — the vote route's vocabulary.",
)
@click.option("--reason", "resolution_reason", required=True, help="Why the owner ruled this way; stored with the ruling.")
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def rule_escalated(
    ctx, dispute_id, winner, resolution_reason, node_url, wallet_name, format, password, password_file, password_stdin
):
    """Owner ruling on an escalated node dispute (contract owner only).

    Only once arbitration has failed — escalation is the precondition, never
    a shortcut around it. This is the chain-side dispute object; for disputed
    job payments see ``aitbc dispute resolve``.
    """
    payload = {"dispute_id": dispute_id, "winner": winner, "resolution_reason": resolution_reason}
    address = None
    try:
        address, body = _signed_dispute_body(
            ctx, node_url, wallet_name, ACTION_RESOLVE_ESCALATED, payload, password, password_file, password_stdin
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        result = client.post("/rpc/disputes/resolve-escalated", json=body)
        output(result, resolve_output_format(ctx, format), title="Escalated Dispute Ruled")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error ruling on escalated dispute {dispute_id}: {e}", from_exception=e)


# --------------------------------------------------------------------------
# chain RPC — evidence
# --------------------------------------------------------------------------


@dispute.group(
    "evidence",
    epilog="""Examples:

  aitbc dispute evidence list 42

  aitbc dispute evidence add --dispute-id 42 --evidence-hash 0x9f2c... \\
      --evidence-type transcript --description "coordinator job log\"""",
)
def evidence():
    """Submit, list and verify the evidence attached to a dispute."""
    pass


@evidence.command(
    "add",
    epilog="""Examples:

  aitbc dispute evidence add --dispute-id 42 --evidence-hash 0x9f2c... \\
      --evidence-type transcript --description "coordinator job log\"""",
)
@click.option("--dispute-id", "dispute_id", type=int, required=True, help="Dispute the evidence belongs to.")
@click.option("--evidence-hash", "evidence_hash", required=True, help="Content hash of the evidence.")
@click.option("--evidence-type", "evidence_type", required=True, help="Evidence category, e.g. transcript or receipt.")
@click.option("--description", required=True, help="What the evidence shows.")
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def evidence_add(
    ctx,
    dispute_id,
    evidence_hash,
    evidence_type,
    description,
    node_url,
    wallet_name,
    format,
    password,
    password_file,
    password_stdin,
):
    """Submit evidence for a dispute."""
    payload = {
        "dispute_id": dispute_id,
        "evidence_hash": evidence_hash,
        "evidence_type": evidence_type,
        "description": description,
    }
    address = None
    try:
        address, body = _signed_dispute_body(
            ctx, node_url, wallet_name, ACTION_EVIDENCE, payload, password, password_file, password_stdin
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        result = client.post("/rpc/disputes/evidence", json=body)
        output(result, resolve_output_format(ctx, format), title="Evidence Submitted")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error submitting evidence for dispute {dispute_id}: {e}", from_exception=e)


@evidence.command(
    "list",
    epilog="""Examples:

  aitbc dispute evidence list 42""",
)
@click.argument("dispute_id", type=int)
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def evidence_list(ctx, dispute_id, node_url, format):
    """List the evidence submitted for a dispute."""
    try:
        client = _chain_client(ctx, node_url)
        # GET /rpc/disputes/{id}/evidence returns a bare JSON array; get()
        # narrows via expect_object and raises TypeError on non-object
        # bodies (#552).
        result = client.get_json(f"/rpc/disputes/{dispute_id}/evidence")
        output(result, resolve_output_format(ctx, format), title=f"Evidence for Dispute {dispute_id}")
    except NetworkError as e:
        if _is_not_found(e):
            abort(ctx, f"Dispute {dispute_id} not found", from_exception=e)
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching evidence for dispute {dispute_id}: {e}", from_exception=e)


@evidence.command(
    "verify",
    epilog="""Examples:

  aitbc dispute evidence verify --dispute-id 42 --evidence-id 3

  aitbc dispute evidence verify --dispute-id 42 --evidence-id 3 --reject

Evidence ids are global across disputes, not per-dispute: dispute 42's
first piece of evidence may be id 7, not 1. List a dispute's evidence
with `aitbc dispute evidence list --dispute-id 42` to get the real ids.""",
)
@click.option("--dispute-id", "dispute_id", type=int, required=True, help="Dispute the evidence belongs to.")
@click.option(
    "--evidence-id",
    "evidence_id",
    type=int,
    required=True,
    help="Evidence entry to rule on (global id, not per-dispute).",
)
@click.option("--reject", "reject", is_flag=True, default=False, help="Mark the evidence as not verified instead of verified.")
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def evidence_verify(
    ctx, dispute_id, evidence_id, reject, node_url, wallet_name, format, password, password_file, password_stdin
):
    """Verify or reject a piece of evidence (arbitrators only)."""
    payload = {"dispute_id": dispute_id, "evidence_id": evidence_id, "verified": not reject}
    address = None
    try:
        address, body = _signed_dispute_body(
            ctx, node_url, wallet_name, ACTION_VERIFY_EVIDENCE, payload, password, password_file, password_stdin
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        result = client.post("/rpc/disputes/verify-evidence", json=body)
        output(result, resolve_output_format(ctx, format), title="Evidence Verification")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error verifying evidence {evidence_id}: {e}", from_exception=e)


# --------------------------------------------------------------------------
# chain RPC — arbitrators
# --------------------------------------------------------------------------


@dispute.group(
    "arbitrator",
    epilog="""Examples:

  aitbc dispute arbitrator list

  aitbc dispute arbitrator queue 0xab07...""",
)
def arbitrator():
    """Inspect the arbitrator registry and the caseload assigned to each one."""
    pass


@arbitrator.command(
    "list",
    epilog="""Examples:

  aitbc dispute arbitrator list""",
)
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def arbitrator_list(ctx, node_url, format):
    """List every authorized arbitrator."""
    try:
        client = _chain_client(ctx, node_url)
        result = client.get("/rpc/disputes/arbitrators")
        output(result, resolve_output_format(ctx, format), title="Authorized Arbitrators")
    except NetworkError as e:
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error listing arbitrators: {e}", from_exception=e)


@arbitrator.command(
    "queue",
    epilog="""Examples:

  aitbc dispute arbitrator queue 0xab07d2f4c1e8b95a3d60f7128e4b0c99a51f1d76""",
)
@click.argument("arbitrator_address")
@NODE_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def arbitrator_queue(ctx, arbitrator_address, node_url, format):
    """List the disputes assigned to an arbitrator."""
    try:
        client = _chain_client(ctx, node_url)
        result = client.get(f"/rpc/disputes/arbitrators/{arbitrator_address}")
        output(result, resolve_output_format(ctx, format), title=f"Caseload for {arbitrator_address}")
    except NetworkError as e:
        abort(ctx, f"Blockchain RPC error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching caseload for {arbitrator_address}: {e}", from_exception=e)


def _contract_owner_signature(private_key: str, *, action: str, arbitrator_address: str) -> str:
    """Sign the owner proof the DisputeResolution contract verifies (#4632).

    ``authorize_arbitrator``/``revoke_arbitrator`` recover the signer over
    ``keccak(canonical-json {action, arbitrator_address[, reputation_score]})``
    — byte-identical to what :func:`sign_transaction_data` produces, so the
    same wallet key that authenticates the request also proves ownership
    on-chain. The RPC layer always grants ``reputation_score=1``; revocation
    signs no score field.
    """
    sign_data: dict[str, Any] = {"action": action, "arbitrator_address": arbitrator_address}
    if action == "authorize_arbitrator":
        sign_data["reputation_score"] = 1
    return sign_transaction_data(sign_data, private_key)


@arbitrator.command(
    "authorize",
    epilog="""Examples:

  aitbc dispute arbitrator authorize 0xab07... --wallet operator

  aitbc dispute arbitrator authorize 0xab07... --revoke --wallet operator""",
)
@click.argument("arbitrator_address")
@click.option("--revoke", is_flag=True, default=False, help="Revoke authorization instead of granting it.")
@click.option(
    "--signature",
    "owner_signature",
    default=None,
    help="Owner signature authorising the change; signed from --wallet when omitted.",
)
@NODE_URL_OPTION
@WALLET_OPTION
@wallet_password_options
@FORMAT_OPTION
@click.pass_context
def arbitrator_authorize(
    ctx,
    arbitrator_address,
    revoke,
    owner_signature,
    node_url,
    wallet_name,
    format,
    password,
    password_file,
    password_stdin,
):
    """Grant or revoke arbitrator rights for an address (owner only).

    The request carries the same wallet-signature proof as the other dispute
    writes (#3052/#4632) — ``--wallet`` must name the dispute owner's keystore.
    The contract additionally verifies ``owner_signature`` over the grant
    payload; it is produced from the same key automatically unless
    ``--signature`` supplies one.
    """
    action = "Revoked" if revoke else "Authorized"
    address = None
    try:
        signing = _resolve_signing_wallet(ctx, wallet_name, password, password_file, password_stdin)
        address = signing[0]
        if not owner_signature:
            owner_signature = _contract_owner_signature(
                signing[1],
                action="revoke_arbitrator" if revoke else "authorize_arbitrator",
                arbitrator_address=arbitrator_address,
            )
        payload: dict[str, Any] = {"arbitrator_address": arbitrator_address, "owner_signature": owner_signature}
        if not revoke:
            # #2524: revocation is its own route — posting authorized=false
            # to /authorize used to be ignored and the node granted anyway.
            payload["authorized"] = True
        address, body = _signed_dispute_body(
            ctx,
            node_url,
            wallet_name,
            ACTION_REVOKE_ARBITRATOR if revoke else ACTION_AUTHORIZE_ARBITRATOR,
            payload,
            password,
            password_file,
            password_stdin,
            signing=signing,
        )
        client = _chain_client(ctx, node_url, wallet_address=address)
        path = "/rpc/disputes/arbitrators/revoke" if revoke else "/rpc/disputes/arbitrators/authorize"
        result = client.post(path, json=body)
        output(result, resolve_output_format(ctx, format), title=f"Arbitrator {action}")
    except NetworkError as e:
        _chain_error(ctx, e, signer=address, node_url=node_url)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error updating arbitrator {arbitrator_address}: {e}", from_exception=e)


# --------------------------------------------------------------------------
# coordinator admin — payment rulings
# --------------------------------------------------------------------------


@dispute.command(
    "resolve",
    epilog="""Examples:

  aitbc dispute resolve job-7f31 --outcome refund --reason "spot-check mismatch"

  aitbc dispute resolve job-7f31 --outcome release --reason "output matches the spec\"""",
)
@click.argument("job_id")
@click.option(
    "--outcome",
    type=click.Choice(["refund", "release"]),
    required=True,
    help="Whether the escrow returns to the buyer (refund) or pays the provider (release).",
)
@click.option("--reason", required=True, help="The ruling, recorded on the settlement (1-500 characters).")
@click.option("--yes", "assume_yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@COORDINATOR_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def resolve(ctx, job_id, outcome, reason, assume_yes, coordinator_url, format):
    """Rule on a disputed job payment (operator or arbiter only).

    This is for job payments only — it rules through the coordinator and never
    touches the node's arbitration disputes. For the owner's ruling on an
    escalated node dispute use ``aitbc dispute rule-escalated``.

    A refund that settles also slashes the provider bond, so this moves money in
    both directions and cannot be undone from the CLI.
    """
    if not assume_yes:
        click.confirm(f"{outcome.capitalize()} the disputed payment for job {job_id}?", abort=True)
    payload = {"outcome": outcome, "reason": reason}
    try:
        client = _coordinator_client(ctx, coordinator_url)
        result = client.post(f"/v1/admin/disputes/{job_id}/resolve", json=payload)
        output(result, resolve_output_format(ctx, format), title="Dispute Resolved")
    except ExpiredAdminToken as e:
        abort(ctx, str(e))
    except NetworkError as e:
        abort(ctx, f"Coordinator API error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error resolving dispute for job {job_id}: {e}", from_exception=e)


@dispute.command(
    "auto-adjudicate",
    epilog="""Examples:

  aitbc dispute auto-adjudicate

  aitbc dispute auto-adjudicate --yes --format json""",
)
@click.option("--yes", "assume_yes", is_flag=True, default=False, help="Skip the confirmation prompt.")
@COORDINATOR_URL_OPTION
@FORMAT_OPTION
@click.pass_context
def auto_adjudicate(ctx, assume_yes, coordinator_url, format):
    """Auto-resolve every dispute whose spot-check evidence proves a mismatch (S-3).

    Disputes without spot-check evidence are left for `aitbc dispute resolve`.
    Each auto-refund also slashes the provider bond, so one call can settle
    several payments.
    """
    if not assume_yes:
        click.confirm("Auto-adjudicate all disputes with conclusive spot-check evidence?", abort=True)
    try:
        client = _coordinator_client(ctx, coordinator_url)
        result = client.post("/v1/admin/disputes/auto-adjudicate", json={})
        output(result, resolve_output_format(ctx, format), title="Auto-Adjudication")
    except ExpiredAdminToken as e:
        abort(ctx, str(e))
    except NetworkError as e:
        abort(ctx, f"Coordinator API error: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error auto-adjudicating disputes: {e}", from_exception=e)
