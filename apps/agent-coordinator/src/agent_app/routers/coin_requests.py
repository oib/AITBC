"""Coin request registration and execution endpoints.

Ported from the Hermes service in v0.5.9 §2. These are hub-only endpoints. `/execute`
signs and submits a blockchain transaction from the faucet wallet (FAUCET_* keys,
#3406); `/register` is how a request that originated on a follower island gets a row
here first.

Authority note (V23-62, tightened #3401): the stored request is the authority for *what* gets paid.
The API key answers "may this caller ask the hub to execute something", which is a
much weaker question than "may this payment happen"; `FOLLOWER_API_KEY` is deliberately
distributed to every follower and must be treated as public, so on its own it would
authorise an arbitrary treasury transfer. The amount and destination therefore come
from the row, never from the request body, a request that the hub has not itself
recorded as approved is refused rather than paid on the caller's word, and automatic
approval is bound to registered agent identities and re-budgeted at payment time.

Which is why `/register` cannot simply write an approved row on request — that would
hand back exactly what `/execute` stopped giving away, one call further along. It
writes a row under the hub's own coin-request policy instead: within the policy the request
is approved and the island keeps working unattended, outside it the request waits for
an operator. See `services.coin_request_policy`.
"""

import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, field_validator
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.coin_request_claims import (
    EXECUTION_CLAIM_LIVE_SECONDS,
    EXECUTION_CLAIM_PREFIX,
    claim_age_seconds,
    claim_nonce,
    scan_claimed_attempt_on_chain,
)
from aitbc.crypto import FaucetTransactionService as TransactionService  # #3406: FAUCET_*-only, no GENESIS_* treasury fallback
from aitbc.crypto.signature_recovery import canonical_address

from ..services.agent_auth import AgentPrincipal, optional_agent
from aitbc.crypto.transaction_service import FAUCET_SIGNER_LOCK
from aitbc.exceptions import AITBCError
from aitbc.rate_limiting import rate_limit
from aitbc.db import get_db_session
from aitbc.models import CoinRequest, CoinRequestStatus
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS, format_ait

from ..services import coin_request_policy

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    AITBCError,
    SQLAlchemyError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)

router = APIRouter(prefix="/api/v1/agent/coin-requests", tags=["coin-requests"])

# Canonical blockchain fee — the same DEFAULT_TX_FEE_UNITS (0.01 AIT) the
# WS coin grant and the CLI signer pay. The old literal 10 signed /execute
# payouts at a near-zero fee on the same faucet nonce, so a WS grant
# replaced the pending /execute tx in the mempool and the coin-request row
# kept the dropped hash as paid (#3407).
TRANSACTION_FEE = DEFAULT_TX_FEE_UNITS

# EXECUTION_CLAIM_PREFIX / EXECUTION_CLAIM_LIVE_SECONDS and the claim-scan
# helpers live in aitbc.coin_request_claims (#4389) — the CLI's
# `coin-requests reopen` runs the same chain/mempool scan, so the two
# callers cannot drift. Imported above; the names stay module-level here
# for existing tests and monkeypatching.

# How long a registered request stays executable. #5253 (operator decision,
# 24 Dec): an automatic approval can be paid out for ONE HOUR — after that it
# lapses, stops counting against the rolling budgets, and the wallet may ask
# again. Rows waiting on an operator (manual) keep 24 hours, before and after
# the approval, and a payment that has started never lapses.
REQUEST_TTL = timedelta(hours=24)
AUTO_APPROVAL_TTL = timedelta(hours=1)

# Largest amount CoinRequest.amount (a SQLite INTEGER column) can store.
_MAX_STORABLE_AMOUNT = 2**63 - 1

# #3414: /register used to store request_id/sender/wallet_address/recipient
# unbounded and unvalidated — a whitespace-padded id slipped past the
# idempotency check as a *different* request, and arbitrary text landed in
# the ledger verbatim. Identifier fields are stripped and must match the
# protocol charset; the wallet is stored in canonical EIP-55 form.
_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _validated_identifier(value: Any, field: str) -> str:
    """Strip + bound an identifier field; raise ValueError → 422 on abuse."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field} must not be empty")
    if not _ID_RE.fullmatch(stripped):
        raise ValueError(f"{field} must be 1-128 chars of [A-Za-z0-9_.:@-]")
    return stripped


def _require_api_key(x_api_key: str | None) -> None:
    """Answer only "may this caller ask", never "may this payment happen".

    Two keys open these two endpoints, and the difference is the point (V23-68).

    `FOLLOWER_API_KEY` is deliberately published — the hub operator provisions
    it to every follower via the node's `blockchain.env`, so it must be treated
    as a public capability token, not a secret. It reaches nothing but
    `/register` and `/execute`, and neither pays outside the hub's own
    coin-request policy: `/execute` takes the amount and destination from the
    stored row, `/register` writes rows the policy has ruled on, auto-approval
    requires the payout wallet to be a registered agent's proven
    `identity_address`, and the rolling auto-grant budgets are enforced again
    at payment time (#3401).

    `COORDINATOR_API_KEY` is not that kind of key, whatever its name suggests. It also
    authenticates the agent WebSocket, where `agent_id` is a query parameter and the key is
    the only check — so it connects *as any agent* and reaches `request_coins_handler`, which
    signs and submits on the spot. `aitbc.auth.dependencies.require_miner_api_key` only
    accepts keys listed in `MINER_API_KEYS`, so `COORDINATOR_API_KEY` is no longer a miner
    credential on coordinator-api's miner, settlement and market routers. It is still
    accepted here so hub operators keep working, and it must stay off the public file.

    `SECRET_KEY` and `COORDINATOR_API_KEY` were once accepted for the same
    reason (#1855): both are cluster-shared credentials — `SECRET_KEY` is
    loaded by every service — so one env leak yielded faucet authority plus
    (via `shared_key_principal`) a hub admin principal. They are now accepted
    only under the explicit `AITBC_ALLOW_LEGACY_SHARED_KEYS=1` migration
    hatch; the dedicated `FOLLOWER_API_KEY` is the only key these routes
    trust by default.
    """
    from ..services.agent_auth import const_time_text_eq, legacy_shared_keys_allowed

    offered = x_api_key or ""
    names = ["FOLLOWER_API_KEY"]
    if legacy_shared_keys_allowed():
        names += ["COORDINATOR_API_KEY", "SECRET_KEY"]
    accepted = [os.getenv(name) or "" for name in names]
    # Constant-time across every configured key; the number of keys is not secret and
    # comparing them one at a time with `==` leaks where the first mismatch is.
    # #3428: bytes compare — a non-ASCII X-Api-Key must 401, not 500.
    if not offered or not any(const_time_text_eq(offered, candidate) for candidate in accepted if candidate):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


class RegisterRequest(BaseModel):
    """A coin request raised on a follower island, presented to the hub for a decision."""

    request_id: str
    sender: str
    amount: int
    wallet_address: str
    recipient: str | None = None

    @field_validator("request_id", "sender", mode="after")
    @classmethod
    def _validate_identifier(cls, v: str, info) -> str:
        return _validated_identifier(v, info.field_name)

    @field_validator("wallet_address", mode="after")
    @classmethod
    def _validate_wallet(cls, v: str) -> str:
        if not isinstance(v, str) or not _EVM_ADDRESS_RE.fullmatch(v.strip()):
            raise ValueError("wallet_address must be a 0x-prefixed 20-byte hex address")
        # Store the canonical EIP-55 form so case variants cannot fork the
        # idempotency comparison or the prior-grant wallet probe (#3414).
        return canonical_address(v.strip())

    @field_validator("recipient", mode="after")
    @classmethod
    def _validate_recipient(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return _validated_identifier(stripped, "recipient") if stripped else None

    @field_validator("amount", mode="before")
    @classmethod
    def _reject_bool_amount(cls, v: object) -> object:
        # Pydantic lax-mode coerces JSON `true` to int 1 — a boolean is not a
        # coin amount (#v11 money fuzz round 4). Reject before coercion.
        if isinstance(v, bool):
            raise ValueError("amount must be an integer, not a boolean")
        return v


@router.post("/register")
# Per-IP on top of the global middleware: a faucet drain only needs a few
# requests a minute to be worth it, so this route gets a much tighter bucket
# than the service-wide 100/min.
@rate_limit(rate=30, per=60)
def register_coin_request(
    request: Request,
    req: RegisterRequest,
    x_api_key: str | None = Header(default=None),
    principal: Annotated[AgentPrincipal | None, Depends(optional_agent)] = None,
) -> dict[str, Any]:
    """Record a follower's coin request here so it can later be executed.

    The hub decides the status; the caller only supplies the facts. Registering is
    idempotent on `request_id` so a retry after a lost response is safe, and a second
    registration that contradicts the first is refused rather than allowed to overwrite
    an amount the hub has already ruled on.
    """
    _require_api_key(x_api_key)

    # #5171: an authenticated caller is bound to their own identity. Naming
    # another agent's id or wallet needs proof that it is the caller's own —
    # the signed principal IS that proof, so a contradiction is a 422, and a
    # consistent request stamps the row proven. Unproven rows count in the
    # prior-grant probe only for their exact (sender, wallet) pair, so a
    # stranger's row can never squat another agent's first grant.
    sender_proven = 0
    if principal is not None and principal.agent_id != "hub-coordinator":
        if req.sender != principal.agent_id:
            raise HTTPException(
                status_code=422,
                detail="Authenticated requests must name their own agent id as sender",
            )
        if principal.wallet is not None and canonical_address(req.wallet_address) != canonical_address(principal.wallet):
            raise HTTPException(
                status_code=422,
                detail="Authenticated requests must name their own identity wallet",
            )
        # #5253: PROVEN means the caller demonstrated key-holding of the
        # receiving wallet — the signed principal carries the registry-bound
        # identity address, and verifying the signature against it is the
        # proof. A login whose principal carries no wallet (operator-minted
        # logins, wallet-less accounts) proves nothing about the payout
        # address, so it must not stamp the row proven even though the
        # sender consistency checks above passed.
        if principal.wallet is not None:
            sender_proven = 1

    if req.amount <= 0:
        raise HTTPException(status_code=422, detail="Amount must be positive")
    if req.amount > _MAX_STORABLE_AMOUNT:
        # The CoinRequest.amount column is a SQLite INTEGER; anything past
        # int64 overflows at INSERT with an unhandled OverflowError -> 500 on
        # a money path (#v11 money fuzz round 4). Policy ceilings bound what
        # can be *approved*; this bounds what can be *stored*.
        raise HTTPException(status_code=422, detail="Amount too large")

    with get_db_session() as session:
        # BEGIN IMMEDIATE takes the sqlite write lock before the prior-grant
        # probe runs, so the idempotency check, coin_request_policy.decide and
        # the INSERT are one atomic step against every other connection —
        # including other uvicorn workers sharing this file. Without it two
        # concurrent registrations with different request_ids but the same
        # destination both pass has_prior_grant and both land APPROVED (#1580).
        # Same mechanism the WS first-grant claim uses in agent_stream.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        existing = session.query(CoinRequest).filter(CoinRequest.id == req.request_id).first()
        if existing is not None:
            # Compare wallets in canonical form too: rows registered before
            # #3414 may hold a non-checksum spelling of the same address.
            if (
                int(existing.amount or 0) != req.amount
                or canonical_address(str(existing.wallet_address or "")) != req.wallet_address
                or str(existing.sender) != req.sender
            ):
                logger.warning(
                    "Register refused: %s already exists for %s to %s, re-registered as %s to %s",
                    req.request_id,
                    existing.amount,
                    existing.wallet_address,
                    req.amount,
                    req.wallet_address,
                )
                raise HTTPException(
                    status_code=409,
                    detail=f"Coin request {req.request_id} is already registered with different terms",
                )
            status = existing.status
            # #5253: an approved row past its expires_at can never pay — the
            # execute path refuses it. Re-registering its id must not answer
            # bare "approved" (the small-fix the auditor asked for): the
            # caller reads approval where only a corpse sits. The row keeps
            # its database status until the sweeper runs; the answer tells
            # the truth now.
            status_text = status.value if status is not None else "unknown"
            reason_text = "already registered"
            if (
                status is CoinRequestStatus.APPROVED
                and existing.expires_at is not None
                and existing.expires_at < datetime.now(UTC).replace(tzinfo=None)
                and existing.transaction_hash is None
            ):
                status_text = "lapsed"
                reason_text = "already registered — the automatic approval has lapsed and can no longer be paid; register a fresh request"
            return {
                "request_id": req.request_id,
                "status": status_text,
                "amount": int(existing.amount or 0),
                "wallet_address": str(existing.wallet_address),
                "already_registered": True,
                "reason": reason_text,
            }

        status, reason = coin_request_policy.decide(session, req.sender, req.amount, req.wallet_address, sender_proven)
        now = datetime.now(UTC).replace(tzinfo=None)
        approved = status is CoinRequestStatus.APPROVED
        session.add(
            CoinRequest(
                id=req.request_id,
                sender=req.sender,
                recipient=req.recipient or os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator")),
                amount=req.amount,
                wallet_address=req.wallet_address,
                status=status,
                approval_mode="automatic" if approved else "manual",
                approved_by="coin-request-policy" if approved else None,
                approved_at=now if approved else None,
                created_at=now,
                expires_at=now + (AUTO_APPROVAL_TTL if approved else REQUEST_TTL),
                audit_log=f"Registered by follower at {now.isoformat()} | {status.value}: {reason}",
                sender_proven=sender_proven,
            )
        )

    logger.info("Registered coin request %s for %s: %s — %s", req.request_id, req.sender, status.value, reason)
    expires_at = now + (AUTO_APPROVAL_TTL if approved else REQUEST_TTL)
    return {
        "request_id": req.request_id,
        "status": status.value,
        "amount": req.amount,
        "wallet_address": req.wallet_address,
        "already_registered": False,
        "reason": reason,
        "expires_at": expires_at.isoformat(),
    }


class RemoteExecuteRequest(BaseModel):
    """Request to execute an approved coin request forwarded from a follower node.

    Only ``request_id`` is used. The other fields are accepted for wire compatibility
    with deployed CLIs and logged when they disagree with the stored request, but they
    do not influence the payment — see the module docstring.
    """

    request_id: str
    sender: str | None = None
    amount: int | None = None
    wallet_address: str | None = None
    approved_by: str = "cli"


def _genesis_balance(tx_service: TransactionService) -> int:
    """Balance probe that fails closed: a failed probe is not a zero
    balance (#3092)."""
    address = tx_service.genesis_address
    if not address:
        raise HTTPException(
            status_code=503,
            detail="FAUCET_ADDRESS not configured on this node",
        )
    try:
        return tx_service.get_balance(address)
    except (AITBCError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise HTTPException(status_code=503, detail="faucet balance probe failed") from e


def _warn_on_mismatch(req: RemoteExecuteRequest, stored_amount: int, stored_address: str) -> None:
    """Log a body that disagrees with the stored request; it is ignored either way."""
    if req.amount is not None and req.amount != stored_amount:
        logger.warning(
            "Execute request %s asked for amount %s but the approved request is %s — using the approved amount",
            req.request_id,
            req.amount,
            stored_amount,
        )
    if req.wallet_address is not None and req.wallet_address != stored_address:
        logger.warning(
            "Execute request %s named destination %s but the approved request pays %s — using the approved destination",
            req.request_id,
            req.wallet_address,
            stored_address,
        )


def _stored_hash_chain_state(tx_hash: str) -> str:
    """Probe the node for a plain stored payout hash (#5106).

    ``"found"`` — the node has the hash (sealed or pooled) and it is not a
    rejected corpse; ``"lost"`` — *proven* absent (the endpoint's 404
    covers the sealed table AND the mempool, #3026) or sealed rejected,
    meaning the value never moved; ``"unknown"`` — the probe itself
    failed. Unknown is never lost and never life: callers fail closed.
    """
    try:
        from aitbc.network import AITBCHTTPClient

        tx_service = TransactionService()
        rpc_url = str(getattr(tx_service, "rpc_url", "") or "").rstrip("/")
        if not rpc_url:
            return "unknown"
        client = AITBCHTTPClient(base_url=rpc_url, timeout=15)
        try:
            resp = client.session.get(f"{rpc_url}/rpc/transaction/{tx_hash}", timeout=15)
        except Exception:  # noqa: BLE001
            # transport failure — unknown, never death
            return "unknown"
        status_code = getattr(resp, "status_code", None)
        if status_code == 404:
            return "lost"
        if status_code != 200:
            return "unknown"
        try:
            record = resp.json()
        except ValueError:
            return "unknown"
        if isinstance(record, dict) and str(record.get("status") or "").lower() == "rejected":
            return "lost"
        return "found"
    except _OPS_ERRORS:
        logger.exception("Stored-hash chain probe failed for %s", tx_hash)
        return "unknown"


def _replay_response(request_id: str, existing_hash: str | None, amount: int, recipient: str) -> dict[str, Any] | None:
    """Idempotent-replay handling: None means proceed to execution."""
    if not existing_hash:
        return None
    if str(existing_hash).startswith(EXECUTION_CLAIM_PREFIX):
        # An earlier attempt may have been accepted by the node after its
        # response was lost (#851): the claim carries that attempt's
        # signed nonce, so check the chain before deciding — a retry that
        # finds it returns the first tx instead of paying twice.
        recovered = _recover_claimed_attempt(request_id, existing_hash, amount, recipient)
        if recovered is not None:
            logger.info("Execute request %s recovered the first attempt's tx", request_id)
            return {
                "success": True,
                "already_executed": True,
                "request_id": request_id,
                "tx_hash": recovered,
                "amount": amount,
                "recipient": recipient,
            }
        raise HTTPException(
            status_code=409,
            detail=f"Coin request {request_id} is already being executed",
        )
    # #5106: a stored hash counts as paid only while the chain actually
    # has it. A tx dropped from the pool after admission leaves the row
    # claiming a payment that never landed — replaying that hash as final
    # told the agent its coins arrived when nothing did. Probe the node
    # first: a proven absence (or a sealed rejection — the value never
    # moved) is reported as lost and the row keeps its hash for the
    # operator's reconcile/reopen step; an unreadable chain is not proof
    # of life either, so the replay fails closed and retries.
    chain_state = _stored_hash_chain_state(str(existing_hash))
    if chain_state == "lost":
        logger.error(
            "Execute replay for %s: stored transaction %s is not on chain or in the pool "
            "— the grant did not land; reconcile/reopen the row before paying again (#5106)",
            request_id,
            existing_hash,
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"Coin request {request_id}'s stored transaction {existing_hash} is lost — "
                "not on chain or in the pool. The grant did not land; reconcile/reopen the row before retrying."
            ),
        )
    if chain_state != "found":
        logger.warning("Execute replay for %s deferred: chain probe for %s unreadable", request_id, existing_hash)
        raise HTTPException(
            status_code=503,
            detail=f"Could not verify coin request {request_id}'s stored transaction against the chain — retry",
        )
    logger.info("Execute request %s replayed; returning the original transaction", request_id)
    return {
        "success": True,
        "already_executed": True,
        "request_id": request_id,
        "tx_hash": existing_hash,
        "amount": amount,
        "recipient": recipient,
    }


def _gate_request_status(request_id: str, status: Any, expires_at: Any) -> None:
    """Refuse execution unless the request is APPROVED and unexpired; flips
    an approved-but-expired row to EXPIRED so it stops looking spendable."""
    # expires_at bounds how long a registered request stays executable
    # (REQUEST_TTL). An approved-but-expired grant must not disburse (#1579):
    # flip it to EXPIRED so the row stops looking spendable and refuse. Rows
    # already claimed or paid returned above — expiry never strands
    # reconciliation of a payment that already happened.
    if status == CoinRequestStatus.APPROVED and expires_at is not None and expires_at < datetime.now(UTC).replace(tzinfo=None):
        with get_db_session() as session:
            row = (
                session.query(CoinRequest)
                .filter(CoinRequest.id == request_id, CoinRequest.status == CoinRequestStatus.APPROVED)
                .first()
            )
            if row is not None:
                row.status = CoinRequestStatus.EXPIRED
                row.audit_log = (row.audit_log or "") + (
                    f" | Auto-expired at {datetime.now(UTC).isoformat()} — expires_at {expires_at.isoformat()} passed"
                )
        logger.warning("Execute refused: request %s expired at %s before execution", request_id, expires_at)
        raise HTTPException(
            status_code=409,
            detail=f"Coin request {request_id} expired at {expires_at.isoformat()} before it was executed",
        )

    if status != CoinRequestStatus.APPROVED:
        status_name = status.value if status is not None else "unknown"
        logger.warning("Execute refused: request %s has status %s", request_id, status_name)
        raise HTTPException(
            status_code=409,
            detail=f"Coin request {request_id} is not approved (status: {status_name})",
        )


def _claim_for_execution(request_id: str, amount: int, approval_mode: str | None) -> str:
    """#4388: pay-time budget gate and execution claim in ONE BEGIN IMMEDIATE.

    The old path summed paid auto-grants in its own session, released it,
    then CAS-claimed the row in a third transaction — N concurrent executes
    on different request_ids all read the same ``spent``, all passed the
    budget, and all paid (the WS grant path already serializes this under
    ``_budgeted_claim_coin_request``'s BEGIN IMMEDIATE, #1658). The claim
    marker (``transaction_hash IS NOT NULL``) is exactly what
    ``AUTO_GRANTED_SPEND_SQL`` counts as spent, so checking the budget
    inside the same write-locked step that sets the marker makes a
    concurrent execute's SUM already include the winner's in-flight claim.

    ``manual`` rows skip the budget — an operator's approval is the
    authority — but still claim under the same lock. Runs after the faucet
    balance check deliberately: a claim taken before a 503 would strand
    the row behind an ``EXECUTION_CLAIM_PREFIX`` marker with no submit
    path to release it.
    """
    claim = f"{EXECUTION_CLAIM_PREFIX}{datetime.now(UTC).isoformat()}"
    with get_db_session() as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if approval_mode == "automatic":
            budget_ok, budget_reason = coin_request_policy.auto_execute_budget_allows(session, amount)
            if not budget_ok:
                logger.warning("Execute refused: %s — %s", request_id, budget_reason)
                raise HTTPException(
                    status_code=429,
                    detail=f"Automatic coin budget exhausted for {request_id}: {budget_reason}. Retry after the window slides.",
                )
        claimed = (
            session.query(CoinRequest)
            .filter(
                CoinRequest.id == request_id,
                CoinRequest.status == CoinRequestStatus.APPROVED,
                CoinRequest.transaction_hash.is_(None),
                # Re-check expiry inside the claim itself: the status read
                # above and this UPDATE are not one transaction, so a request
                # can cross its expires_at — or be swept to EXPIRED — in
                # between (#1579).
                (CoinRequest.expires_at.is_(None))
                | (func.julianday(CoinRequest.expires_at) > func.julianday(datetime.now(UTC).replace(tzinfo=None))),
            )
            .update(
                # #5170: the claim is the money-commitment moment — the
                # budget windows count payments by this time, so a row
                # registered early and executed late still lands in the
                # window it drains.
                {"transaction_hash": claim, "executed_at": datetime.now(UTC).replace(tzinfo=None)},
                synchronize_session=False,
            )
        )
        if not claimed:
            logger.warning("Execute refused: request %s was claimed by a concurrent call", request_id)
            raise HTTPException(status_code=409, detail=f"Coin request {request_id} is already being executed")
    return claim


def _prepare_attempt(tx_service: Any, request_id: str, claim: str, amount: int, recipient: str) -> tuple[str, dict]:
    """Sign the payment and fold the attempt nonce into the claim
    (CAS on the marker we wrote). Returns (nonce_claim_marker, signed_tx).
    Raises before this returns only for pre-submit failures, so the caller's
    claim marker is still the plain one and safe to release (#851)."""
    signed_tx = tx_service.generate_signed_transaction(to_address=recipient, amount=amount, fee=TRANSACTION_FEE)
    if not signed_tx:
        raise HTTPException(status_code=500, detail="Failed to generate signed transaction")

    # Fold the attempt's nonce into the claim: if the submit below dies
    # ambiguously the row keeps it, and a retry reconciles by nonce —
    # the signed body cannot be hashed the node's way before submit (the
    # node normalizes first, adding `value`), so no `tx=` marker is
    # written (#3408: the old attempt hash could never match).
    nonce_claim = f"{claim}:nonce={signed_tx.get('nonce')}"
    with get_db_session() as session:
        folded = (
            session.query(CoinRequest)
            .filter(CoinRequest.id == request_id, CoinRequest.transaction_hash == claim)
            .update({"transaction_hash": nonce_claim}, synchronize_session=False)
        )
    if not folded:
        # #3400: the claim marker we wrote is gone — a concurrent recovery
        # released it or another call owns the row now. Submitting anyway
        # would pay a request someone else is also paying: abort BEFORE the
        # signed tx ever reaches the node.
        logger.error("Execute aborted for %s: claim %s was taken over before submit", request_id, claim)
        raise HTTPException(status_code=409, detail=f"Coin request {request_id} is already being executed")
    return nonce_claim, signed_tx


def _submit_signed_tx(tx_service: Any, signed_tx: dict) -> str:
    """POST the signed tx; returns the node's transaction hash."""
    from aitbc.network import AITBCHTTPClient

    http_client = AITBCHTTPClient(base_url=tx_service.rpc_url, timeout=30)
    result = http_client.post("/rpc/transaction", json=signed_tx)
    tx_hash: str = result.get("transaction_hash") or ""
    if not tx_hash:
        raise HTTPException(status_code=502, detail="Blockchain did not return a transaction hash")
    return tx_hash


@router.post("/execute")
@rate_limit(rate=20, per=60)
def remote_execute_coin_request(
    request: Request, req: RemoteExecuteRequest, x_api_key: str | None = Header(default=None)
) -> dict[str, Any]:
    """
    Execute an approved coin request forwarded from a follower node.
    Hub-only endpoint — authenticated by FOLLOWER_API_KEY (COORDINATOR_API_KEY only
    under the AITBC_ALLOW_LEGACY_SHARED_KEYS migration hatch, see _require_api_key).
    Signs and submits the transaction using the faucet wallet.
    """
    _require_api_key(x_api_key)

    with get_db_session() as session:
        stored = session.query(CoinRequest).filter(CoinRequest.id == req.request_id).first()
        if stored is None:
            logger.warning("Execute refused: request %s is not known to this hub", req.request_id)
            raise HTTPException(
                status_code=404,
                detail=f"Coin request {req.request_id} not found — register it first",
            )

        status = stored.status
        amount = int(stored.amount or 0)
        recipient = str(stored.wallet_address)
        existing_hash = stored.transaction_hash
        expires_at = stored.expires_at
        approval_mode = stored.approval_mode

    # A retry after a lost response must not pay again. Report the original outcome so
    # the caller can reconcile instead of being left unsure whether the first call landed.
    replay = _replay_response(req.request_id, existing_hash, amount, recipient)
    if replay is not None:
        return replay

    # expires_at bounds how long a registered request stays executable
    # (REQUEST_TTL). An approved-but-expired grant must not disburse (#1579):
    # flip it to EXPIRED so the row stops looking spendable and refuse. Rows
    # already claimed or paid returned above — expiry never strands
    # reconciliation of a payment that already happened.
    _gate_request_status(req.request_id, status, expires_at)

    _warn_on_mismatch(req, amount, recipient)

    tx_service = TransactionService()
    if not tx_service.genesis_private_key:
        raise HTTPException(
            status_code=503,
            detail="FAUCET_PRIVATE_KEY not configured on this node",
        )
    if not tx_service.genesis_address:
        raise HTTPException(
            status_code=503,
            detail="FAUCET_ADDRESS not configured on this node",
        )

    balance = _genesis_balance(tx_service)
    total_required = amount + TRANSACTION_FEE
    if balance < total_required:
        # An empty faucet is a server-side condition, not a client error —
        # 503 so the follower retries/later rather than treating its request
        # as malformed. Amounts display in AIT, never raw units (#3416).
        # #3920: 5xx details must not be inline f-strings (security sweep
        # pin) — the amounts are operational state, not exception text.
        detail = f"Insufficient faucet balance: {format_ait(balance)} < {format_ait(total_required)}"
        raise HTTPException(status_code=503, detail=detail)

    # #4388: budget gate + claim are one BEGIN IMMEDIATE transaction — see
    # _claim_for_execution. The WHERE clause is still the guard: whichever
    # concurrent call updates a row wins, the other sees rowcount 0 and stops.
    claim = _claim_for_execution(req.request_id, amount, approval_mode)

    try:
        # FAUCET_SIGNER_LOCK serialises nonce read→sign→submit against the
        # WS grant path — both draw on the same faucet account (#3407).
        with FAUCET_SIGNER_LOCK:
            claim, signed_tx = _prepare_attempt(tx_service, req.request_id, claim, amount, recipient)
            tx_hash = _submit_signed_tx(tx_service, signed_tx)
    except HTTPException:
        # Only failures from BEFORE the nonce claim may release it: a signing
        # failure means nothing was ever submitted. Once `_prepare_attempt`
        # returned, `claim` carries `:nonce=N` — including on the
        # missing-tx-hash 502, where the node may still have accepted the
        # transaction — so `_release_claim_for_safe_exit` keeps the claim and
        # a retry reconciles against the chain.
        _release_claim_for_safe_exit(req.request_id, claim)
        raise
    except _OPS_ERRORS as e:
        logger.exception("Unhandled exception")
        _release_claim_for_safe_exit(req.request_id, claim)

        raise HTTPException(status_code=502, detail="Internal server error") from e

    _settle_claimed_execution(req.request_id, claim, tx_hash)

    logger.info(
        "Remote execution of %s: %s to %s — tx %s",
        req.request_id,
        format_ait(amount),
        recipient,
        tx_hash,
    )
    return {
        "success": True,
        "already_executed": False,
        "request_id": req.request_id,
        "tx_hash": tx_hash,
        "amount": amount,
        "recipient": recipient,
    }


def _settle_claimed_execution(request_id: str, claim: str, tx_hash: str) -> None:
    """CAS the execution claim to the node's tx hash and audit the row.

    #3400: the settle is a compare-and-swap on OUR claim marker. If it
    updates 0 rows the claim was taken over between submit and settle —
    the signed tx is already on its way to the node, so this is a
    manual-reconciliation event, not a silent overwrite, and no audit
    line may land on a row that no longer holds our hash.
    """
    with get_db_session() as session:
        settled_hash = (
            session.query(CoinRequest)
            .filter(CoinRequest.id == request_id, CoinRequest.transaction_hash == claim)
            .update({"transaction_hash": tx_hash}, synchronize_session=False)
        )
        if not settled_hash:
            logger.error(
                "Execute settle lost the claim on %s after submit (tx %s) — manual reconciliation required",
                request_id,
                tx_hash,
            )
        settled = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        if settled is not None and settled.transaction_hash == tx_hash:
            entry = f" | Executed by hub at {datetime.now(UTC).isoformat()} | Hash: {tx_hash}"
            settled.audit_log = (settled.audit_log or "") + entry


def _release_claim_for_safe_exit(request_id: str, claim: str) -> None:
    """Release a claim only when the failure cannot have reached the node.

    An HTTPException from before the submit POST is safe to unwind; once the
    POST has been attempted, an exception is ambiguous and the claim must
    stay (#851). We distinguish by the claim marker: a plain ``claiming:<ts>``
    never got past signing, while ``claiming:<ts>:nonce=N`` proves a signed
    transaction existed when the POST was tried.
    """
    if ":nonce=" in claim:
        logger.error(
            "Keeping the execution claim on %s: the submit may have landed (%s); a retry will reconcile against the chain",
            request_id,
            claim,
        )
        return
    _release_claim(request_id, claim)


def _recover_claimed_attempt(request_id: str, claim: str, amount: int, recipient: str) -> str | None:
    """Reconcile a nonce-marked claim against the chain.

    Returns the accepted transaction's hash when the first attempt's tx is
    found (direct lookup, mempool or sealed); None when the caller may
    safely retry — which now means EITHER the chain shows nothing AND the
    claim is stale, or the claim is still live and must not be released
    (#3400: releasing a live claim let a second payment be signed while
    the first was being submitted).
    """
    nonce = claim_nonce(claim)
    age = claim_age_seconds(claim)
    # An undated claim is treated as live — never auto-release what we
    # cannot age (#3400). A fresh claim may belong to a call still signing
    # or with its POST in flight.
    live = age is None or age < EXECUTION_CLAIM_LIVE_SECONDS
    if nonce is None:
        # A bare claim (pre-signing crash) carries no nonce — nothing
        # signed was ever submitted: submission requires the nonce-marked
        # claim, and the nonce CAS now aborts on a lost claim (#3400).
        # But a LIVE bare claim may belong to a signer mid-flight — keep it.
        if live:
            logger.info("Keeping live bare claim on %s (age %s) — a signer may be mid-flight", request_id, age)
            return None
        _release_claim(request_id, claim)
        return None

    found = scan_claimed_attempt_on_chain(request_id, nonce, amount, recipient, tx_service=TransactionService())
    if found == "keep":
        return None
    if found:
        # Finalize the row to the recovered hash so later calls take the
        # fast already-executed path instead of reconciling again.
        try:
            with get_db_session() as session:
                session.query(CoinRequest).filter(CoinRequest.id == request_id, CoinRequest.transaction_hash == claim).update(
                    {"transaction_hash": found}, synchronize_session=False
                )
        except _OPS_ERRORS:
            logger.exception("Could not finalize recovered tx on %s; keeping the claim", request_id)
            return None
        return found

    if live:
        # The first attempt's POST may still be in flight, or its entry not
        # yet visible to this node — releasing now would let a second
        # payment be signed while the first lands (#3400). The retry 409s
        # and reconciles again once the claim ages out.
        logger.info("Keeping live claim on %s (age %s) — chain shows nothing yet", request_id, age)
        return None

    # Stale claim, chain checked, first attempt left no trace — release so
    # the next call is a fresh execution.
    _release_claim(request_id, claim)
    return None


def _release_claim(request_id: str, claim: str) -> None:
    """Undo a claim when the payment did not happen, so the request stays executable.

    Only ever clears the exact claim this call wrote, so a retry that has since taken
    the row is left alone. Best effort: if it fails the request is stranded rather than
    paid twice, which is the direction to fail in.
    """
    try:
        with get_db_session() as session:
            session.query(CoinRequest).filter(CoinRequest.id == request_id, CoinRequest.transaction_hash == claim).update(
                # The payment did not happen — the commitment is undone, so
                # the payment time goes with it (#5170): a released row must
                # not keep counting as paid in the window.
                {"transaction_hash": None, "executed_at": None},
                synchronize_session=False,
            )
    except _OPS_ERRORS:
        logger.exception("Could not release execution claim on %s; clear %s by hand to retry", request_id, claim)


def _require_operator_key(x_api_key: str | None) -> None:
    """Hub-operator credential for ledger *reads* — never the published key.

    `FOLLOWER_API_KEY` is a public capability token scoped to `/register` and
    `/execute`; the ledger rows it would expose here (every payout wallet,
    amount and audit trail) are exactly what a published key must not read
    (#4412). `COORDINATOR_API_KEY` / `SECRET_KEY` are hub-operator
    credentials — `SECRET_KEY` is cluster-shared and already gates stronger
    surfaces — so they open the read endpoints unconditionally (no legacy
    hatch needed: these routes are new).
    """
    from ..services.agent_auth import const_time_text_eq

    offered = x_api_key or ""
    accepted = [os.getenv(name) or "" for name in ("COORDINATOR_API_KEY", "SECRET_KEY")]
    if not offered or not any(const_time_text_eq(offered, candidate) for candidate in accepted if candidate):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def _coin_request_out(row: CoinRequest) -> dict[str, Any]:
    """Ledger row → wire shape shared by the list and detail reads."""
    return {
        "request_id": row.id,
        "sender": row.sender,
        "recipient": row.recipient,
        "amount": int(row.amount or 0),
        "wallet_address": row.wallet_address,
        "status": row.status.value if row.status is not None else "unknown",
        "approval_mode": row.approval_mode,
        "approved_by": row.approved_by,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "rejection_reason": row.rejection_reason,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "transaction_hash": row.transaction_hash,
        "audit_log": row.audit_log,
    }


# Ledger reads are hub-operator surfaces: a follower CLI asks the hub for
# the authoritative rows instead of trusting its stale per-host sqlite
# copy (#4412). The cap keeps a runaway `limit` from materialising the
# whole table into one response; `executed_only` is the reconcile sweep's
# filter (rows that ever recorded a hash or claim marker).
_LIST_LIMIT_MAX = 10_000


@router.get("", summary="List coin requests (operator read of the hub ledger)")
@rate_limit(rate=60, per=60)
def list_coin_requests(
    request: Request,
    status: str | None = None,
    sender: str | None = None,
    executed_only: bool = False,
    limit: int = 200,
    x_api_key: str | None = Header(default=None),
) -> dict[str, Any]:
    """The hub's coin-request ledger, newest first.

    This is the source-of-truth read for off-hub CLIs (#4412): follower
    nodes keep per-host sqlite copies that go stale, so `aitbc
    coin-requests list|show|reconcile` fetch here when no local ledger was
    explicitly selected. Rows are returned verbatim — the operator
    credential already reads stronger surfaces.
    """
    _require_operator_key(x_api_key)
    limit = max(1, min(limit, _LIST_LIMIT_MAX))
    with get_db_session() as session:
        query = session.query(CoinRequest)
        if status:
            try:
                query = query.filter(CoinRequest.status == CoinRequestStatus(status.lower()))
            except ValueError:
                raise HTTPException(status_code=422, detail=f"Invalid status: {status}") from None
        if sender:
            query = query.filter(CoinRequest.sender == sender)
        if executed_only:
            query = query.filter(CoinRequest.transaction_hash.isnot(None))
        rows = query.order_by(CoinRequest.created_at.desc()).limit(limit).all()
        return {"requests": [_coin_request_out(r) for r in rows], "count": len(rows)}


@router.get("/{request_id}", summary="Show one coin request (operator read of the hub ledger)")
@rate_limit(rate=60, per=60)
def show_coin_request(request: Request, request_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """One ledger row by id — the hub's answer to `coin-requests show`."""
    _require_operator_key(x_api_key)
    with get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Coin request {request_id} not found")
    return _coin_request_out(row)
