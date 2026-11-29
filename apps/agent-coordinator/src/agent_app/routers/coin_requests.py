"""Coin request registration and execution endpoints.

Ported from the Hermes service in v0.5.9 §2. These are hub-only endpoints. `/execute`
signs and submits a blockchain transaction from the genesis wallet; `/register` is how
a request that originated on a follower island gets a row here first.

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

import hmac
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.crypto import FaucetTransactionService as TransactionService  # #3406: FAUCET_*-only, no GENESIS_* treasury fallback
from aitbc.exceptions import AITBCError
from aitbc.rate_limiting import rate_limit
from aitbc.db import get_db_session
from aitbc.models import CoinRequest, CoinRequestStatus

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

# Canonical blockchain fee (matches RPC default, v0.5.8 fee fix)
TRANSACTION_FEE = 10

# Written to transaction_hash to claim a request before signing, so two concurrent
# calls cannot both pass the "not yet executed" check and pay twice. Recognisable on
# sight: if a crash strands a row mid-execution an operator can find it, reconcile
# against the chain and clear it by hand. It is deliberately not a valid hash, so
# nothing downstream can mistake it for a settled payment.
EXECUTION_CLAIM_PREFIX = "claiming:"

# #3400: a claim younger than this may belong to a call that is still
# signing or has its submit POST in flight — recovery must never release
# it, or a second payment can be signed while the first is on its way to
# the node. The whole attempt (sign + 30 s POST + reconcile) fits far
# inside the window; anything older with nothing on-chain is dead.
EXECUTION_CLAIM_LIVE_SECONDS = 300.0

# How long a registered request stays executable, matching the window the WebSocket
# handler already gives a pending request.
REQUEST_TTL = timedelta(hours=24)

# Largest amount CoinRequest.amount (a SQLite INTEGER column) can store.
_MAX_STORABLE_AMOUNT = 2**63 - 1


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
    from ..services.agent_auth import legacy_shared_keys_allowed

    offered = x_api_key or ""
    names = ["FOLLOWER_API_KEY"]
    if legacy_shared_keys_allowed():
        names += ["COORDINATOR_API_KEY", "SECRET_KEY"]
    accepted = [os.getenv(name) or "" for name in names]
    # Constant-time across every configured key; the number of keys is not secret and
    # comparing them one at a time with `==` leaks where the first mismatch is.
    if not offered or not any(hmac.compare_digest(offered, candidate) for candidate in accepted if candidate):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


class RegisterRequest(BaseModel):
    """A coin request raised on a follower island, presented to the hub for a decision."""

    request_id: str
    sender: str
    amount: int
    wallet_address: str
    recipient: str | None = None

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
    request: Request, req: RegisterRequest, x_api_key: str | None = Header(default=None)
) -> dict[str, Any]:
    """Record a follower's coin request here so it can later be executed.

    The hub decides the status; the caller only supplies the facts. Registering is
    idempotent on `request_id` so a retry after a lost response is safe, and a second
    registration that contradicts the first is refused rather than allowed to overwrite
    an amount the hub has already ruled on.
    """
    _require_api_key(x_api_key)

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
            if (
                int(existing.amount or 0) != req.amount
                or str(existing.wallet_address) != req.wallet_address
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
            return {
                "request_id": req.request_id,
                "status": status.value if status is not None else "unknown",
                "amount": int(existing.amount or 0),
                "wallet_address": str(existing.wallet_address),
                "already_registered": True,
                "reason": "already registered",
            }

        status, reason = coin_request_policy.decide(session, req.sender, req.amount, req.wallet_address)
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
                expires_at=now + REQUEST_TTL,
                audit_log=f"Registered by follower at {now.isoformat()} | {status.value}: {reason}",
            )
        )

    logger.info("Registered coin request %s for %s: %s — %s", req.request_id, req.sender, status.value, reason)
    return {
        "request_id": req.request_id,
        "status": status.value,
        "amount": req.amount,
        "wallet_address": req.wallet_address,
        "already_registered": False,
        "reason": reason,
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
        raise HTTPException(status_code=503, detail="genesis balance probe failed") from e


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


def _gate_auto_execute_budget(request_id: str, approval_mode: str | None, amount: int) -> None:
    """#3401 pay-time budget gate for ``approval_mode='automatic'`` rows.

    ``decide`` approves cheaply — approval reserves nothing, so unpaid rows
    cannot squat the budget — which moves the real bound here, where the
    payment happens. Only grants that paid (or are paying) count, per
    ``_auto_granted_since``. ``manual`` rows skip the gate: an operator's
    approval is the authority. The check-then-claim gap is an advisory bound,
    same as at registration — the per-IP rate limit caps the overshoot.
    """
    if approval_mode != "automatic":
        return
    with get_db_session() as budget_session:
        budget_ok, budget_reason = coin_request_policy.auto_execute_budget_allows(budget_session, amount)
    if not budget_ok:
        logger.warning("Execute refused: %s — %s", request_id, budget_reason)
        raise HTTPException(
            status_code=429,
            detail=f"Automatic coin budget exhausted for {request_id}: {budget_reason}. Retry after the window slides.",
        )


def _prepare_attempt(tx_service: Any, request_id: str, claim: str, amount: int, recipient: str) -> tuple[str, dict]:
    """Sign the payment and fold the attempt nonce+hash into the claim
    (CAS on the marker we wrote). Returns (nonce_claim_marker, signed_tx).
    Raises before this returns only for pre-submit failures, so the caller's
    claim marker is still the plain one and safe to release (#851)."""
    signed_tx = tx_service.generate_signed_transaction(to_address=recipient, amount=amount, fee=TRANSACTION_FEE)
    if not signed_tx:
        raise HTTPException(status_code=500, detail="Failed to generate signed transaction")

    # Fold the attempt's nonce AND its locally-computed hash into the
    # claim: if the submit below dies ambiguously the row keeps both, and a
    # retry can ask the node for the tx by hash — not just scan by nonce
    # (#1080).
    attempt_hash = _compute_attempt_hash(signed_tx)
    nonce_claim = (
        f"{claim}:nonce={signed_tx.get('nonce')}:tx={attempt_hash}"
        if attempt_hash
        else f"{claim}:nonce={signed_tx.get('nonce')}"
    )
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
    Hub-only endpoint — requires COORDINATOR_API_KEY authentication.
    Signs and submits the transaction using the genesis wallet.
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
    _gate_auto_execute_budget(req.request_id, approval_mode, amount)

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
        raise HTTPException(status_code=400, detail=f"Insufficient genesis balance: {balance} < {total_required}")

    # Claim the request before signing anything. The WHERE clause is the guard: whichever
    # concurrent call updates a row wins, the other sees rowcount 0 and stops.
    claim = f"{EXECUTION_CLAIM_PREFIX}{datetime.now(UTC).isoformat()}"
    with get_db_session() as session:
        claimed = (
            session.query(CoinRequest)
            .filter(
                CoinRequest.id == req.request_id,
                CoinRequest.status == CoinRequestStatus.APPROVED,
                CoinRequest.transaction_hash.is_(None),
                # Re-check expiry inside the claim itself: the status read
                # above and this UPDATE are not one transaction, so a request
                # can cross its expires_at — or be swept to EXPIRED — in
                # between (#1579).
                (CoinRequest.expires_at.is_(None)) | (CoinRequest.expires_at > datetime.now(UTC).replace(tzinfo=None)),
            )
            .update({"transaction_hash": claim}, synchronize_session=False)
        )
    if not claimed:
        logger.warning("Execute refused: request %s was claimed by a concurrent call", req.request_id)
        raise HTTPException(status_code=409, detail=f"Coin request {req.request_id} is already being executed")

    try:
        claim, signed_tx = _prepare_attempt(tx_service, req.request_id, claim, amount, recipient)
        tx_hash = _submit_signed_tx(tx_service, signed_tx)
    except HTTPException:
        # Only pre-submit failures may release the claim: signing failure and
        # the missing-tx-hash 502 mean nothing reached the node. Anything raised
        # by the POST itself is ambiguous — the node may have accepted it — so
        # the claim (with the nonce) stays and the retry reconciles.
        _release_claim_for_safe_exit(req.request_id, claim)
        raise
    except _OPS_ERRORS as e:
        logger.exception("Unhandled exception")
        _release_claim_for_safe_exit(req.request_id, claim)

        raise HTTPException(status_code=502, detail="Internal server error") from e

    _settle_claimed_execution(req.request_id, claim, tx_hash)

    logger.info(
        "Remote execution of %s: %s AIT to %s — tx %s",
        req.request_id,
        amount,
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


def _compute_attempt_hash(signed_tx: dict) -> str | None:
    """Hash a signed tx the way mempool admission does — sha256 of the
    canonical json. Lets a claim carry the hash before the POST returns."""
    try:
        import hashlib
        import json as _json

        canonical = _json.dumps(signed_tx, sort_keys=True, separators=(",", ":")).encode()
        return f"0x{hashlib.sha256(canonical).hexdigest()}"
    except _OPS_ERRORS:
        return None


def _claim_fields(claim: str) -> tuple[int | None, str | None]:
    """Parse ``:nonce=N`` and optional ``:tx=H`` from a nonce-marked claim."""
    nonce = None
    attempt_hash = None
    for part in claim.split(":"):
        if part.startswith("nonce="):
            try:
                nonce = int(part[6:])
            except ValueError:
                pass
        elif part.startswith("tx="):
            attempt_hash = part[3:] or None
    return nonce, attempt_hash


def _claim_age_seconds(claim: str) -> float | None:
    """Age of an execution claim from its embedded ISO timestamp.

    The timestamp itself contains colons, so the ``:nonce=``/``:tx=``
    suffixes are stripped before parsing. Returns None when the claim
    carries no parseable timestamp — callers treat that as LIVE (#3400):
    an undated claim is never auto-released.
    """
    if not claim.startswith(EXECUTION_CLAIM_PREFIX):
        return None
    body = claim[len(EXECUTION_CLAIM_PREFIX) :]
    for marker in (":nonce=", ":tx="):
        idx = body.find(marker)
        if idx != -1:
            body = body[:idx]
    try:
        stamped = datetime.fromisoformat(body)
    except ValueError:
        return None
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamped).total_seconds()


def _canon(value) -> str:
    """Canonical-compare an address: EIP-55 form then lower — the sealed
    query is case-insensitive so exact equality misses rows (#1080)."""
    try:
        from aitbc.crypto.signature_recovery import canonical_address

        return (canonical_address(value) or "").lower()
    except _OPS_ERRORS:
        return str(value or "").lower()


def _entry_int(entry: dict, body: dict, *keys: str) -> int | None:
    """First readable integer among ``keys`` on the entry or its content body."""
    for source in (entry, body):
        for key in keys:
            raw = source.get(key)
            if raw is None:
                continue
            try:
                return int(raw)
            except (TypeError, ValueError):
                continue
    return None


def _entry_is_our_payout(entry: dict, body: dict, amount: int) -> bool:
    """#2861: does this chain entry actually move ``amount`` to the recipient?

    The nonce+sender+recipient match alone adopts ANY transaction that
    consumed the claimed nonce — a different faucet grant, a replacement,
    or an escrow lock at the same (sender, nonce) would finalize the row
    APPROVED/paid with an unrelated tx_hash while the approved amount
    never moved. The node's normalized rows always carry ``value`` (sealed)
    or ``amount``/``value`` (mempool content) plus ``type``; require a
    TRANSFER of exactly the approved amount. Fee is deliberately not
    compared — a same-amount replacement may legitimately vary it.
    """
    tx_type = body.get("type") or entry.get("type")
    if tx_type is not None and str(tx_type).upper() != "TRANSFER":
        return False
    moved = _entry_int(entry, body, "value", "amount")
    if moved is None:
        payload = body.get("payload") or entry.get("payload") or {}
        if isinstance(payload, dict):
            moved = _entry_int(payload, {}, "amount", "value")
    return moved == amount


def _entry_tx_hash(entry: dict, body: dict, compute: bool = True) -> str | None:
    """The node's transaction hash for a chain/mempool entry.

    Sealed rows carry ``tx_hash``/``transaction_hash``. Real ``/rpc/mempool``
    entries are the admitted tx body itself — flat, with NO hash field
    (#3400: the old flat read matched the nonce leg but returned None for
    the hash, so a live pending payout read as "not found" and the claim
    was released). The node's hash is sha256 of the canonical JSON of
    exactly this dict (minus response-only ``state``), so recompute it —
    the same value ``GET /rpc/transaction/{hash}`` would report. ``compute``
    is off for sealed rows: hashing a sealed row's wrapper fields would
    yield a phantom hash, so those must carry ``tx_hash`` explicitly.
    """
    h = entry.get("tx_hash") or entry.get("transaction_hash")
    if isinstance(h, str) and h:
        return h
    if not compute or not isinstance(body, dict):
        return None
    try:
        import hashlib
        import json as _json

        canonical = _json.dumps(
            {k: v for k, v in body.items() if k != "state"}, sort_keys=True, separators=(",", ":")
        ).encode()
        return f"0x{hashlib.sha256(canonical).hexdigest()}"
    except _OPS_ERRORS:
        return None


def _scan_entries(
    entries, nonce: int, genesis: str, recipient: str, attempt_hash: str | None, request_id: str, amount: int, compute: bool
) -> str | None:
    """Match one mempool/sealed entry to a claimed attempt. Returns the found
    tx hash, "keep" when the stored hash points at a different recipient or
    the match cannot be hashed (the claim must stay), or None when nothing
    matched.

    Mempool entries are the admitted tx body itself — ``from``/``to``/
    ``nonce``/``value`` are top-level and there is no ``content`` wrapper
    and no ``tx_hash`` (#3400); sealed rows name the same legs
    sender/recipient.
    """
    for entry in entries:
        body = entry.get("content") if isinstance(entry.get("content"), dict) else entry
        # Sealed rows name the same legs sender/recipient; mempool content
        # names them from/to (#1080 comment 14858 — a flat read again made
        # sealed matches invisible and released live claims).
        sender = body.get("from") or body.get("sender")
        target = body.get("to") or body.get("recipient")
        entry_hash = _entry_tx_hash(entry, body, compute=compute)
        if attempt_hash and (
            entry.get("tx_hash") == attempt_hash or entry.get("transaction_hash") == attempt_hash or entry_hash == attempt_hash
        ):
            if _canon(target) != _canon(recipient):
                logger.error(
                    "Tx %s for claimed attempt on %s points at %s, not %s — keeping the claim",
                    attempt_hash,
                    request_id,
                    target,
                    recipient,
                )
                return "keep"
            return attempt_hash
        if (
            body.get("nonce") == nonce
            and _canon(sender) == _canon(genesis)
            and _canon(target) == _canon(recipient)
            and _entry_is_our_payout(entry, body, amount)
        ):
            # A nonce-leg match with no recoverable hash is still a live
            # payout — "keep" so the claim survives and the retry 409s
            # instead of releasing into a second payment (#3400).
            return entry_hash if entry_hash else "keep"
    return None


def _lookup_attempt_tx(
    client: Any, attempt_hash: str, request_id: str, amount: int, recipient: str, genesis: str
) -> str | None:
    """Ask the node directly for the claimed attempt's hash (#3400).

    ``GET /rpc/transaction/{hash}`` answers for sealed rows AND pooled
    entries, so it sees a pending payout the bulk mempool page can miss.
    Returns the hash when the node reports OUR payout, "keep" when it
    reports a different-recipient tx under that hash or the lookup itself
    is ambiguous, and None when the node definitively does not have it.
    """
    try:
        url = client._build_url(f"/rpc/transaction/{attempt_hash}")
        resp = client.session.get(url, timeout=15)
    except _OPS_ERRORS as e:
        logger.warning("Direct tx lookup for claimed attempt on %s failed: %s — keeping the claim", request_id, e)
        return "keep"
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        logger.warning(
            "Direct tx lookup for claimed attempt on %s returned %s — keeping the claim",
            request_id,
            resp.status_code,
        )
        return "keep"
    try:
        body = resp.json() if isinstance(resp.json(), dict) else {}
    except _OPS_ERRORS:
        return "keep"
    # The node's answer names the legs sender/recipient (sealed view) or
    # carries the pooled content — normalize to the same fields the scan
    # reads, then prove it is OUR payout before adopting the hash.
    sender = body.get("sender") or body.get("from")
    target = body.get("recipient") or body.get("to")
    entry = dict(body)
    entry["tx_hash"] = attempt_hash
    content = body.get("content")
    probe_body: dict = content if isinstance(content, dict) else body
    if _canon(target) != _canon(recipient):
        logger.error(
            "Tx %s for claimed attempt on %s points at %s, not %s — keeping the claim",
            attempt_hash,
            request_id,
            target,
            recipient,
        )
        return "keep"
    if not _entry_is_our_payout(entry, probe_body, amount):
        logger.error(
            "Tx %s for claimed attempt on %s is not a %s-unit payout to %s — keeping the claim",
            attempt_hash,
            request_id,
            amount,
            recipient,
        )
        return "keep"
    if sender is not None and _canon(sender) != _canon(genesis):
        logger.error(
            "Tx %s for claimed attempt on %s has sender %s, not genesis %s — keeping the claim",
            attempt_hash,
            request_id,
            sender,
            genesis,
        )
        return "keep"
    return attempt_hash


def _scan_chain_for_attempt(request_id: str, nonce: int, attempt_hash: str | None, amount: int, recipient: str) -> str | None:
    """Chain-side half of claim recovery (#3400).

    Returns the found tx hash, the literal ``"keep"`` when the claim must
    survive regardless of age (foreign match, unhashable entry, unreachable
    node), or None when the chain definitively shows nothing.
    """
    try:
        tx_service = TransactionService()
        from aitbc.network import AITBCHTTPClient

        client = AITBCHTTPClient(base_url=tx_service.rpc_url, timeout=15)
        genesis = tx_service.genesis_address or ""
        found = None
        if attempt_hash:
            # The claim carries the attempt's locally-computed hash — ask
            # the node for exactly that tx first; it sees sealed rows and
            # pooled entries the bulk page can miss (#3400).
            found = _lookup_attempt_tx(client, attempt_hash, request_id, amount, recipient, genesis)
            if found == "keep":
                return "keep"
        if found is None:
            mempool_resp = client.get_json("/rpc/mempool", params={"limit": 500})
            pending = mempool_resp.get("transactions", []) if isinstance(mempool_resp, dict) else []
            found = _scan_entries(pending, nonce, genesis, recipient, attempt_hash, request_id, amount, compute=True)
            if found == "keep":
                return "keep"
        if found is None:
            sealed = client.get_json("/rpc/transactions", params={"sender": genesis, "recipient": recipient})
            entries = sealed if isinstance(sealed, list) else []
            found = _scan_entries(entries, nonce, genesis, recipient, attempt_hash, request_id, amount, compute=False)
            if found == "keep":
                return "keep"
        return found
    except _OPS_ERRORS:
        logger.exception("Chain check for claimed attempt on %s failed; keeping the claim", request_id)
        return "keep"


def _recover_claimed_attempt(request_id: str, claim: str, amount: int, recipient: str) -> str | None:
    """Reconcile a nonce-marked claim against the chain.

    Returns the accepted transaction's hash when the first attempt's tx is
    found (direct lookup, mempool or sealed); None when the caller may
    safely retry — which now means EITHER the chain shows nothing AND the
    claim is stale, or the claim is still live and must not be released
    (#3400: releasing a live claim let a second payment be signed while
    the first was being submitted).
    """
    nonce, attempt_hash = _claim_fields(claim)
    age = _claim_age_seconds(claim)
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

    found = _scan_chain_for_attempt(request_id, nonce, attempt_hash, amount, recipient)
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
                {"transaction_hash": None}, synchronize_session=False
            )
    except _OPS_ERRORS:
        logger.exception("Could not release execution claim on %s; clear %s by hand to retry", request_id, claim)
