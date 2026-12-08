import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.agent_envelope import AGENT_MSG_SIGNATURE_VERSION, recover_agent_envelope_signer
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.rate_limiting import rate_limit

from .. import state
from ..config import settings
from ..models import BroadcastRequest
from ..protocols.communication import MessageType
from ..services.agent_auth import (
    AgentPrincipal,
    authorize_admin_scope,
    authorize_agent_scope,
    authorize_any_principal,
    optional_agent,
)
from ..monitoring.prometheus_metrics import performance_monitor
from ..services.nonce_store import get_nonce_store
from ..storage.message_storage import StorageUnavailableError
from ..websocket import MESSAGES_STREAM, get_connection_manager

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
router = APIRouter(prefix="/api/v1/agent/messages", tags=["agent-messaging"])

# FastAPI dependency alias used across the read/subscribe endpoints below:
# resolves the caller's principal if credentials are present, ``None``
# otherwise. Scope enforcement is flag-driven via agent_msg_signature_mode.
OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]


def _message_parties(message: dict[str, Any]) -> tuple[str | None, str | None]:
    """``(sender, receiver)`` across the two record spellings (``sender`` /
    ``sender_id``, ``recipient`` / ``receiver_id``) — same convention as
    ``MessageStorage._extract_*``."""
    return message.get("sender") or message.get("sender_id"), message.get("recipient") or message.get("receiver_id")


def _authorize_message_party(principal: AgentPrincipal | None, message: dict[str, Any], action: str) -> None:
    """Enforce-mode party check for message-id routes that carry no agent_id.

    ``enforce``: the principal must be a party to the message — sender or
    receiver for reads, receiver only for ``mark_read`` (the read flag is the
    receiver's state). ``advisory``: a missing principal is rejected (401,
    #1846 — authentication is mode-independent) while party mismatches log
    and pass. ``disabled`` and admin principals are untouched.
    """
    mode = settings.agent_msg_signature_mode
    if mode == "disabled":
        return
    if principal is None:
        # #1846: authentication is mode-independent — anonymous callers get
        # 401 in advisory too, not just enforce.
        raise HTTPException(status_code=401, detail="agent authentication required", headers={"WWW-Authenticate": "Bearer"})
    if principal.is_admin:
        return
    sender, receiver = _message_parties(message)
    allowed = principal.agent_id in (sender, receiver)
    if action == "mark_read":
        allowed = principal.agent_id == receiver
    if not allowed:
        if mode == "enforce":
            raise HTTPException(
                status_code=403,
                detail=(
                    f"agent_mismatch: principal '{principal.agent_id}' is not a party to this message "
                    f"(sender={sender}, receiver={receiver})"
                ),
            )
        logger.warning(
            "agent_authz_mismatch action=%s principal=%s sender=%s receiver=%s mode=%s",
            action,
            principal.agent_id,
            sender,
            receiver,
            mode,
        )


async def _agent_own_history(agent_id: str, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    """``(page, known_total)`` of messages where ``agent_id`` is sender OR
    receiver — the enforce-mode ``/history`` view for non-admin principals,
    which must never widen to ``get_all_messages``."""
    storage = state.message_storage
    if storage is None:
        raise HTTPException(status_code=503, detail="Message storage not available")
    fetch = limit + offset
    sent = await storage.get_messages_by_sender(agent_id, fetch, 0)
    received = await storage.get_messages_by_receiver(agent_id, fetch, 0)
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for message in sorted(sent + received, key=lambda m: str(m.get("timestamp", "")), reverse=True):
        key = str(message.get("message_id") or message.get("id") or id(message))
        if key in seen:
            continue
        seen.add(key)
        merged.append(message)
    # #3444: the merged fetch is capped at limit+offset per side, so
    # len(merged) is a page size, not a total — read the real count from
    # the storage indexes (sent + received − self-addressed duplicates).
    total = await storage.get_own_message_count(agent_id)
    return merged[offset : offset + limit], total


def _resolve_history_scope(
    principal: AgentPrincipal | None,
    sender_id: str | None,
    receiver_id: str | None,
    mode: str,
) -> str | None:
    """Resolve which agent_id a ``/history`` caller is scoped to, if any.

    Enforce/advisory modes scope an authenticated non-admin principal to its
    own records: mismatched ``sender_id``/``receiver_id`` filters go through
    ``authorize_agent_scope`` (403 in enforce, logged in advisory) and an
    unfiltered advisory query logs ``agent_authz_unscoped``. ``enforce`` and
    ``advisory`` with no principal delegate to ``authorize_agent_scope`` for
    the 401 (#1846 — authentication is mode-independent). Returns the
    principal's agent_id when scoped, ``None`` otherwise.
    """
    if mode != "disabled" and principal is not None and not principal.is_admin:
        scoped_agent = principal.agent_id
        if sender_id is not None and receiver_id is not None:
            # #3444: a pair filter is legitimate when the caller is either
            # side — peer→me history must not 403. Only a pair involving a
            # third party on both ends is out of scope.
            if scoped_agent != sender_id and scoped_agent != receiver_id:
                authorize_agent_scope(principal, f"{sender_id}->{receiver_id}", "history")
        elif sender_id is not None and sender_id != scoped_agent:
            authorize_agent_scope(principal, sender_id, "history")
        elif receiver_id is not None and receiver_id != scoped_agent:
            authorize_agent_scope(principal, receiver_id, "history")
        if sender_id is None and receiver_id is None and mode == "advisory":
            logger.warning(
                "agent_authz_unscoped action=history principal=%s mode=%s — enforce would restrict to own records",
                scoped_agent,
                mode,
            )
        return scoped_agent
    if mode != "disabled" and principal is None:
        # #1846: anonymous history reads are rejected in advisory as well as
        # enforce — authentication no longer depends on signature mode.
        authorize_agent_scope(principal, "", "history")
    return None


class SendMessageRequest(BaseModel):
    """Request to send a message"""

    sender: str = Field(..., description="Sender agent ID")
    recipient: str = Field(..., description="Recipient agent ID")
    content: dict[str, Any] = Field(..., description="Message content")
    message_type: str = Field(default="direct", description="Message type")
    encrypt: bool = Field(
        default=False,
        description="Deprecated: coordinator-side message encryption is not supported — encrypt=true is rejected with 422",
    )
    priority: str = Field(default="normal", description="Message priority")
    ttl: int = Field(default=300, description="Time to live in seconds")
    message_id: str | None = Field(default=None, description="Client-provided message ID for idempotency")
    # v2.0 phase A signed-envelope fields
    # (docs/agent-coordinator/agent-signed-envelopes.md §4). ``signature`` is
    # secp256k1 over keccak256("aitbc-agent-msg-v1:" + canonical_json(
    # signing_payload())) — i.e. it covers every field here, not just content.
    signer: str | None = Field(default=None, description="secp256k1 address that signed the envelope")
    signature: str | None = Field(default=None, description="0x-prefixed signature over signing_payload()")
    signature_version: str = Field(default=AGENT_MSG_SIGNATURE_VERSION, description="Envelope signature scheme")
    timestamp: str | None = Field(default=None, description="Client ISO-8601 timestamp covered by the signature")
    nonce: str | None = Field(default=None, description="Client nonce for (sender, nonce) replay dedup")

    def signing_payload(self) -> dict[str, Any]:
        """Canonical signed dict — every request field except ``signature``."""
        return self.model_dump(exclude={"signature"})


class SubscribeRequest(BaseModel):
    """Request to subscribe to topic"""

    agent_id: str = Field(..., description="Agent ID")
    topic: str = Field(..., description="Topic to subscribe to")
    filter: dict[str, Any] = Field(default_factory=dict, description="Filter criteria")


def _assert_payload_within_message_size(payload: Any, what: str) -> None:
    """#3440: enforce ``settings.max_message_size`` on serialized payloads.

    ``content`` and subscription ``filter`` dicts were unbounded up to the
    5 MB body cap, letting any registered agent park ~5 MB per message in
    Redis for 7 days. Reject oversized serialized payloads with 413 before
    any storage or signature work happens.
    """
    size = len(json.dumps(payload, default=str).encode("utf-8"))
    if size > settings.max_message_size:
        raise HTTPException(
            status_code=413,
            detail=f"{what} exceeds max_message_size ({settings.max_message_size} bytes)",
        )


def _coerce_bool(value: Any) -> bool:
    """Coerce a stored string/bool value back to bool."""
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("true", "1", "yes")


def _sender_bound_identity(sender: str, recovered: str) -> str | None:
    """Check the sender's registry-bound identity against the recovered signer.

    Returns the failure reason (``unbound_sender`` | ``identity_mismatch``)
    or ``None`` when the recovered key matches the bound identity.
    """
    agent = None
    if state.agent_registry:
        try:
            agent = state.agent_registry.get_agent_by_id(sender)
        except _OPS_ERRORS as e:
            logger.warning("Registry lookup for sender %s failed: %s", sender, e)
    if agent is None or not agent.identity_address:
        return "unbound_sender"
    if canonical_address(agent.identity_address) != canonical_address(recovered):
        return "identity_mismatch"
    return None


async def _check_envelope_freshness(req: SendMessageRequest) -> str | None:
    """Check the envelope timestamp skew and nonce replay.

    Returns the failure reason (``missing_timestamp`` | ``stale_timestamp`` |
    ``future_timestamp`` | ``missing_nonce`` | ``nonce_replayed``) or
    ``None`` when the envelope is fresh.
    """
    if not req.timestamp:
        return "missing_timestamp"
    try:
        sent_at = datetime.fromisoformat(req.timestamp)
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=UTC)
    except ValueError:
        return "stale_timestamp"
    skew = settings.agent_msg_max_skew_seconds
    now = datetime.now(UTC)
    # #3441: a future-dated envelope gets only the clock-skew tolerance —
    # the ttl-widened window must not keep a pre-signed envelope valid.
    if (sent_at - now).total_seconds() > skew:
        return "future_timestamp"
    # #3441: the signed ttl is client input — cap its contribution so a
    # huge ttl cannot stretch the freshness window without bound.
    window = max(skew, min(req.ttl, settings.agent_msg_max_ttl_seconds))
    age = (now - sent_at).total_seconds()
    if age > window:
        return "stale_timestamp"
    # #3441: enforce requires a nonce — a nonce-less signed envelope
    # replays as a new message for the whole freshness window.
    if settings.agent_msg_signature_mode == "enforce" and not req.nonce:
        return "missing_nonce"
    if req.nonce:
        # #3441: keep the nonce until the envelope itself can no longer
        # pass freshness — anchored at sent_at, not receipt, so a
        # skew-tolerated future-dated envelope cannot outlive its dedup.
        nonce_ttl = max(1, int(window - age))
        # #4227: /send promises idempotent retries by message_id, but the
        # nonce was consumed before the idempotency lookup — a
        # byte-identical retry (same sender+nonce+client message_id)
        # reports "same" and falls through to the stored-record lookup,
        # covering both the lost-200 and the retry-after-503 cases. A
        # replay with a different or absent message_id still fails.
        nonce_outcome = await get_nonce_store().check_message_nonce(
            req.sender, req.nonce, nonce_ttl, message_id=req.message_id
        )
        if nonce_outcome == "replay":
            return "nonce_replayed"
    return None


async def _verify_message_signature(req: SendMessageRequest) -> tuple[str, str | None]:
    """Verify an envelope signature per agent-signed-envelopes.md §5.

    Returns ``(signature_status, failure_reason)``. ``signature_status`` —
    ``verified`` | ``invalid`` | ``unsigned`` — is stamped on the stored
    record; the reason feeds the ``msg_sig_verify=fail`` log line and becomes
    the 403 detail in enforce mode.
    """
    if not req.signature or not req.signer:
        return "unsigned", "missing_signature"
    if req.signature_version != AGENT_MSG_SIGNATURE_VERSION:
        return "invalid", "unknown_signature_version"
    recovered = recover_agent_envelope_signer(req.signing_payload(), req.signature)
    if recovered is None or canonical_address(recovered) != canonical_address(req.signer):
        return "invalid", "invalid_signature"
    identity_failure = _sender_bound_identity(req.sender, recovered)
    if identity_failure is not None:
        return "invalid", identity_failure
    freshness_failure = await _check_envelope_freshness(req)
    if freshness_failure is not None:
        return "invalid", freshness_failure
    return "verified", None


def _stamp_envelope_fields(message_data: dict[str, Any], req: SendMessageRequest, signature_status: str | None) -> None:
    """Persist the signed-envelope fields on the stored/delivered record.

    The RSA-encrypted record already owns the flat ``signature``/``nonce``
    keys, so there the envelope values go under ``envelope_*``; the plaintext
    path uses the doc's flat names. ``signature_status`` is coordinator-stamped
    (never signed) and ``client_timestamp`` keeps the signed timestamp distinct
    from the record's own ``timestamp``.
    """
    rsa_owned = "signature" in message_data

    def _put(key: str, value: Any) -> None:
        if value is not None:
            message_data[key] = value

    _put("signer", req.signer)
    _put("signature_version", req.signature_version)
    _put("client_timestamp", req.timestamp)
    _put("ttl", req.ttl)
    if rsa_owned:
        _put("envelope_signature", req.signature)
        _put("envelope_nonce", req.nonce)
    else:
        _put("signature", req.signature)
        _put("nonce", req.nonce)
    if signature_status is not None:
        message_data["signature_status"] = signature_status


async def _existing_message_response(message_id: str, req: SendMessageRequest) -> dict[str, Any] | None:
    """Return the stored record's response when message_id already exists."""
    if not state.message_storage:
        return None
    try:
        existing = await state.message_storage.get_message(message_id)
    except _OPS_ERRORS as e:
        logger.warning("Could not check idempotency for %s: %s", message_id, e)
        return None
    if not existing:
        return None
    # #3442: the idempotent replay is only for the original sender — a
    # different caller gets 409 so the lookup cannot be used to learn
    # another message's sender/recipient/status (or squat its id).
    if existing.get("sender") != req.sender:
        raise HTTPException(status_code=409, detail="message_id already used by a different sender")
    return {
        "status": "success",
        "message_id": message_id,
        "sender": existing.get("sender", req.sender),
        "recipient": existing.get("recipient", req.recipient),
        "encrypted": _coerce_bool(existing.get("encrypted", "False")),
        "ws_delivered": _coerce_bool(existing.get("ws_delivered", "False")),
        "message_status": existing.get("status", "unknown"),
        "signature_status": existing.get("signature_status"),
        "sent_at": existing.get("sent_at", ""),
    }


async def _verify_and_gate_signature(req: SendMessageRequest, message_id: str) -> str | None:
    """Phase A envelope verification: advisory verifies-and-logs and stamps
    ``signature_status``; enforce rejects. ``disabled`` is the explicit
    opt-out — the in-code default is ``enforce``."""
    signature_mode = settings.agent_msg_signature_mode
    if signature_mode == "disabled":
        return None
    signature_status, sig_fail_reason = await _verify_message_signature(req)
    if signature_status != "verified":
        logger.warning(
            "msg_sig_verify=fail sender=%s reason=%s message_id=%s mode=%s",
            req.sender,
            sig_fail_reason,
            message_id,
            signature_mode,
        )
        if signature_mode == "enforce":
            raise HTTPException(status_code=403, detail=sig_fail_reason or "invalid_signature")
    return signature_status


def _stamp_task_escrow_evidence(
    entry: Any, req: SendMessageRequest, content: dict[str, Any], message_id: str, now: float
) -> None:
    """Stamp the verified party-bound evidence keys for one task envelope."""
    if req.message_type == "task_result":
        if content.get("status") == "success":
            entry.metadata.setdefault("result_delivered_at", now)
            entry.metadata["result_delivered_message_id"] = message_id
    elif req.message_type == "task_quote":
        price = content.get("price")
        if price not in (None, ""):
            entry.metadata["provider_quote_price"] = str(price)
            entry.metadata["provider_quote_offer_id"] = str(content.get("offer_id") or "")
            entry.metadata["provider_quote_message_id"] = message_id
    elif req.message_type == "task_accept":
        price = entry.metadata.get("provider_quote_price")
        quoted_offer = str(entry.metadata.get("provider_quote_offer_id") or "")
        accepted_offer = str(content.get("offer_id") or "")
        if price and (not accepted_offer or not quoted_offer or accepted_offer == quoted_offer):
            entry.metadata["accepted_quote_price"] = str(price)
            entry.metadata["accepted_quote_message_id"] = message_id
    else:
        job_tx_hash = content.get("job_tx_hash")
        if isinstance(job_tx_hash, str) and job_tx_hash:
            entry.metadata["attestation_claimed_job_tx_hash"] = job_tx_hash
            entry.metadata["attestation_claimed_at"] = now
            attested_result_hash = content.get("result_hash")
            if attested_result_hash:
                entry.metadata["attestation_claimed_result_hash"] = str(attested_result_hash)


def _note_task_escrow_evidence(req: SendMessageRequest, message_id: str, signature_status: str | None) -> None:
    """#3085: stamp delivery/attestation evidence on the task's escrow row.

    The paid-delegation protocol transits this endpoint, so the coordinator
    observes ``task_quote``/``task_accept``/``task_result``/``task_attest``
    envelopes even after the provider executor's volatile quote state is
    pruned. The provider-signed quote plus buyer-signed accept pair is price
    evidence for the agreed quote (#4480). ``result_delivered_at`` feeds the
    never-attest unpaid-work flag when the escrow expires;
    ``attestation_claimed_*`` records the buyer's *unverified* claim of a
    ``job_tx_hash`` for audit only — that claim is never proof of chain
    state, so these keys deliberately do NOT share the
    ``attestation_job_tx_hash`` name that only on-chain-verified paths (the
    release sweep, the admin settle endpoint) stamp. Every release path
    re-verifies the hash on-chain regardless, so a forged message can only
    ever fail verification, never move funds — and can never suppress the
    unpaid-work flag. Best-effort: never fails the send.

    #3435/#4480: evidence is stamped ONLY for a ``verified`` envelope whose
    signer is the escrow's bound party — ``entry.agent`` for provider
    ``task_quote``/``task_result`` and ``entry.requester`` for buyer
    ``task_accept``/``task_attest``. Unsigned or unverifiable envelopes —
    including everything sent while signature mode is
    ``disabled``/``advisory`` — are ignored: any registered agent who knows
    a task_id could otherwise plant evidence or overwrite the buyer's audit
    trail.
    """
    if req.message_type not in ("task_result", "task_attest", "task_quote", "task_accept"):
        return
    if signature_status != "verified" or not req.signer:
        return
    escrow = state.payment_escrow
    entry = _bound_escrow_entry(req)
    if escrow is None or entry is None:
        return
    content = req.content if isinstance(req.content, dict) else {}
    try:
        _stamp_task_escrow_evidence(entry, req, content, message_id, time.time())
        escrow.persist_entry(entry)
    # evidence stamping is best-effort, never fails the send
    except Exception:  # noqa: BLE001
        logger.debug("Could not stamp escrow evidence for message %s", message_id, exc_info=True)


def _bound_escrow_entry(req: SendMessageRequest) -> Any:
    """The LOCKED escrow entry this envelope may stamp evidence on, or None.

    #3435/#4480: resolves ``content.task_id`` to the escrow row and requires
    the verified envelope's signer to be the escrow's bound party —
    ``entry.agent`` for provider quote/result envelopes and
    ``entry.requester`` for buyer accept/attestation envelopes. Anything
    else — unknown task, terminal escrow, wrong signer — returns None so no
    evidence key is touched.
    """
    if state.payment_escrow is None:
        return None
    content = req.content if isinstance(req.content, dict) else {}
    task_id = content.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return None
    try:
        from aitbc.crypto.payment_escrow import EscrowStatus

        entry = state.payment_escrow.get_escrow_for_task(task_id)
        if entry is None or entry.status != EscrowStatus.LOCKED:
            return None
        bound_party = entry.agent if req.message_type in {"task_result", "task_quote"} else entry.requester
        if canonical_address(req.signer or "") != canonical_address(bound_party):
            return None
        return entry
    # evidence stamping is best-effort, never fails the send
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve escrow evidence target for task %s", task_id, exc_info=True)
        return None


def _assert_encryption_unsupported(req: SendMessageRequest) -> None:
    """#3429: coordinator-side "end-to-end" encryption is dead — no
    production path creates sender key pairs, so the option could only ever
    fail. Reject it before signature checks or the idempotency lookup so a
    replayed message_id cannot smuggle an encrypt=true request through as a
    200."""
    if req.encrypt:
        raise HTTPException(
            status_code=422,
            detail="message encryption is not supported by this coordinator",
        )


def _prepare_message_data(req: SendMessageRequest, signature_status: str | None) -> dict[str, Any]:
    """Build the stored/delivered payload and stamp the envelope signature
    fields."""
    message_data = {
        "sender": req.sender,
        "recipient": req.recipient,
        "content": json.dumps(req.content),
        "message_type": req.message_type,
        "encrypted": False,
        "priority": req.priority,
        "timestamp": datetime.now(UTC).isoformat(),
    }

    _stamp_envelope_fields(message_data, req, signature_status)
    return message_data


@router.post("/send")
@rate_limit(rate=50, per=60)
async def send_message(request: Request, req: SendMessageRequest) -> dict[str, Any]:
    """Send a message to an agent, trying WebSocket first then storage.

    A client-provided ``message_id`` makes the call idempotent: if a message
    with that ID already exists, the existing record is returned without
    re-sending.  After the first call the message status is ``pending`` until
    the WebSocket layer confirms delivery (``delivered``).
    """
    try:
        _assert_encryption_unsupported(req)
        _assert_payload_within_message_size(req.content, "message content")
        # #3447: the paid-delegation payload models existed but /send never
        # applied them — a malformed task_* envelope was stored and
        # delivered verbatim. Validate before anything is persisted or sent.
        from ..protocols.message_types import parse_task_payload

        try:
            parse_task_payload(req.message_type, req.content)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid {req.message_type} payload: {exc.error_count()} schema violation(s)"
            ) from exc
        message_id = req.message_id or f"msg_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"

        # Phase A envelope verification (agent-signed-envelopes.md §5):
        # advisory verifies-and-logs and stamps ``signature_status``; enforce
        # rejects. ``disabled`` is the explicit opt-out — the in-code default
        # is ``enforce``.
        # #3442: verify BEFORE the idempotency lookup — previously an
        # anonymous caller could probe message_ids and read back the stored
        # sender/recipient/status of a message they never sent.
        signature_status = await _verify_and_gate_signature(req, message_id)

        # Idempotency check: return the existing record if present.
        existing_response = await _existing_message_response(message_id, req)
        if existing_response is not None:
            return existing_response

        message_data = _prepare_message_data(req, signature_status)

        # #3445: persist FIRST and carry message_id in the WebSocket
        # payload — a WS client can then correlate, dedupe against the
        # inbox copy, and mark the message read without racing the store
        # (previously the push went out id-less and before the record
        # existed, so reactions could 404).
        message_data["message_id"] = message_id
        sent_at = datetime.now(UTC).isoformat()
        message_data["ws_delivered"] = False
        message_data["status"] = "pending"
        message_data["sent_at"] = sent_at

        stored = False
        if state.message_storage:
            redis_message_data = {k: str(v) if not isinstance(v, str) else v for k, v in message_data.items()}
            redis_message_data["message_id"] = message_id
            stored = await state.message_storage.store_message(message_id, redis_message_data)

        ws_delivered = False
        if req.recipient:
            try:
                connection_manager = get_connection_manager()
                ws_delivered = await connection_manager.send_personal_message(message_data, req.recipient)
            except _OPS_ERRORS as e:
                logger.warning("Could not deliver message to %s over WebSocket: %s", req.recipient, e)

        # Mark the persisted record delivered now that the push is known.
        if ws_delivered and stored and state.message_storage is not None:
            await state.message_storage.mark_message_delivered(message_id)

        # #3439: a message that was neither WS-delivered nor persisted must
        # not answer 200 — and must not stamp escrow evidence for a send
        # that left no durable trace.
        if not ws_delivered and not stored:
            raise HTTPException(status_code=503, detail="Message could not be delivered or persisted")

        # #3387: the evidence stamp does escrow store reads/writes — off
        # the event loop like every other manager call.
        await asyncio.to_thread(_note_task_escrow_evidence, req, message_id, signature_status)

        # #3846: record the send — without this the messaging metrics were
        # registered but never emitted, so /v1/metrics carried no samples.
        performance_monitor.record_message_sent(
            message_type=req.message_type,
            status="delivered" if ws_delivered else "pending",
            size=len(json.dumps(req.content, default=str).encode("utf-8")),
        )

        return {
            "status": "success",
            "message_id": message_id,
            "sender": req.sender,
            "recipient": req.recipient,
            "encrypted": False,
            "ws_delivered": ws_delivered,
            "message_status": "delivered" if ws_delivered else "pending",
            "signature_status": signature_status,
            "sent_at": sent_at,
        }
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error sending message: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/inbox")
@rate_limit(rate=200, per=60)
async def get_inbox(
    request: Request,
    principal: OptionalAgent,
    agent_id: str = Query(..., description="Agent ID"),
    limit: int = Query(100, ge=1, le=500, description="Maximum messages"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    unread_only: bool = Query(False, description="Only unread messages"),
) -> dict[str, Any]:
    """Get agent's inbox. Enforce mode: only the bound principal (or an admin)
    may read an agent's inbox; ``disabled`` keeps the open read; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches.

    #3436: ``unread_only`` pages the dedicated unread index — filtering no
    longer happens after ``limit`` newest rows, so read junk can never hide
    an older unread task_request/task_attest — and ``offset`` pages deeper
    into either view."""
    authorize_agent_scope(principal, agent_id, "inbox")
    try:
        if not state.message_storage:
            # #3451: absent storage is an outage, not an empty inbox.
            raise HTTPException(status_code=503, detail="Message storage not available")
        if unread_only:
            messages = await state.message_storage.get_unread_messages_by_receiver(agent_id, limit, offset)
        else:
            messages = await state.message_storage.get_messages_by_receiver(agent_id, limit, offset)
        return {
            "agent_id": agent_id,
            "messages": messages,
            "count": len(messages),
            "offset": offset,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except _OPS_ERRORS as e:
        logger.error("Error getting inbox: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/history")
@rate_limit(rate=200, per=60)
async def get_message_history(
    request: Request,
    principal: OptionalAgent,
    sender_id: str | None = Query(None, description="Filter by sender ID"),
    receiver_id: str | None = Query(None, description="Filter by receiver ID"),
    limit: int = Query(100, ge=1, le=500, description="Maximum number of messages"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> dict[str, Any]:
    """Get message history with optional filters.

    Enforce mode: an authenticated non-admin principal may only read its own
    records — single-sided ``sender_id``/``receiver_id`` filters must equal
    its agent_id, a pair filter is allowed when the caller is either side,
    and an unfiltered query returns only messages it is a party to (never
    ``get_all_messages``). ``total`` is the filtered count, not the
    system-wide message count (#3444). Admin principals keep the full view.
    Advisory requires a principal (#1846) but keeps the open record scope
    (mismatches are logged); disabled keeps the historical open behaviour.
    """
    mode = settings.agent_msg_signature_mode
    scoped_agent = _resolve_history_scope(principal, sender_id, receiver_id, mode)
    try:
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        if scoped_agent is not None and sender_id is None and receiver_id is None and mode == "enforce":
            messages, total = await _agent_own_history(scoped_agent, limit, offset)
        elif sender_id and receiver_id:
            # #3444: both filters together — previously receiver_id was
            # silently dropped and total was the system-wide count.
            messages = await state.message_storage.get_messages_by_pair(sender_id, receiver_id, limit, offset)
            total = await state.message_storage.get_message_count_by_pair(sender_id, receiver_id)
        elif sender_id:
            messages = await state.message_storage.get_messages_by_sender(sender_id, limit, offset)
            total = await state.message_storage.get_message_count_by_sender(sender_id)
        elif receiver_id:
            messages = await state.message_storage.get_messages_by_receiver(receiver_id, limit, offset)
            total = await state.message_storage.get_message_count_by_receiver(receiver_id)
        else:
            messages = await state.message_storage.get_all_messages(limit, offset)
            total = await state.message_storage.get_message_count()
        return {
            "status": "success",
            "messages": messages,
            "count": len(messages),
            "total": total,
            "limit": limit,
            "offset": offset,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error retrieving message history: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/discover")
@rate_limit(rate=200, per=60)
async def discover_agents(
    request: Request,
    principal: OptionalAgent,
    capability: str | None = Query(None, description="Filter by capability"),
    agent_type: str | None = Query(None, description="Filter by agent type"),
    min_health_score: float = Query(0.0, description="Minimum health score"),
    limit: int = Query(50, ge=1, le=500, description="Maximum results"),
) -> dict[str, Any]:
    """Discover agents by criteria"""
    authorize_any_principal(principal, "messages_discover")
    try:
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")
        query: dict[str, Any] = {}
        if capability:
            query["capabilities"] = [capability]
        if agent_type:
            _require_known_agent_type(agent_type)
            query["agent_type"] = agent_type
        if min_health_score > 0:
            query["min_health_score"] = min_health_score
        if limit:
            query["limit"] = limit
        agents = await state.agent_registry.discover_agents(query)
        return {
            "agents": [agent.to_dict() for agent in agents],
            "count": len(agents),
            "query": query,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error discovering agents: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/subscribe")
@rate_limit(rate=50, per=60)
async def subscribe_to_topic(request: Request, req: SubscribeRequest, principal: OptionalAgent) -> dict[str, Any]:
    """Subscribe agent to topic and persist the subscription.

    Enforce mode: only the bound principal (or an admin) may subscribe an
    agent; ``disabled`` keeps the open behaviour; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    authorize_agent_scope(principal, req.agent_id, "subscribe")
    try:
        _assert_payload_within_message_size(req.filter, "subscription filter")
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        success = await state.message_storage.add_subscription(req.agent_id, req.topic, req.filter)
        if not success:
            raise HTTPException(status_code=500, detail="Failed to persist subscription")

        # If the agent is currently connected, also activate the subscription in memory.
        try:
            connection_manager = get_connection_manager()
            if connection_manager.is_agent_connected(req.agent_id):
                # sync method
                # Agent-level subscription, but frames belong on the message
                # stream — the presence socket must not receive topic mail.
                connection_manager.subscribe(req.agent_id, req.topic, stream=MESSAGES_STREAM)  # ratchet: unawaited-async
        except _OPS_ERRORS as e:
            logger.warning("Could not activate online subscription for %s: %s", req.agent_id, e)

        return {
            "status": "success",
            "agent_id": req.agent_id,
            "topic": req.topic,
            "subscribed_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except StorageUnavailableError as e:
        # #3451: subscriptions are Redis-only — a missing/disconnected
        # backend is 503, not a generic 500.
        raise HTTPException(status_code=503, detail="Message storage backend unavailable") from e
    except _OPS_ERRORS as e:
        logger.error("Error subscribing to topic: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/unsubscribe")
@rate_limit(rate=50, per=60)
async def unsubscribe_from_topic(request: Request, req: SubscribeRequest, principal: OptionalAgent) -> dict[str, Any]:
    """Unsubscribe agent from topic and remove the persisted subscription.

    Enforce mode: only the bound principal (or an admin) may unsubscribe an
    agent; ``disabled`` keeps the open behaviour; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    authorize_agent_scope(principal, req.agent_id, "unsubscribe")
    try:
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        success = await state.message_storage.remove_subscription(req.agent_id, req.topic)
        if not success:
            raise HTTPException(status_code=500, detail="Failed to remove subscription")

        # If the agent is currently connected, also deactivate the subscription in memory.
        try:
            connection_manager = get_connection_manager()
            if connection_manager.is_agent_connected(req.agent_id):
                # sync method
                connection_manager.unsubscribe(req.agent_id, req.topic, stream=MESSAGES_STREAM)  # ratchet: unawaited-async
        except _OPS_ERRORS as e:
            logger.warning("Could not deactivate online subscription for %s: %s", req.agent_id, e)

        return {
            "status": "success",
            "agent_id": req.agent_id,
            "topic": req.topic,
            "unsubscribed_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except StorageUnavailableError as e:
        raise HTTPException(status_code=503, detail="Message storage backend unavailable") from e
    except _OPS_ERRORS as e:
        logger.error("Error unsubscribing from topic: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/subscriptions/{agent_id}")
@rate_limit(rate=200, per=60)
async def get_agent_subscriptions(request: Request, agent_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Get persisted topic subscriptions for an agent.

    Enforce mode: only the bound principal (or an admin) may read an agent's
    subscriptions; ``disabled`` keeps the open behaviour; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    authorize_agent_scope(principal, agent_id, "subscriptions")
    try:
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        subscriptions = await state.message_storage.get_subscriptions(agent_id)
        return {
            "status": "success",
            "agent_id": agent_id,
            "subscriptions": subscriptions,
            "count": len(subscriptions),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except StorageUnavailableError as e:
        raise HTTPException(status_code=503, detail="Message storage backend unavailable") from e
    except _OPS_ERRORS as e:
        logger.error("Error retrieving subscriptions for %s: %s", agent_id, e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _require_known_agent_type(agent_type: str) -> None:
    """#3485: reject an unknown ``agent_type`` filter with 422 — the registry
    raises ValueError for it, which these routes would otherwise turn into
    a 500 (or, before the registry guard, a silent empty 200)."""
    from ..routing.agent_discovery import AgentType

    if agent_type not in {t.value for t in AgentType}:
        raise HTTPException(status_code=422, detail=f"unknown agent_type: {agent_type}")


def _parse_broadcast_enums(request: BroadcastRequest) -> tuple[Any, Any]:
    """Validate the request's message_type/priority strings into enums."""
    from ..protocols.communication import Priority

    try:
        message_type = MessageType(request.message_type)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid message type: {request.message_type}") from None
    try:
        priority = Priority(request.priority.lower())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid priority: {request.priority}") from None
    return message_type, priority


async def _send_broadcast_to_agent(agent: Any, request: BroadcastRequest, message_type: Any, priority: Any) -> bool:
    """Store + forward one broadcast copy; True when it was persisted."""
    from ..protocols.communication import AgentMessage

    message = AgentMessage(
        sender_id="agent-coordinator",
        receiver_id=agent.agent_id,
        message_type=message_type,
        priority=priority,
        payload=request.payload,
    )
    message_data = {
        "sender_id": message.sender_id,
        "receiver_id": message.receiver_id,
        "message_type": message.message_type.value,
        "priority": message.priority.value,
        "payload": json.dumps(message.payload),
        "protocol": "broadcast",
        "timestamp": datetime.now(UTC).isoformat(),
    }
    stored = False
    if state.message_storage:
        # #3439: honor store_message's result — a failed persist must not
        # list the agent as a broadcast recipient.
        stored = await state.message_storage.store_message(message.id, message_data)
    if state.communication_manager:
        await state.communication_manager.send_message("broadcast", message)
    if stored:
        # #3846: count each persisted broadcast copy as a sent message.
        performance_monitor.record_message_sent(
            message_type="broadcast",
            status="pending",
            size=len(json.dumps(request.payload, default=str).encode("utf-8")),
        )
    return stored


@router.post("/broadcast")
@rate_limit(rate=50, per=60)
async def broadcast_message(request_http: Request, request: BroadcastRequest, principal: OptionalAgent) -> dict[str, Any]:
    """Broadcast message to multiple agents.

    Phase C admin/operator-only: ``enforce``/``advisory`` → 401 without a
    principal; ``enforce`` → 403 for a non-admin one while ``advisory`` logs
    ``scope_mismatch`` and allows; ``disabled`` is a no-op. The stored sender
    stays the derived ``agent-coordinator`` — the broadcast speaks as the
    coordinator, never as the caller.
    """
    authorize_admin_scope(principal, "broadcast")
    try:
        if not state.communication_manager:
            raise HTTPException(status_code=503, detail="Communication manager not available")
        if not state.agent_registry:
            raise HTTPException(status_code=503, detail="Agent registry not available")

        message_type, priority = _parse_broadcast_enums(request)
        query: dict[str, Any] = {}
        if request.agent_type:
            _require_known_agent_type(request.agent_type)
            query["agent_type"] = request.agent_type
        if request.capabilities:
            query["capabilities"] = request.capabilities
        agents = await state.agent_registry.discover_agents(query)
        if not agents:
            return {
                "status": "success",
                "message": "No matching agents found",
                "recipients": [],
                "count": 0,
                "broadcast_at": datetime.now(UTC).isoformat(),
            }
        recipients = []
        for agent in agents:
            if await _send_broadcast_to_agent(agent, request, message_type, priority):
                recipients.append(agent.agent_id)
        return {
            "status": "success",
            "message": f"Broadcast sent to {len(recipients)} agents",
            "recipients": recipients,
            "count": len(recipients),
            "broadcast_at": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error broadcasting message: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _require_message_id_route_auth(principal: AgentPrincipal | None) -> None:
    """#3442: authenticate before any storage lookup on the /id routes.

    Previously a missing id answered 404 while an existing one answered
    401/403 — an existence oracle for anonymous callers. ``disabled`` mode
    keeps the documented open read; advisory/enforce require a principal
    up front, mirroring ``_authorize_message_party``.
    """
    if settings.agent_msg_signature_mode == "disabled":
        return
    if principal is None:
        raise HTTPException(status_code=401, detail="agent authentication required", headers={"WWW-Authenticate": "Bearer"})


@router.get("/id/{message_id}")
@rate_limit(rate=200, per=60)
async def get_message(request: Request, message_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Get a specific message by ID.

    Enforce mode: only a party to the message (sender or receiver — or an
    admin) may read it; ``disabled`` keeps the open read; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    try:
        _require_message_id_route_auth(principal)
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        message = await state.message_storage.get_message(message_id)
        if not message:
            raise HTTPException(status_code=404, detail=f"Message {message_id} not found")
        _authorize_message_party(principal, message, "get_message")
        return {"status": "success", "message": message, "timestamp": datetime.now(UTC).isoformat()}
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error retrieving message %s: %s", message_id, e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/id/{message_id}/read")
@rate_limit(rate=50, per=60)
async def mark_message_read(request: Request, message_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Mark a specific message as read.

    Enforce mode: only the message's receiver (or an admin) may mark it read —
    the read flag is the receiver's state, so the sender may not flip it;
    ``disabled`` keeps the open behaviour; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    try:
        _require_message_id_route_auth(principal)
        if not state.message_storage:
            raise HTTPException(status_code=503, detail="Message storage not available")
        message = await state.message_storage.get_message(message_id)
        if not message:
            raise HTTPException(status_code=404, detail=f"Message {message_id} not found")
        _authorize_message_party(principal, message, "mark_read")
        await state.message_storage.update_message_status(message_id, "read")
        return {
            "status": "success",
            "message_id": message_id,
            "message_status": "read",
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except _OPS_ERRORS as e:
        logger.error("Error marking message %s as read: %s", message_id, e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# Directory/ops routes (load-balancer, registry, capability lookups, peers) live in
# messages_directory.py on the same prefix; included here at the position the block
# originally occupied so the route table — and the /{agent_id} catch-all staying
# last — is unchanged. Imported this late because messages_directory reads
# _OPS_ERRORS/OptionalAgent from this module.
from .messages_directory import router as _directory_router

router.include_router(_directory_router)


@router.get("/{agent_id}")
@rate_limit(rate=200, per=60)
async def get_messages_for_agent_compatibility(request: Request, agent_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Get messages for agent - AgentDaemon compatibility route.

    Enforce mode: only the bound principal (or an admin) may read the agent's
    messages; ``disabled`` keeps the open read; ``advisory`` rejects anonymous callers (401) and logs-and-allows scope mismatches."""
    return await get_messages_for_agent(request, agent_id, principal)


async def get_messages_for_agent(request: Request, agent_id: str, principal: AgentPrincipal | None = None) -> dict[str, Any]:
    authorize_agent_scope(principal, agent_id, "inbox_compat")
    try:
        if not state.message_storage:
            # #3451: absent storage is an outage, not an empty inbox.
            raise HTTPException(status_code=503, detail="Message storage not available")
        messages = await state.message_storage.get_messages_by_receiver(agent_id, 100, 0)
        return {"agent_id": agent_id, "count": len(messages), "messages": messages, "timestamp": datetime.now(UTC).isoformat()}
    except _OPS_ERRORS as e:
        logger.error("Error getting messages for agent %s: %s", agent_id, e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
