"""Agent task executor — provider side of the paid A2A delegation loop.

Polls this node's agent inbox on the hub agent-coordinator for TaskRequest /
TaskAccept envelopes (``/api/v1/agent/messages/inbox``), auto-quotes from the
miner's software-offer price table, executes accepted tasks against the local
services, stores results on the island IPFS daemon, and drives escrow
completion via ``/v1/tasks/{task_id}/complete``.

Message flow (all envelopes travel as ``content`` dicts in
``/api/v1/agent/messages/send`` with ``encrypt=false`` — the payloads are
negotiation metadata, not secrets):

    buyer  → TaskRequest {task_id, service_type, model, payload_ref, max_price, escrow_id}
    agent  → TaskQuote {task_id, price, eta, offer_id}   (or TaskReject)
    buyer  → TaskAccept {task_id}
    agent  → TaskResult {task_id, status, result_ref, result_hash}
    agent  → POST /v1/tasks/{task_id}/complete  (escrow release on-chain)
    agent  → TaskPaid {task_id, tx_hash}

Signing (docs/agent-coordinator/agent-signed-envelopes.md, Phase A/B): when a
signing key is configured the executor binds ``AGENT_EXECUTOR_ID`` to the miner
wallet at registration (``identity_address`` + ``identity_proof``), signs every
outbound envelope (``aitbc-agent-msg-v1``), and attaches ``X-Agent-*``
signed-request headers plus a ``agent_signature`` body field on the escrow
calls (``aitbc-agent-req-v1``). Key custody: ``AGENT_SIGNING_KEY`` (hex private
key) or the established ``AGENT_EXECUTOR_SIGNING_KEY`` / ``MINER_WALLET_KEY_FILE``
miner wallet file; the derived address must equal ``MINER_WALLET_ADDRESS`` when
that env var is set. With no key configured the executor runs exactly as
before, unsigned (advisory mode).

Enablement: ``AGENT_EXECUTOR_ENABLED=true`` in the miner env.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

import ipfs_pinning_sweeper

from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import ait_to_units
from aitbc.zk_model_circuits import get_model, text_to_field_array

# Service endpoints, health map, IPFS/content helpers and the whisper/ffmpeg/
# ipfs service handlers live in agent_task_services (#1860); every moved name
# is re-exported here so ``agent_task_executor.<name>`` keeps resolving for
# callers and for the tests' monkeypatch seams.
from agent_task_services import (
    FFMPEG_URL as FFMPEG_URL,
    ISLAND_IPFS_API as ISLAND_IPFS_API,
    OLLAMA_URL as OLLAMA_URL,
    WHISPER_URL as WHISPER_URL,
    _SERVICE_HEALTH as _SERVICE_HEALTH,
    _bounded_content as _bounded_content,
    _exec_ffmpeg as _exec_ffmpeg,
    _exec_ipfs as _exec_ipfs,
    _exec_whisper as _exec_whisper,
    _ipfs_object_size as _ipfs_object_size,
    _require_cid_arg as _require_cid_arg,
    _service_ready as _service_ready,
    _shop_access_headers as _shop_access_headers,
)

logger = get_logger(__name__)

# Executor failure surface: island IPFS HTTP calls, local state/key file IO,
# envelope signing/crypto, decimal math, and the data-shape errors task
# payloads can raise.
_OPS_ERRORS = (
    requests.exceptions.RequestException,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
)

# #3683: the subset of _OPS_ERRORS that can never succeed on retry — the
# envelope's data shape is deterministic, so re-handling it every sweep is
# pure poison. Everything else (RequestException, OSError, RuntimeError)
# stays retryable but is still capped by _INBOX_MAX_FAILURES.
_PERMANENT_ERRORS = (TypeError, ValueError, KeyError, AttributeError, ArithmeticError)

# Inbox messages whose handler keeps failing are dropped after this many
# sweeps (~50 min at the 30 s cadence) so a transient-forever failure cannot
# occupy the only inbox page either.
_INBOX_MAX_FAILURES = int(os.environ.get("AGENT_INBOX_MAX_FAILURES", "100"))
_INBOX_FAILS_MAX_ENTRIES = 5000

# Message types whose content must carry a usable task_id — without one the
# handler can only raise a deterministic error every sweep (#3683).
_TASK_MESSAGE_TYPES = frozenset({"task_request", "task_accept", "task_attest", "task_reject"})


def _drop_inbox_message(msg_id: str, done: list[str]) -> None:
    """Terminal handling for an envelope: dedup it and mark it read."""
    done.append(msg_id)
    _mark_read(msg_id)


def _task_id_usable(message_type: str, content: dict[str, Any]) -> bool:
    """Task-scoped envelopes must carry a non-empty-string task_id (#3683)."""
    if message_type not in _TASK_MESSAGE_TYPES:
        return True
    task_id = content.get("task_id")
    return isinstance(task_id, str) and bool(task_id.strip())


def _inbox_failure_is_fatal(state: dict[str, Any], msg_id: str, exc: BaseException) -> bool:
    """Record one handler failure; True when the message is poison (#3683)."""
    fails = state.get("inbox_fails")
    if not isinstance(fails, dict):
        fails = state["inbox_fails"] = {}
    fails[msg_id] = fails.get(msg_id, 0) + 1
    return isinstance(exc, _PERMANENT_ERRORS) or fails[msg_id] >= _INBOX_MAX_FAILURES


def _dispatch_inbox_message(
    message_type: str,
    message: dict[str, Any],
    content: dict[str, Any],
    provider_wallet: str,
    price_table: dict[str, dict[str, Any]],
    state: dict[str, Any],
) -> str | None:
    """Route a parsed envelope to its handler; returns the stats outcome."""
    if message_type == "task_request":
        return _handle_task_request(message, content, AGENT_EXECUTOR_ID, provider_wallet, price_table, state)
    if message_type == "task_accept":
        return _handle_task_accept(message, content, AGENT_EXECUTOR_ID, provider_wallet, state)
    if message_type == "task_attest":
        return _handle_task_attest(message, content, AGENT_EXECUTOR_ID, provider_wallet, state)
    if message_type == "task_reject":
        _handle_task_reject(message, content, state)
    return None


# --- Configuration ---------------------------------------------------------

COORDINATOR_URL = os.environ.get("AGENT_COORDINATOR_URL") or os.environ.get("COORDINATOR_URL", "https://hub.aitbc.invalid")
AGENT_EXECUTOR_ID = os.environ.get("AGENT_EXECUTOR_ID") or os.environ.get("MINER_ID", "aitbc-miner-1")
STATE_PATH = Path(os.environ.get("AGENT_EXECUTOR_STATE", "/var/lib/aitbc/data/agent_executor_state.json"))
HTTP_TIMEOUT = int(os.environ.get("AGENT_EXECUTOR_HTTP_TIMEOUT", "30"))

_MAX_DONE = 2000


def _url_id(value: str) -> str:
    """Percent-encode a path segment (#2914).

    task_id/message_id/agent_id arrive from coordinator or buyer-controlled
    payloads; interpolated raw they can rewrite the request path while the
    auth headers still attach. Encoding keeps the segment a single path
    component — the server decodes it back to the original id.
    """
    return quote(str(value), safe="")


# --- State file -------------------------------------------------------------

# Shop-gate credentials a buyer may embed in a task_request (#3677): they are
# forwarded to the gated shop service at execution time but must never reach
# the state file. The persisted request is redacted; the live copy lives in
# memory only, so a restart fails shop-gated work closed (401) rather than
# leaking the secret at rest.
_SHOP_SECRET_KEYS = ("access_key", "access_secret")
_LIVE_REQUESTS: dict[str, dict[str, Any]] = {}


def _redact_request_secrets(request: Any) -> Any:
    """Copy of a task request without shop credentials (#3677)."""
    if not isinstance(request, dict):
        return request
    return {k: v for k, v in request.items() if k not in _SHOP_SECRET_KEYS}


def _quarantine_state_file(reason: BaseException) -> None:
    """Move an unreadable state file aside instead of silently resetting (#1486).

    ``done``/``quotes`` are the executor's dedup and pricing memory — resetting
    them silently re-runs paid work. The corrupt file is renamed so the next
    sweep starts clean while the evidence is preserved for inspection.
    """
    logger.warning(
        "Agent executor state file %s unreadable (%s); quarantining it and starting with empty state",
        STATE_PATH,
        reason,
    )
    try:
        quarantine = STATE_PATH.with_name(f"{STATE_PATH.name}.corrupt-{int(time.time())}")
        STATE_PATH.replace(quarantine)
        logger.warning("Quarantined corrupt executor state to %s", quarantine)
    except OSError as e:
        logger.warning("Could not quarantine corrupt state file %s: %s", STATE_PATH, e)


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text())
    except FileNotFoundError:
        return {"done": [], "quotes": {}}  # first run — no state yet, nothing to warn about
    except (OSError, ValueError, TypeError) as e:
        _quarantine_state_file(e)
        return {"done": [], "quotes": {}}
    if isinstance(data, dict):
        data.setdefault("done", [])
        data.setdefault("quotes", {})
        data.setdefault("inbox_fails", {})
        # #3677: scrub shop credentials from any quote persisted before the
        # redaction existed — they are re-supplied from _LIVE_REQUESTS.
        for quote in data["quotes"].values():
            if isinstance(quote, dict) and "request" in quote:
                quote["request"] = _redact_request_secrets(quote["request"])
        return data
    _quarantine_state_file(ValueError("state file does not contain a JSON object"))
    return {"done": [], "quotes": {}}


def _save_state(state: dict[str, Any]) -> None:
    state["done"] = state.get("done", [])[-_MAX_DONE:]
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename: a crash mid-write must not leave a truncated JSON
        # file that the next sweep would have to quarantine (#1486).
        # #3677: persist a redacted copy — the in-memory `state` keeps the
        # live requests so same-process execution still has the credentials.
        persisted = dict(state)
        persisted_quotes: dict[str, Any] = {}
        quotes = state.get("quotes")
        if isinstance(quotes, dict):
            for task_id, quote in quotes.items():
                if isinstance(quote, dict):
                    quote = {**quote, "request": _redact_request_secrets(quote.get("request"))}
                persisted_quotes[task_id] = quote
        persisted["quotes"] = persisted_quotes
        tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.tmp")
        tmp.write_text(json.dumps(persisted, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(STATE_PATH)
    except (OSError, TypeError, ValueError) as e:
        logger.warning("Could not persist executor state: %s", e)


# --- Signing key custody -----------------------------------------------------
#
# The executor signs outbound envelopes, read requests and escrow calls with
# the miner wallet key — the operator decision is identity_address == payout
# wallet. Resolution order follows the established miner pattern:
# ``AGENT_SIGNING_KEY`` (hex private key) → ``AGENT_EXECUTOR_SIGNING_KEY``
# (same, legacy name) → ``MINER_WALLET_KEY_FILE`` (JSON wallet file with
# ``private_key``/``address``, default ``/var/lib/aitbc/wallets/default.json``).
# The material is resolved once per configuration and cached; tests change the
# env between cases, so the cache key is the resolved input tuple.

#: Domain prefix for signed *requests* (read/mutation calls carried in
#: ``X-Agent-*`` headers and the escrow-call ``agent_signature``). The
#: coordinator-side verifier for this domain lands in a later phase.
AGENT_REQ_DOMAIN = "aitbc-agent-req-v1"

_signing_cache_inputs: tuple[Any, ...] | None = None
_signing_cache_value: tuple[str | None, str | None] = (None, None)
_warned_unsigned = False
_warned_wallets_perms = False


def _warn_unsigned_once() -> None:
    global _warned_unsigned
    if not _warned_unsigned:
        logger.warning(
            "No agent signing key configured (AGENT_SIGNING_KEY / AGENT_EXECUTOR_SIGNING_KEY / "
            "MINER_WALLET_KEY_FILE) — agent traffic is UNSIGNED; the coordinator accepts it in "
            "advisory mode only"
        )
        _warned_unsigned = True


def _warn_wallets_perms(key_file: str) -> None:
    """One-shot drift diagnostic for an unreadable wallet key file (#2433).

    The 21 Nov incident: ``/var/lib/aitbc/wallets`` drifted to mode ``700`` and
    the miner (group ``aitbc-services``) silently lost signing for ~9h. When the
    key file cannot be read at all, report the directory's actual mode/owner so
    the operator sees *why* instead of a generic unsigned warning.
    """
    global _warned_wallets_perms
    if _warned_wallets_perms:
        return
    _warned_wallets_perms = True
    wallet_dir = os.path.dirname(key_file) or "."
    try:
        st = os.stat(wallet_dir)
        mode = f"{stat.S_IMODE(st.st_mode):04o}"
        owner = f"uid={st.st_uid} gid={st.st_gid}"
    except OSError as e:
        mode, owner = "unreadable", str(e)
    logger.error(
        "Agent wallet key file %s is not readable — dir %s mode=%s %s. "
        "Expected mode 750 owned aitbc-wallet:aitbc-services (setup.sh); "
        "a drifted mode like 700 locks out group members such as the miner. "
        "Agent traffic is UNSIGNED until fixed: chmod 750 %s && "
        "chown aitbc-wallet:aitbc-services %s",
        key_file,
        wallet_dir,
        mode,
        owner,
        wallet_dir,
        wallet_dir,
    )


def _read_wallet_key_file(key_file: str) -> str | None:
    """Read ``private_key`` from the wallet JSON, or None when unreadable.

    A ``PermissionError`` gets the one-shot perms-drift diagnostic (#2433) —
    the dir mode/owner is the actionable detail, not just "no key".
    """
    try:
        data = json.loads(Path(key_file).read_text())
    except PermissionError:
        _warn_wallets_perms(key_file)
        return None
    except (OSError, ValueError, TypeError):
        return None
    return str(data["private_key"]) if data.get("private_key") else None


def _signing_material(provider_wallet: str = "") -> tuple[str | None, str | None]:
    """Resolve ``(private_key, derived_address)`` for agent signing, or ``(None, None)``.

    When ``MINER_WALLET_ADDRESS`` is set in the environment it must equal the
    derived address — a mismatch is a misconfigured key and fails fast. A
    mismatch against the call-site ``provider_wallet`` only disables signing
    for that call (never sign as a different identity than the escrow agent).
    """
    global _signing_cache_inputs, _signing_cache_value
    env_key = (os.environ.get("AGENT_SIGNING_KEY") or os.environ.get("AGENT_EXECUTOR_SIGNING_KEY") or "").strip()
    key_file = os.environ.get("MINER_WALLET_KEY_FILE", "/var/lib/aitbc/wallets/default.json")
    wallet_env = os.environ.get("MINER_WALLET_ADDRESS", "").strip()
    inputs = (env_key, key_file, wallet_env, provider_wallet)
    if inputs == _signing_cache_inputs:
        return _signing_cache_value

    key = env_key or _read_wallet_key_file(key_file)

    if key is None:
        _warn_unsigned_once()
        result: tuple[str | None, str | None] = (None, None)
    else:
        from aitbc.crypto.crypto import derive_ethereum_address
        from aitbc.crypto.signature_recovery import canonical_address

        try:
            address = derive_ethereum_address(key)
        except (ValueError, TypeError, AttributeError) as e:
            logger.error("Configured agent signing key is invalid (%s) — running unsigned", e)
            result = (None, None)
        else:
            if wallet_env and canonical_address(wallet_env) != canonical_address(address):
                raise RuntimeError(
                    f"MINER_WALLET_ADDRESS ({wallet_env}) does not match the configured agent signing "
                    f"key, which derives {address} — refusing to run with a mismatched identity"
                )
            if provider_wallet and canonical_address(provider_wallet) != canonical_address(address):
                logger.warning(
                    "Agent signing key derives %s but the provider wallet is %s — not signing this call",
                    address,
                    provider_wallet,
                )
                result = (None, None)
            else:
                result = (key, address)
    # #3685: cache only a resolved key — caching a failed read as
    # (None, None) pinned the executor to unsigned envelopes for the
    # process lifetime even after the key file was repaired (e.g. the
    # #2433 perms fix). An unresolved result is recomputed on the next
    # call, so the file is re-read.
    if result[0] is not None:
        _signing_cache_inputs = inputs
        _signing_cache_value = result
    return result


def _provider_signing_key(provider_wallet: str) -> str | None:
    """Private key proving control of the provider wallet (compat wrapper)."""
    key, _address = _signing_material(provider_wallet)
    return key


def _provider_payee_address(provider_wallet: str) -> str | None:
    """The address an escrow must pay this miner, or ``None`` when unknowable.

    #4400: ``MINER_WALLET_ADDRESS`` unset used to skip the payee checks
    entirely (``if provider_wallet and ...``), so a task whose escrow paid
    another agent was accepted and run unpaid. When the env is empty the
    signing key's derived address is the payee; when neither exists there
    is no identity to check against and callers must fail closed.
    """
    if provider_wallet:
        return provider_wallet
    _key, address = _signing_material("")
    return address


def _sign_req_payload(payload: dict[str, Any], private_key: str) -> str:
    """secp256k1 over ``keccak256("aitbc-agent-req-v1:" + canonical_json(payload))``."""
    from aitbc.crypto.agent_envelope import domain_digest
    from aitbc.crypto.crypto import sign_transaction_hash

    return "0x" + sign_transaction_hash(domain_digest(payload, AGENT_REQ_DOMAIN).hex(), private_key).removeprefix("0x")


def _agent_request_headers(
    agent_id: str,
    *,
    method: str,
    path: str,
    body: bytes | None = None,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Fresh ``X-Agent-*`` signed-request headers; empty dict when unsigned.

    #3847: since #3425 the coordinator verifies the *bound* request claim —
    ``{"agent_id","timestamp","nonce","method","path","body_sha256","audience"}``
    in the ``aitbc-agent-req-v1`` domain — so callers must pass the exact
    request ``method``, the server-side ``path`` (decoded, no query string),
    and ``body`` as the exact wire bytes (``None`` for bodyless calls). A new
    nonce + timestamp are generated per call unless supplied, so the sweep
    loop cannot replay-collide on the coordinator's ``(agent, nonce)`` dedup.
    """
    key, _address = _signing_material()
    if not key:
        return {}
    from aitbc.crypto import generate_nonce
    from aitbc.crypto.agent_envelope import request_body_digest, request_claim, sign_request_claim

    ts = timestamp or datetime.now(UTC).isoformat()
    nc = nonce or generate_nonce(16)
    claim = request_claim(
        agent_id=agent_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        body_sha256=request_body_digest(body),
    )
    return {
        "X-Agent-Id": agent_id,
        "X-Agent-Signature": sign_request_claim(claim, key),
        "X-Agent-Timestamp": ts,
        "X-Agent-Nonce": nc,
    }


def _json_body_bytes(body: dict[str, Any]) -> bytes:
    """Serialize a request body exactly as ``requests``' ``json=`` would, so the
    signed ``body_sha256`` claim covers the wire bytes byte-for-byte."""
    return json.dumps(body, allow_nan=False).encode("utf-8")


# --- Coordinator helpers ----------------------------------------------------


def _send_message(sender: str, recipient: str, message_type: str, content: dict[str, Any]) -> bool:
    """Send a negotiation message via the coordinator REST API (unencrypted).

    With a signing key configured the request is a Phase-A signed envelope:
    ``signature`` covers every ``SendMessageRequest`` field (the server's
    ``signing_payload()`` is ``model_dump(exclude={"signature"})``), so the
    full field set — including defaults like ``priority``/``message_id`` — is
    sent verbatim.
    """
    key, address = _signing_material()
    if key and address:
        from aitbc.crypto import generate_nonce
        from aitbc.crypto.agent_envelope import AGENT_MSG_SIGNATURE_VERSION, sign_agent_envelope

        body: dict[str, Any] = {
            "sender": sender,
            "recipient": recipient,
            "content": content,
            "message_type": message_type,
            "encrypt": False,
            "priority": "normal",
            "ttl": 3600,
            "message_id": None,
            "signer": address,
            "signature_version": AGENT_MSG_SIGNATURE_VERSION,
            "timestamp": datetime.now(UTC).isoformat(),
            "nonce": generate_nonce(16),
        }
        try:
            body["signature"] = sign_agent_envelope(body, key)
        except (ValueError, TypeError, AttributeError) as e:
            logger.error("Envelope signing failed (%s) — sending unsigned", e)
            body.pop("signer", None)
            body.pop("signature_version", None)
            body.pop("timestamp", None)
            body.pop("nonce", None)
            body.pop("message_id", None)
            body.pop("priority", None)
    else:
        _warn_unsigned_once()
        body = {
            "sender": sender,
            "recipient": recipient,
            "content": content,
            "message_type": message_type,
            "encrypt": False,
            "ttl": 3600,
        }
    try:
        resp = requests.post(
            f"{COORDINATOR_URL}/api/v1/agent/messages/send",
            json=body,
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning("Message send to %s failed: %s %s", recipient, resp.status_code, resp.text[:200])
            return False
        return True
    except requests.RequestException as e:
        logger.warning("Message send to %s unreachable: %s", recipient, e)
        return False


def _mark_read(message_id: str) -> None:
    # claim path uses the raw id — the server verifies against the decoded
    # request.url.path; the wire URL keeps _url_id percent-encoding (#2914).
    path = f"/api/v1/agent/messages/id/{message_id}/read"
    try:
        requests.post(
            f"{COORDINATOR_URL}/api/v1/agent/messages/id/{_url_id(message_id)}/read",
            headers=_agent_request_headers(AGENT_EXECUTOR_ID, method="POST", path=path),
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException:
        pass


def _fetch_inbox(agent_id: str, limit: int = 100) -> list[dict[str, Any]]:
    try:
        resp = requests.get(
            f"{COORDINATOR_URL}/api/v1/agent/messages/inbox",
            params={"agent_id": agent_id, "limit": str(limit), "unread_only": "true"},
            headers=_agent_request_headers(agent_id, method="GET", path="/api/v1/agent/messages/inbox"),
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning("Inbox poll failed: %s %s", resp.status_code, resp.text[:200])
            return []
        data = resp.json()
        return [m for m in data.get("messages", []) if isinstance(m, dict)]
    except (requests.RequestException, ValueError) as e:
        logger.warning("Inbox poll error: %s", e)
        return []


def _fetch_registration_nonce(agent_id: str) -> dict[str, str] | None:
    """One-time 300 s nonce (+ chain_id) for the registration identity claim."""
    try:
        resp = requests.get(
            f"{COORDINATOR_URL}/v1/agents/nonce",
            params={"agent_id": agent_id},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("nonce"):
                return {
                    "nonce": str(data["nonce"]),
                    "chain_id": str(data.get("chain_id") or ""),
                    # #3965: the coordinator echoes the island it serves so
                    # agents without chain access can report it explicitly.
                    "island_id": str(data.get("island_id") or ""),
                }
    except (requests.RequestException, ValueError):
        pass
    return None


def _bound_identity(agent_id: str) -> str | None:
    """The ``identity_address`` the registry has bound to ``agent_id``, if any."""
    try:
        resp = requests.get(f"{COORDINATOR_URL}/v1/agents/{_url_id(agent_id)}", timeout=HTTP_TIMEOUT)
        if resp.status_code == 200:
            agent = resp.json().get("agent")
            if isinstance(agent, dict):
                bound = agent.get("identity_address")
                return str(bound) if bound else None
    except (requests.RequestException, ValueError):
        pass
    return None


def _register_agent(agent_id: str, wallet: str, services: list[str]) -> bool:
    """Register/refresh this executor's agent identity on the coordinator.

    With a signing key, the request carries the §3 identity attestation:
    ``identity_address`` (the miner wallet = payout address) plus an
    ``identity_proof`` over the canonical claim ``{"agent_id",
    "identity_address", "chain_id", "nonce", "registered_at"}`` where ``nonce``
    is the one-time value from ``GET /v1/agents/nonce``.
    """
    # #4624: advertise the served service types as capabilities too —
    # discovery filters on `capabilities` only, so a record carrying just
    # "paid_delegation" is invisible to `agent-comm discover --capabilities
    # whisper` even though this executor serves whisper.
    capabilities = list(dict.fromkeys(["paid_delegation", *services]))
    body: dict[str, Any] = {
        "agent_id": agent_id,
        "agent_type": "worker",
        "capabilities": capabilities,
        "services": services,
        "endpoints": {},
        "metadata": {"wallet": wallet, "role": "provider-executor"},
    }
    key, address = _signing_material(wallet)
    if key and address:
        nonce_info = _fetch_registration_nonce(agent_id)
        if nonce_info:
            from aitbc.crypto.agent_envelope import identity_claim, sign_identity_claim

            registered_at = datetime.now(UTC).isoformat()
            claim = identity_claim(
                agent_id=agent_id,
                identity_address=address,
                chain_id=nonce_info["chain_id"],
                nonce=nonce_info["nonce"],
                registered_at=registered_at,
            )
            body.update(
                {
                    "identity_address": address,
                    "identity_proof": sign_identity_claim(claim, key),
                    "identity_nonce": nonce_info["nonce"],
                    "registered_at": registered_at,
                    "chain_id": nonce_info["chain_id"],
                }
            )
            if nonce_info.get("island_id"):
                body["island_id"] = nonce_info["island_id"]
        else:
            logger.warning("No registration nonce from coordinator — registering without identity proof")
    try:
        resp = requests.post(
            f"{COORDINATOR_URL}/v1/agents/register",
            json=body,
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 200:
            return True
        if resp.status_code == 409:
            # Bound agent re-registrations must re-prove the *bound* key. The
            # registry lookup disambiguates: bound to our key/wallet is benign
            # (identity already ours); bound to a foreign key is a hijack
            # signal — rotate via PUT /v1/agents/{id}/identity instead.
            bound = _bound_identity(agent_id)
            ours = {a for a in (address, wallet) if a}
            if bound and ours:
                from aitbc.crypto.signature_recovery import canonical_address

                if canonical_address(bound) in {canonical_address(a) for a in ours}:
                    logger.info("Agent %s already bound to our identity %s — re-registration not needed", agent_id, bound)
                    return True
            logger.error(
                "Agent %s is bound to a different identity (%s) — refusing to re-register; "
                "rotate identity explicitly if this key change is intended",
                agent_id,
                bound,
            )
            return False
        logger.warning("Agent registration failed: %s %s", resp.status_code, resp.text[:200])
    except requests.RequestException as e:
        logger.warning("Agent registration unreachable: %s", e)
    return False


def _task_escrow_status(task_id: str) -> dict[str, Any] | None:
    try:
        resp = requests.get(
            f"{COORDINATOR_URL}/v1/tasks/{_url_id(task_id)}/escrow",
            headers=_agent_request_headers(AGENT_EXECUTOR_ID, method="GET", path=f"/v1/tasks/{task_id}/escrow"),
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 200:
            data = resp.json()
            return data.get("escrow") if isinstance(data, dict) else None
    except (requests.RequestException, ValueError):
        pass
    return None


def _escrow_lock_confirmed(escrow: dict[str, Any] | None) -> bool:
    """True only when the lock is anchored on-chain.

    ``escrow_status == "locked"`` alone is not enough: a bookkeeping-only row
    (no ``tx_hash_lock`` and no ``contract_id``) has no funds behind it and
    must not drive free work.
    """
    if not escrow:
        return False
    return bool(escrow.get("tx_hash_lock") or escrow.get("contract_id"))


def _signed_body(
    action: str,
    task_id: str,
    provider_wallet: str,
    extra: dict[str, Any] | None = None,
    req_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the signed request body for escrow-bound task calls.

    Two signatures coexist while the coordinator migrates:

    * ``signature`` — the *live* check (commit 23ad910d6): ``recover_signer``
      over ``{"action","task_id","signed_at"[,"amount_units"]}``. Kept verbatim
      so today's coordinator still accepts the call.
    * ``agent_signature`` — the Phase-B signed-request field: secp256k1 over
      ``{"task_id", <amount_units|reason>, "timestamp","nonce"}`` in the
      ``aitbc-agent-req-v1`` domain. Server-side verification lands in a later
      phase; the fields are emitted now.
    """
    signed_at = int(time.time())
    signed: dict[str, Any] = {"action": action, "task_id": task_id, "signed_at": signed_at}
    if extra:
        signed.update(extra)
    body = dict(signed)
    if req_fields:
        body.update(req_fields)
    key, _address = _signing_material(provider_wallet)
    if key:
        from aitbc.crypto import generate_nonce
        from aitbc.crypto.crypto import sign_transaction_data

        body["signature"] = sign_transaction_data(signed, key)
        timestamp = datetime.now(UTC).isoformat()
        nonce = generate_nonce(16)
        req_payload: dict[str, Any] = {"task_id": task_id, "timestamp": timestamp, "nonce": nonce}
        req_payload.update(req_fields if req_fields is not None else (extra or {}))
        body["timestamp"] = timestamp
        body["nonce"] = nonce
        body["agent_signature"] = _sign_req_payload(req_payload, key)
    else:
        logger.warning("Calling %s on %s unsigned — coordinator will reject provider-bound escrows", action, task_id)
    return body


def _complete_task(
    task_id: str,
    provider_wallet: str,
    amount_units: int | None = None,
    result_ref: str | None = None,
    job_tx_hash: str | None = None,
    result_hash: str | None = None,
) -> dict[str, Any] | None:
    try:
        extra: dict[str, Any] = {"amount_units": amount_units} if amount_units is not None else {"amount_units": 0}
        if result_ref:
            extra["result_ref"] = result_ref
        body = _signed_body("complete", task_id, provider_wallet, extra)
        # #3080: job_tx_hash is the buyer's attestation — the coordinator
        # verifies it resolves to a sealed buyer-signed software_job record
        # before releasing. Like result_hash it rides post-signing: the
        # req-v1 claim shape is fixed, and a tampered hash simply fails the
        # chain's own binding check. result_hash is the provider's claim,
        # cross-checked against the attested record coordinator-side.
        if job_tx_hash:
            body["job_tx_hash"] = job_tx_hash
        if result_hash:
            body["result_hash"] = result_hash
        body_bytes = _json_body_bytes(body)
        headers = _agent_request_headers(
            AGENT_EXECUTOR_ID,
            method="POST",
            path=f"/v1/tasks/{task_id}/complete",
            body=body_bytes,
            timestamp=body.get("timestamp") if isinstance(body.get("timestamp"), str) else None,
            nonce=body.get("nonce") if isinstance(body.get("nonce"), str) else None,
        )
        resp = requests.post(
            f"{COORDINATOR_URL}/v1/tasks/{_url_id(task_id)}/complete",
            data=body_bytes,
            headers={**headers, "Content-Type": "application/json"},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, dict) else None
        logger.warning("Task complete failed: %s %s", resp.status_code, resp.text[:200])
    except (requests.RequestException, ValueError) as e:
        logger.warning("Task complete error: %s", e)
    return None


def _fail_task(task_id: str, provider_wallet: str, reason: str | None = None) -> None:
    try:
        req_fields = {"reason": reason or "execution_failed"}
        body = _signed_body("fail", task_id, provider_wallet, req_fields=req_fields)
        body_bytes = _json_body_bytes(body)
        headers = _agent_request_headers(
            AGENT_EXECUTOR_ID,
            method="POST",
            path=f"/v1/tasks/{task_id}/fail",
            body=body_bytes,
            timestamp=body.get("timestamp") if isinstance(body.get("timestamp"), str) else None,
            nonce=body.get("nonce") if isinstance(body.get("nonce"), str) else None,
        )
        requests.post(
            f"{COORDINATOR_URL}/v1/tasks/{_url_id(task_id)}/fail",
            data=body_bytes,
            headers={**headers, "Content-Type": "application/json"},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        logger.warning("Task fail call error: %s", e)


# --- IPFS helpers (island daemon) --------------------------------------------

# Payload bounds (#801): the buyer chooses payload_ref, so the cat and every
# service response are capped — refuse above the cap before holding it.
_TASK_MAX_PAYLOAD_ENV = "AGENT_TASK_MAX_PAYLOAD_BYTES"
_TASK_DEFAULT_MAX_BYTES = 512 * 1024 * 1024  # sized to the ffmpeg upload limit

# #3841: service *responses* get their own bound, separate from the payload
# cap. Every handler answer is small JSON/text — whisper returns a transcript
# document, ffmpeg returns the output's IPFS CID (the media itself is never
# inlined), ollama is clamped to _OLLAMA_MAX_NUM_PREDICT tokens — so the
# 512 MiB payload bound let one paid task buffer ~512 MiB of RSS for no
# legitimate reason. 16 MiB is >100x the largest realistic response.
_TASK_RESPONSE_MAX_PAYLOAD_ENV = "AGENT_TASK_MAX_RESPONSE_BYTES"
_TASK_DEFAULT_RESPONSE_MAX_BYTES = 16 * 1024 * 1024


def _task_max_payload_bytes() -> int:
    try:
        return max(1, int(os.environ.get(_TASK_MAX_PAYLOAD_ENV, _TASK_DEFAULT_MAX_BYTES)))
    except ValueError:
        return _TASK_DEFAULT_MAX_BYTES


def _task_response_max_bytes() -> int:
    try:
        return max(1, int(os.environ.get(_TASK_RESPONSE_MAX_PAYLOAD_ENV, _TASK_DEFAULT_RESPONSE_MAX_BYTES)))
    except ValueError:
        return _TASK_DEFAULT_RESPONSE_MAX_BYTES


def _ipfs_cat(cid: str, timeout: int = 120, max_bytes: int | None = None) -> bytes:
    _require_cid_arg(cid)
    cap = _task_max_payload_bytes() if max_bytes is None else max_bytes
    # The size preflight shares the read fuse: a CID the swarm cannot serve
    # hangs both probes, and the fallback path (#2955) must not wait out a
    # full-length stat before the cat even starts.
    size = _ipfs_object_size(cid, timeout=min(timeout, 30))
    if size is not None and size > cap:
        raise ValueError(f"IPFS object {cid} is {size} bytes, over the {cap} cap")
    resp = requests.post(f"{ISLAND_IPFS_API}/api/v0/cat", params={"arg": cid}, timeout=timeout, stream=True)
    resp.raise_for_status()
    return _bounded_content(resp, cap)


# #2955: the local swarm read is best-effort — a provider whose bitswap path
# to the buyer is broken watches cat hang to the full timeout and the paid
# task fails. Give the local daemon a short fuse, then fall back to the
# coordinator's party-scoped payload proxy, which serves the same bytes from
# the hub daemon (a public bootstrap member the buyer's daemon reaches).
_PAYLOAD_LOCAL_TIMEOUT_ENV = "AGENT_TASK_PAYLOAD_LOCAL_TIMEOUT"
_PAYLOAD_LOCAL_DEFAULT_TIMEOUT = 20


def _payload_local_timeout() -> int:
    try:
        return max(1, int(os.environ.get(_PAYLOAD_LOCAL_TIMEOUT_ENV, _PAYLOAD_LOCAL_DEFAULT_TIMEOUT)))
    except ValueError:
        return _PAYLOAD_LOCAL_DEFAULT_TIMEOUT


def _coordinator_payload_cat(task_id: str, cid: str, timeout: int = 120, max_bytes: int | None = None) -> bytes:
    """Fetch the task payload through the coordinator's escrow-party proxy (#2955).

    #3138: the proxy is transport, not authority — pass the CID the task
    named so the server refuses to substitute a different escrow-bound ref
    (409), and assert the echoed ``X-Aitbc-Served-Ref`` when the server
    provides it. Kubo's ``cat`` already verifies each block against its
    multihash during resolution, so ref-equality closes the remaining
    "proxy chooses what to serve" gap.
    """
    cap = _task_max_payload_bytes() if max_bytes is None else max_bytes
    params = {"expect": cid} if cid else None
    resp = requests.get(
        f"{COORDINATOR_URL}/v1/tasks/{_url_id(task_id)}/payload",
        headers=_agent_request_headers(AGENT_EXECUTOR_ID, method="GET", path=f"/v1/tasks/{task_id}/payload"),
        params=params,
        timeout=timeout,
        stream=True,
    )
    resp.raise_for_status()
    served_ref = resp.headers.get("X-Aitbc-Served-Ref")
    if served_ref and cid and served_ref != cid:
        raise ValueError(f"coordinator proxy served ref {served_ref}, expected {cid}")
    return _bounded_content(resp, cap)


def _fetch_task_payload(task_id: str, cid: str) -> bytes:
    """Local island IPFS first, coordinator proxy fallback (#2955)."""
    try:
        return _ipfs_cat(cid, timeout=_payload_local_timeout())
    except _OPS_ERRORS as local_error:
        logger.warning(
            "Task %s local IPFS fetch of %s failed (%s) — trying coordinator payload proxy",
            task_id,
            cid,
            local_error,
        )
        try:
            return _coordinator_payload_cat(task_id, cid)
        except _OPS_ERRORS as proxy_error:
            raise RuntimeError(
                f"payload {cid} unavailable: local IPFS ({local_error}); coordinator proxy ({proxy_error})"
            ) from proxy_error


def _ipfs_add(data: bytes, filename: str = "result.bin") -> str:
    resp = requests.post(
        f"{ISLAND_IPFS_API}/api/v0/add",
        files={"file": (filename, data)},
        timeout=120,
    )
    resp.raise_for_status()
    return str(resp.json().get("Hash"))


# --- Service handlers ---------------------------------------------------------
#
# Each handler receives the task request dict and returns (result_bytes,
# result_hash). Handlers raise on failure — the sweep catches and reports.


# Generation bounds (#1614): the payload itself is already capped at
# _task_max_payload_bytes(), but a ~500 MiB prompt or an unbounded
# num_predict would still pin the GPU for the whole 600 s timeout —
# miner_job_execution bounds the paid-job call the same way (#3684:
# num_predict clamp + prompt cap), so the executor mirrors it.
_OLLAMA_MAX_PROMPT_CHARS = int(os.environ.get("AGENT_EXECUTOR_OLLAMA_MAX_PROMPT_CHARS", "32000"))
_OLLAMA_MAX_NUM_PREDICT = int(os.environ.get("AGENT_EXECUTOR_OLLAMA_MAX_NUM_PREDICT", "512"))


def _ollama_model_available(model: str) -> bool:
    """True when *model* (or its ``:latest`` alias) is present in /api/tags.

    #1932 F8: the buyer picks ``model`` and ``/api/generate`` auto-pulls
    #unknown names — an arbitrary tag would pin disk/GPU on a model this
    #miner never offered. Mirrors production_miner's ``available_models``
    # check (#1788): only locally present models may run, and the check
    # itself fails closed when the tags probe errors.
    """
    try:
        resp = requests.get(f"{OLLAMA_URL}/api/tags", timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        names = {str(m.get("name") or "") for m in resp.json().get("models", []) if isinstance(m, dict)}
    except _OPS_ERRORS as e:
        raise ValueError(f"ollama model availability check failed: {e}") from e
    return model in names or f"{model}:latest" in names


def _exec_ollama(req: dict[str, Any], payload: bytes) -> bytes:
    try:
        spec = json.loads(payload.decode())
    except (ValueError, UnicodeDecodeError):
        spec = {"prompt": payload.decode(errors="replace")}
    if not isinstance(spec, dict):
        spec = {"prompt": str(spec)}
    model = str(req.get("model") or spec.get("model") or "llama3.2:3b")
    offer_model = req.get("_offer_model")
    if offer_model and model != offer_model:
        # The quote is for the offered model; a payload-supplied model must not
        # swap in a larger installed one at the cheap price (#1971).
        raise ValueError(f"model {model} does not match offered model {offer_model}")
    prompt = spec.get("prompt", "")
    if not isinstance(prompt, str):
        prompt = str(prompt)
    if len(prompt) > _OLLAMA_MAX_PROMPT_CHARS:
        raise ValueError(f"ollama prompt is {len(prompt)} chars, over the {_OLLAMA_MAX_PROMPT_CHARS} cap")
    try:
        requested = int(spec.get("num_predict") or _OLLAMA_MAX_NUM_PREDICT)
    except (TypeError, ValueError):
        requested = _OLLAMA_MAX_NUM_PREDICT
    num_predict = max(1, min(requested, _OLLAMA_MAX_NUM_PREDICT))
    # #2330: a registered ZK circuit model (e.g. linear-1) is not an Ollama
    # model — run the deterministic circuit locally instead of failing the
    # availability check. Same result shape as the job path: the field-array
    # output as JSON bytes.
    circuit = get_model(model)
    if circuit is not None:
        input_values = text_to_field_array(prompt, circuit.input_len)
        output_values = circuit.compute_output(input_values)
        return json.dumps({"model": circuit.name, "output": output_values}).encode()
    if not _ollama_model_available(model):
        raise ValueError(f"ollama model '{model}' is not available on this miner")
    resp = requests.post(
        f"{OLLAMA_URL}/api/generate",
        json={"model": model, "prompt": prompt, "stream": False, "options": {"num_predict": num_predict}},
        timeout=600,
        stream=True,
    )
    resp.raise_for_status()
    return _bounded_content(resp, _task_response_max_bytes())


def _ipfs_unpin(cid: str) -> None:
    """Best-effort pin/rm — used to reclaim a pin that breached a quota."""
    if not ipfs_pinning_sweeper._valid_cid_arg(cid):
        logger.warning("Refusing to unpin malformed CID arg %r", cid)
        return
    try:
        requests.post(f"{ISLAND_IPFS_API}/api/v0/pin/rm", params={"arg": cid}, timeout=60)
    except requests.RequestException:
        pass


# service_type → handler; the whisper/ffmpeg/ipfs entries are the re-exported
# agent_task_services implementations, "ollama" is the local _exec_ollama.
SERVICE_HANDLERS = {
    "whisper": _exec_whisper,
    "ffmpeg": _exec_ffmpeg,
    "ollama": _exec_ollama,
    "ipfs": _exec_ipfs,
}


# --- Message parsing ----------------------------------------------------------


def _parse_content(message: dict[str, Any]) -> dict[str, Any] | None:
    content = message.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    return content if isinstance(content, dict) else None


def _offer_reject_reason(
    req: dict[str, Any],
    service_type: str,
    offer: dict[str, Any],
    max_price: Decimal,
) -> str | None:
    """Offer-side rejection reason for a TaskRequest, or None when acceptable."""
    if req.get("model") and offer.get("model") and req["model"] != offer["model"]:
        return f"unsupported model {req['model']} (offer: {offer['model']})"
    if not _service_ready(service_type):
        return f"service {service_type} unavailable"
    if max_price < Decimal(str(offer["price"])):
        return f"max_price {max_price} below offer price {offer['price']}"
    return None


# Quote hygiene (#1487): entries expire after this TTL and the map is capped;
# quoted_at was stored but never enforced, so stale quotes could drive work
# days later and a request flood grew the state file without bound.
_QUOTE_TTL_SECONDS = float(os.environ.get("AGENT_QUOTE_TTL_SECONDS", "3600"))
_QUOTE_MAX_ENTRIES = int(os.environ.get("AGENT_QUOTE_MAX_ENTRIES", "500"))
# #3085: a quote bound to an escrow (accepted work, delivered result awaiting
# attestation, parked unsealed-lock accept) is retained until the escrow's
# own expiry plus this grace — the flat TTL used to prune it mid-window and
# silently drop the attestation/release state, making slow honest cycles
# structurally unpayable. The coordinator's server-side release covers the
# case where the quote is gone anyway; this keeps the fast path alive for
# the escrow's whole funding window.
_QUOTE_POST_EXPIRY_GRACE_SECONDS = float(os.environ.get("AGENT_QUOTE_POST_EXPIRY_GRACE_SECONDS", "900"))


def _quote_age_ok(entry: dict[str, Any], now: float) -> bool:
    ts = entry.get("quoted_at")
    if ts is None:
        # Legacy entry written before quoted_at existed — keep it; the entry
        # cap still bounds the map.
        return True
    try:
        quoted_at = float(ts)
    except (TypeError, ValueError):
        return False
    if now - quoted_at <= _QUOTE_TTL_SECONDS:
        return True
    # #3085: escrow-bound quotes outlive the flat TTL — retention binds to
    # the escrow's expires_at (+ grace for attest+release to land), never
    # to a fixed hour.
    expires_at = entry.get("escrow_expires_at")
    if expires_at is not None:
        try:
            if now <= float(expires_at) + _QUOTE_POST_EXPIRY_GRACE_SECONDS:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _prune_quotes(quotes: dict[str, Any]) -> dict[str, Any]:
    """Drop expired quotes, then evict the oldest beyond the entry cap."""
    now = time.time()
    live = {k: q for k, q in quotes.items() if isinstance(q, dict) and _quote_age_ok(q, now)}
    if len(live) > _QUOTE_MAX_ENTRIES:
        live = dict(sorted(live.items(), key=lambda kv: float(kv[1].get("quoted_at") or 0))[-_QUOTE_MAX_ENTRIES:])
    return live


def _escrow_reject_reason(task_id: str, provider_wallet: str, offer: dict[str, Any]) -> str | None:
    """Escrow-side rejection reason, or None when the lock pays this provider.

    Verifies the buyer's escrow exists, is locked on-chain, and pays this
    provider. Field parsing is defensive: an unparseable amount rejects the
    task (fail closed) instead of raising and aborting the whole sweep (#1488).
    """
    escrow = _task_escrow_status(task_id)
    if not escrow or escrow.get("escrow_status") != "locked":
        return "no locked escrow for task"
    if not _escrow_lock_confirmed(escrow):
        return "escrow lock not anchored on-chain (no tx_hash_lock/contract_id)"
    agent = str(escrow.get("agent") or "")
    payee = _provider_payee_address(provider_wallet)
    if payee is None:
        return "cannot verify escrow payee: no provider wallet or signing key configured"
    if agent.lower() != payee.lower():
        return f"escrow pays {agent}, not this provider"
    try:
        amount = int(escrow.get("amount") or 0)
    except (TypeError, ValueError):
        return "escrow amount unreadable"
    if amount < ait_to_units(Decimal(str(offer["price"]))):
        return "escrow amount below offer price"
    return None


def _handle_task_request(
    message: dict[str, Any],
    req: dict[str, Any],
    agent_id: str,
    provider_wallet: str,
    price_table: dict[str, dict[str, Any]],
    state: dict[str, Any],
) -> str:
    """Quote or reject a TaskRequest. Returns "quoted" or "rejected"."""
    task_id = req.get("task_id", "")
    service_type = req.get("service_type", "")
    buyer = message.get("sender", "")
    try:
        max_price = Decimal(str(req.get("max_price", "0")))
    except (ValueError, TypeError, ArithmeticError):
        max_price = Decimal(0)

    offer = price_table.get(service_type)
    if offer is None:
        _send_message(
            agent_id, buyer, "task_reject", {"task_id": task_id, "reason": f"unsupported service_type {service_type}"}
        )
        return "rejected"

    reason = _offer_reject_reason(req, service_type, offer, max_price)
    # Verify the buyer's escrow exists, is locked on-chain, and pays this provider.
    if reason is None:
        reason = _escrow_reject_reason(task_id, provider_wallet, offer)

    if reason:
        logger.info("Rejecting task %s: %s", task_id, reason)
        _send_message(agent_id, buyer, "task_reject", {"task_id": task_id, "reason": reason})
        return "rejected"

    quote = {
        "task_id": task_id,
        "price": str(offer["price"]),
        "eta": None,
        "offer_id": offer.get("offer_id") or f"{service_type}-{offer.get('model', '')}",
    }
    if _send_message(agent_id, buyer, "task_quote", quote):
        state["quotes"][task_id] = {
            "buyer": buyer,
            "price": str(offer["price"]),
            "offer_id": quote["offer_id"],
            "offer_model": offer.get("model") or "",
            "request": req,
            "quoted_at": time.time(),
        }
        # #3677: the persisted request is redacted on save — keep the live
        # copy (with shop credentials) in memory for execution.
        _LIVE_REQUESTS[task_id] = req
        logger.info("Quoted task %s (%s) at %s AIT to %s", task_id, service_type, offer["price"], buyer)
        return "quoted"
    return "rejected"


# Per-buyer pin quota (#1614): executor ipfs pins used to be never released,
# so one buyer could park unbounded objects on this node's disk. #3679 keys
# the quota on the paying wallet (escrow ``requester``) rather than the
# agent id, and every pin now carries an expiry tied to the paid duration —
# the sweep unpins lapsed pins and the usage counter is rebuilt from the
# live pin set, so held bytes (not lifetime bytes) are what count.
_IPFS_BUYER_QUOTA_ENV = "AGENT_EXECUTOR_IPFS_BUYER_QUOTA_BYTES"
_IPFS_DEFAULT_BUYER_QUOTA_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB per buyer
_IPFS_PIN_TTL_ENV = "AGENT_EXECUTOR_IPFS_PIN_TTL_SECONDS"
_IPFS_DEFAULT_PIN_TTL_SECONDS = 7 * 24 * 3600
_IPFS_PIN_TTL_MIN_SECONDS = 3600
_IPFS_PIN_TTL_MAX_SECONDS = 30 * 24 * 3600


def _ipfs_buyer_quota_bytes() -> int:
    try:
        return max(1, int(os.environ.get(_IPFS_BUYER_QUOTA_ENV, _IPFS_DEFAULT_BUYER_QUOTA_BYTES)))
    except ValueError:
        return _IPFS_DEFAULT_BUYER_QUOTA_BYTES


def _ipfs_pin_ttl_seconds(escrow: dict[str, Any] | None, price: Any) -> float:
    """Pin lifetime = the paid hosting duration.

    The ipfs offer is priced ``per_day``: ``escrow.amount`` (units) divided by
    the quoted daily price (AIT → units) is the number of days the buyer
    paid for. Clamped to [1h, 30d] so a dust payment still gets a usable pin
    and a fat one cannot park storage forever. Uncomputable → env default.
    """
    try:
        amount = int((escrow or {}).get("amount") or 0)
        daily_units = ait_to_units(Decimal(str(price)))
        if amount > 0 and daily_units > 0:
            days = amount / daily_units
            return float(min(_IPFS_PIN_TTL_MAX_SECONDS, max(_IPFS_PIN_TTL_MIN_SECONDS, days * 86400)))
    except (TypeError, ValueError, ArithmeticError):
        pass
    try:
        return float(os.environ.get(_IPFS_PIN_TTL_ENV, _IPFS_DEFAULT_PIN_TTL_SECONDS))
    except ValueError:
        return float(_IPFS_DEFAULT_PIN_TTL_SECONDS)


def _account_ipfs_pin(
    state: dict[str, Any],
    buyer: str,
    req: dict[str, Any],
    result_bytes: bytes,
    ttl_seconds: float | None = None,
    task_id: str = "",
) -> None:
    """Charge a successful ipfs pin against the buyer's held-bytes quota.

    ``buyer`` is the paying wallet (escrow ``requester``), not the agent id.
    ``_exec_ipfs`` reports the measured object size in its result JSON. Over
    quota → reclaim the pin and raise; the caller's except path fails the task
    so disk is never left committed beyond the cap (#1614). An unknown size
    (stat failed) is charged as the per-object cap — worst case, since an
    unmeasurable pin cannot be quota-accounted (#2907). The pin is recorded
    in ``state["ipfs_pins"]`` with an expiry; ``_sweep_ipfs_pin_expiries``
    unpins it when the paid duration lapses (#3679).
    """
    try:
        info = json.loads(result_bytes)
        raw_size = info.get("size")
        size = _task_max_payload_bytes() if raw_size is None else int(raw_size or 0)
    except (ValueError, TypeError, AttributeError):
        size = _task_max_payload_bytes()
    cid = str(req.get("payload_ref") or "")
    usage = state.setdefault("ipfs_usage", {})
    pins = state.setdefault("ipfs_pins", {})
    used = int(usage.get(buyer, 0) or 0)
    # Re-pinning a CID the same wallet already holds must not double-charge:
    # the object occupies the disk once.
    prior = pins.get(cid)
    if prior and str(prior.get("buyer") or "") == buyer:
        used = max(0, used - int(prior.get("size") or 0))
    quota = _ipfs_buyer_quota_bytes()
    if size and used + size > quota:
        _ipfs_unpin(cid)
        raise ValueError(f"buyer {buyer} ipfs pin quota exceeded: {used}+{size} > {quota} bytes")
    if size:
        usage[buyer] = used + size
    if cid:
        pins[cid] = {
            "buyer": buyer,
            "size": size,
            "expires_at": time.time() + (ttl_seconds if ttl_seconds is not None else _ipfs_pin_ttl_seconds(None, None)),
            "task_id": task_id,
        }


def _sweep_ipfs_pin_expiries(state: dict[str, Any]) -> int:
    """Unpin executor ipfs pins whose paid duration has lapsed (#3679).

    Returns the number of pins reclaimed. ``ipfs_usage`` is then rebuilt
    from the surviving pin set so held bytes — not lifetime bytes — is what
    the quota enforces.
    """
    pins = state.get("ipfs_pins")
    if not pins:
        return 0
    now = time.time()
    reclaimed = 0
    for cid, pin in list(pins.items()):
        try:
            expires_at = float(pin.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires_at = 0.0
        if expires_at > now:
            continue
        _ipfs_unpin(cid)
        del pins[cid]
        reclaimed += 1
        logger.info(
            "ipfs pin %s expired for buyer %s (%s bytes) — unpinned",
            cid[:18],
            pin.get("buyer"),
            pin.get("size"),
        )
    if reclaimed:
        usage: dict[str, int] = {}
        for pin in pins.values():
            buyer = str(pin.get("buyer") or "")
            size = int(pin.get("size") or 0)
            if buyer and size:
                usage[buyer] = usage.get(buyer, 0) + size
        state["ipfs_usage"] = usage
    return reclaimed


def _escrow_expires_at(escrow: dict[str, Any]) -> float | None:
    """Parse the escrow's ``expires_at`` (epoch seconds); None when unreadable."""
    raw = escrow.get("expires_at")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _escrow_accept_gate(task_id: str, escrow: dict[str, Any] | None, provider_wallet: str) -> str:
    """Classify an escrow for work start: ``"ready"``, ``"waiting"`` or ``"dead"``.

    #3080 (HIGH-3/HIGH-4): two theft windows closed here.

    * ``waiting`` — the lock is anchored but not yet *sealed* on-chain
      (``lock_sealed`` is not True: mempool-visible only, probe failed, or an
      older coordinator that does not report the field). A buyer can
      replace-by-fee evict an unsealed lock and keep the result unpaid, so
      work must not start. The caller parks the quote and retries — a seal
      typically lands within a block interval.
    * ``dead`` — no locked/anchored escrow, wrong payee, unreadable or
      already-past ``expires_at``. An expired escrow is refunded by the
      sweeper; starting work on it is guaranteed unpaid.

    ``"ready"`` requires every check to pass.
    """
    if not escrow or escrow.get("escrow_status") != "locked":
        logger.warning("Task %s accepted but escrow is not locked (%s)", task_id, escrow)
        return "dead"
    if not _escrow_lock_confirmed(escrow):
        logger.warning(
            "Task %s accepted but the lock has no on-chain anchor (tx_hash_lock/contract_id empty: %s)",
            task_id,
            escrow,
        )
        return "dead"
    payee = _provider_payee_address(provider_wallet)
    if payee is None or str(escrow.get("agent") or "").lower() != payee.lower():
        logger.warning("Task %s escrow agent %s != our wallet %r", task_id, escrow.get("agent"), payee)
        return "dead"
    # HIGH-3: mempool admission is not funding — only a sealed lock is.
    # ``lock_sealed`` absent (older coordinator) reads as not-proven → waiting.
    if escrow.get("lock_sealed") is not True:
        logger.info("Task %s escrow lock not sealed yet (lock_sealed=%r) — deferring work", task_id, escrow.get("lock_sealed"))
        return "waiting"
    # HIGH-4: never start work the timeout sweep can refund mid-flight.
    expires_at = _escrow_expires_at(escrow)
    if expires_at is None:
        logger.warning("Task %s escrow has no readable expires_at (%r) — refusing work", task_id, escrow.get("expires_at"))
        return "dead"
    if expires_at <= time.time():
        logger.warning("Task %s escrow expired at %s — refusing work", task_id, expires_at)
        return "dead"
    return "ready"


def _escrow_allows_task(task_id: str, escrow: dict[str, Any] | None, provider_wallet: str) -> bool:
    """Escrow gate for task_accept: locked, sealed on-chain, unexpired, paid to us."""
    return _escrow_accept_gate(task_id, escrow, provider_wallet) == "ready"


def _retry_escrow_release(
    task_id: str,
    buyer: str,
    agent_id: str,
    provider_wallet: str,
    quote: dict[str, Any],
    prior: dict[str, Any],
    state: dict[str, Any],
) -> str:
    """#2908 replay path: re-send the stored result and retry only the
    escrow release — the paid work already ran, so the handler must not
    re-execute (it would double-count ipfs quota)."""
    _send_message(
        agent_id,
        buyer,
        "task_result",
        {
            "task_id": task_id,
            "status": "success",
            "result_ref": prior["result_ref"],
            "result_hash": prior["result_hash"],
        },
    )
    if _release_blocked(quote):
        # #3080: on-chain escrow still awaits the buyer's task_attest — the
        # release cannot succeed until job_tx_hash arrives. Keep the quote.
        logger.info("Task %s release retry deferred — awaiting buyer attestation", task_id)
        return "executed"
    _attempt_release(task_id, buyer, agent_id, provider_wallet, quote, state)
    return "executed"


def _release_blocked(quote: dict[str, Any]) -> bool:
    """True while an on-chain escrow still lacks the buyer's attestation (#3080)."""
    return bool(quote.get("needs_attestation")) and not (quote.get("attestation") or {}).get("job_tx_hash")


def _attempt_release(
    task_id: str,
    buyer: str,
    agent_id: str,
    provider_wallet: str,
    quote: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Call ``/complete`` for a quote with a stored result; settle on success.

    Forwards the buyer's ``job_tx_hash`` attestation when one was recorded —
    the coordinator requires it for on-chain escrows and the chain verifies
    it binds a sealed buyer-signed ``software_job`` record to this escrow.
    Returns True when the release was accepted; the quote is popped either
    way only on success — a failure retains it for the sweep retry.
    """
    prior = quote.get("result") or {}
    attestation = quote.get("attestation") or {}
    complete = _complete_task(
        task_id,
        provider_wallet,
        amount_units=prior.get("amount_units"),
        result_ref=prior.get("result_ref"),
        job_tx_hash=attestation.get("job_tx_hash"),
        result_hash=prior.get("result_hash"),
    )
    if not complete:
        logger.error("Task %s escrow release call failed — quote retained for retry", task_id)
        return False
    tx_hash = complete.get("tx_hash_release")
    _send_message(agent_id, buyer, "task_paid", {"task_id": task_id, "tx_hash": tx_hash})
    state["quotes"].pop(task_id, None)
    logger.info("Task %s escrow released (tx=%s)", task_id, tx_hash)
    return True


def _handle_task_accept(
    message: dict[str, Any],
    acc: dict[str, Any],
    agent_id: str,
    provider_wallet: str,
    state: dict[str, Any],
) -> str | None:
    """Execute an accepted task end-to-end. Returns "executed" or "failed"."""
    task_id = acc.get("task_id", "")
    buyer = message.get("sender", "")
    quote = state["quotes"].get(task_id)
    if not quote:
        logger.warning("TaskAccept for unknown/unquoted task %s — ignored", task_id)
        return None

    # The accept must come from the buyer we quoted — anyone else posting a
    # task_accept for a known task_id would otherwise trigger the paid work and
    # receive the result at *their* agent id (result theft, #1614).
    quoted_buyer = str(quote.get("buyer") or "")
    if quoted_buyer and str(buyer).strip() != quoted_buyer:
        logger.warning(
            "TaskAccept for %s from %s does not match quoting buyer %s — ignoring",
            task_id,
            buyer,
            quoted_buyer,
        )
        return None

    escrow = _task_escrow_status(task_id)
    gate = _escrow_accept_gate(task_id, escrow, provider_wallet)
    if gate == "waiting":
        # #3080 HIGH-3: the lock is mempool-visible but not sealed — park the
        # quote; _retry_waiting_accepts re-checks each sweep until it seals
        # (or the escrow dies). Starting now would let a buyer RBF-evict the
        # lock and keep the result unpaid.
        quote["await_ready"] = True
        logger.info("Task %s escrow not ready (unsealed lock) — deferring work to next sweep", task_id)
        return None
    if gate == "dead":
        if _escrow_expired(escrow):
            # #3080 HIGH-4: the sweeper refunds expired locks — the quote is
            # dead weight; tell the buyer instead of silently dropping it.
            state["quotes"].pop(task_id, None)
            _send_message(agent_id, buyer, "task_reject", {"task_id": task_id, "reason": "escrow expired"})
        return None
    quote.pop("await_ready", None)
    return _run_accepted_task(task_id, buyer, agent_id, provider_wallet, quote, state, escrow)


def _escrow_expired(escrow: dict[str, Any] | None) -> bool:
    """True when the escrow's expires_at is past (or the escrow is gone)."""
    if not escrow:
        return False
    expires_at = _escrow_expires_at(escrow)
    return expires_at is not None and expires_at <= time.time()


def _run_accepted_task(
    task_id: str,
    buyer: str,
    agent_id: str,
    provider_wallet: str,
    quote: dict[str, Any],
    state: dict[str, Any],
    escrow: dict[str, Any] | None,
) -> str:
    """Execute (or replay) an accepted task whose escrow gate passed."""
    # #3085: bind the quote's retention to the escrow's own expiry — the
    # attestation/release window is the escrow's funding window, not the
    # flat quote TTL.
    if escrow:
        quote["escrow_expires_at"] = _escrow_expires_at(escrow)
    # #3677: prefer the in-memory request — the persisted copy is redacted
    # of shop credentials; a quote loaded from disk after a restart has no
    # live entry and fails shop-gated calls closed.
    req = _LIVE_REQUESTS[task_id] if task_id in _LIVE_REQUESTS else quote["request"]
    service_type = req.get("service_type", "")
    handler = SERVICE_HANDLERS.get(service_type)

    # #2908: a prior pass may have executed, sent the result, and failed only
    # the escrow release — the quote is retained for exactly this retry.
    # Re-running the handler would redo paid work (and double-count ipfs
    # quota), so replay the stored result and retry just the release.
    prior = quote.get("result")
    if isinstance(prior, dict) and prior.get("result_ref"):
        return _retry_escrow_release(task_id, buyer, agent_id, provider_wallet, quote, prior, state)

    try:
        payload = b"" if service_type == "ipfs" else _fetch_task_payload(task_id, req["payload_ref"])
        handler_req = {**req, "_offer_model": quote.get("offer_model") or ""}
        result_bytes = handler(handler_req, payload) if handler else b"{}"
        result_hash = hashlib.sha256(result_bytes).hexdigest()
        result_ref = _ipfs_add(result_bytes, filename=f"{task_id}.json")
        if service_type == "ipfs":
            # Charge the pin against the paying wallet's held-bytes quota
            # (escrow requester, not the agent id) and record its expiry —
            # the paid duration derived from escrow amount ÷ daily price
            # (#3679). Over quota reclaims the pin and fails the task (#1614).
            escrow_wallet = str((escrow or {}).get("requester") or buyer)
            _account_ipfs_pin(
                state,
                escrow_wallet,
                req,
                result_bytes,
                ttl_seconds=_ipfs_pin_ttl_seconds(escrow, quote.get("price")),
                task_id=task_id,
            )
    except _OPS_ERRORS as e:
        logger.error("Task %s execution failed: %s", task_id, e)
        _send_message(
            agent_id,
            buyer,
            "task_result",
            {"task_id": task_id, "status": "failed", "result_ref": None, "result_hash": None, "error": str(e)[:300]},
        )
        _fail_task(task_id, provider_wallet, reason=str(e)[:200])
        # Terminal failure: the quote is dead weight — a redelivery would
        # only re-execute a task the coordinator already heard failed (#2908).
        state["quotes"].pop(task_id, None)
        return "failed"

    return _deliver_and_release(task_id, buyer, agent_id, provider_wallet, quote, result_ref, result_hash, state, escrow)


def _handle_task_attest(
    message: dict[str, Any],
    content: dict[str, Any],
    agent_id: str,
    provider_wallet: str,
    state: dict[str, Any],
) -> str | None:
    """Record the buyer's attestation and release the escrow (#3080).

    The buyer posts a buyer-signed ``software_job`` completion record on-chain
    after reviewing the result, then sends ``task_attest`` with its hash. The
    provider forwards it as ``job_tx_hash`` on ``/complete`` — the chain
    verifies the record is sealed, buyer-signed, and bound to this escrow's
    job/buyer/provider before any funds move.
    """
    task_id = str(content.get("task_id") or "")
    quote = state["quotes"].get(task_id)
    if not quote:
        # #3085: a pruned quote no longer strands the release — the
        # coordinator's attestation sweep discovers the sealed
        # software_job record on-chain and settles the escrow itself.
        logger.info(
            "TaskAttest for unknown/unquoted task %s — ignored (coordinator attestation sweep covers release)", task_id
        )
        return None
    buyer = str(message.get("sender") or "")
    quoted_buyer = str(quote.get("buyer") or "")
    if quoted_buyer and buyer.strip() != quoted_buyer:
        logger.warning("TaskAttest for %s from %s does not match quoting buyer %s — ignoring", task_id, buyer, quoted_buyer)
        return None
    prior = quote.get("result")
    if not (isinstance(prior, dict) and prior.get("result_ref")):
        # No delivered result to attest — a buyer cannot honestly attest
        # work it has not seen; ignore rather than poison the quote.
        logger.warning("TaskAttest for %s arrived before any result was delivered — ignored", task_id)
        return None
    job_tx_hash = content.get("job_tx_hash")
    if not isinstance(job_tx_hash, str) or not job_tx_hash:
        logger.warning("TaskAttest for %s carried no job_tx_hash — ignored", task_id)
        return None
    attestation: dict[str, Any] = {"job_tx_hash": job_tx_hash}
    attested_result_hash = content.get("result_hash")
    if attested_result_hash:
        attestation["result_hash"] = str(attested_result_hash)
    quote["attestation"] = attestation
    logger.info("Task %s buyer attestation recorded (job_tx_hash=%s) — releasing escrow", task_id, job_tx_hash[:18])
    _attempt_release(task_id, buyer, agent_id, provider_wallet, quote, state)
    return "executed"


def _retry_waiting_accepts(state: dict[str, Any], provider_wallet: str) -> None:
    """Re-check escrows for quotes parked on an unsealed lock (#3080 HIGH-3).

    A ``task_accept`` that arrived while the lock was still mempool-visible
    sets ``await_ready``; each sweep re-reads the escrow and runs the task
    once the lock is proven sealed (or drops the quote when it expired).
    """
    agent_id = AGENT_EXECUTOR_ID
    for task_id, q in list(state["quotes"].items()):
        if not q.get("await_ready"):
            continue
        escrow = _task_escrow_status(task_id)
        gate = _escrow_accept_gate(task_id, escrow, provider_wallet)
        if gate == "waiting":
            continue
        buyer = str(q.get("buyer") or "")
        if gate == "dead":
            if _escrow_expired(escrow):
                state["quotes"].pop(task_id, None)
                _send_message(agent_id, buyer, "task_reject", {"task_id": task_id, "reason": "escrow expired"})
            else:
                q.pop("await_ready", None)
            continue
        q.pop("await_ready", None)
        logger.info("Task %s escrow now ready — executing deferred accept", task_id)
        try:
            _run_accepted_task(task_id, buyer, agent_id, provider_wallet, q, state, escrow)
        except _OPS_ERRORS as e:
            logger.error("Deferred accept for %s failed: %s", task_id, e)


def _retry_pending_releases(state: dict[str, Any], provider_wallet: str, stats: dict[str, int]) -> None:
    """Retry escrow releases for finished work awaiting attestation or a failed call (#3080/#2908).

    Covers two retained-quote shapes: ``needs_attestation`` quotes whose
    ``task_attest`` already arrived but whose ``/complete`` call failed
    (e.g. the attestation tx was not sealed yet — the coordinator answers
    409 and the next sweep retries), and bookkeeping-only quotes whose
    release call failed outright.
    """
    agent_id = AGENT_EXECUTOR_ID
    for task_id, q in list(state["quotes"].items()):
        prior = q.get("result")
        if not (isinstance(prior, dict) and prior.get("result_ref")):
            continue
        if _release_blocked(q):
            continue
        buyer = str(q.get("buyer") or "")
        if _attempt_release(task_id, buyer, agent_id, provider_wallet, q, state):
            stats["released"] += 1


def _deliver_and_release(
    task_id: str,
    buyer: str,
    agent_id: str,
    provider_wallet: str,
    quote: dict[str, Any],
    result_ref: str,
    result_hash: str,
    state: dict[str, Any],
    escrow: dict[str, Any] | None = None,
) -> str:
    """Send the task_result, then release — now or after buyer attestation.

    #3080 (CRIT-1): an escrow with an on-chain lock cannot be released on
    the provider's signature alone. The result is delivered first; the
    buyer reviews it, posts its signed ``software_job`` record, and sends
    ``task_attest`` — only then does ``/complete`` carry ``job_tx_hash``.
    Bookkeeping-only escrows (no ``tx_hash_lock``) hold no funds and keep
    the immediate provider-signed release.
    """
    _send_message(
        agent_id,
        buyer,
        "task_result",
        {"task_id": task_id, "status": "success", "result_ref": result_ref, "result_hash": result_hash},
    )
    # Bill the quoted price, not the whole lock — the chain refunds the rest.
    quote_units = None
    try:
        quote_units = ait_to_units(Decimal(str(quote["price"])))
    except (ValueError, TypeError, ArithmeticError) as exc:
        logger.debug("quoted price not unit-convertible for %s: %s", task_id, exc)
    quote["result"] = {
        "result_ref": result_ref,
        "result_hash": result_hash,
        "amount_units": quote_units,
    }
    needs_attestation = bool((escrow or {}).get("tx_hash_lock"))
    if needs_attestation:
        quote["needs_attestation"] = True
        logger.info(
            "Task %s executed (result %s) — escrow release deferred until the buyer attests",
            task_id,
            result_ref,
        )
        return "executed"
    if _attempt_release(task_id, buyer, agent_id, provider_wallet, quote, state):
        logger.info("Task %s complete — escrow released, result at %s", task_id, result_ref)
    else:
        # #2908: keep the quote — work is done and the result was sent, but
        # the buyer's escrow is still locked. A redelivered task_accept or
        # the sweep retry replays the stored result and retries only the
        # release; #3085 binds quote retention to the escrow's expiry (+
        # grace), and the coordinator's attestation sweep is the backstop
        # when this map loses the quote anyway.
        logger.error("Task %s executed (result %s) but escrow release call failed — quote retained", task_id, result_ref)
    return "executed"


def _handle_task_reject(
    message: dict[str, Any],
    content: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Drop a quote on the quoting buyer's ``task_reject`` (#3676).

    A third party who reads ``task_id`` off the public escrow lock could
    otherwise reject our quote — the buyer's paid ``task_accept`` would be
    ignored (escrow locked until expiry) or a finished task's release quote
    dropped. Same sender binding as ``task_accept``/``task_attest``.
    """
    task_id = str(content.get("task_id") or "")
    quote = state["quotes"].get(task_id)
    if quote is None:
        return
    buyer = str(message.get("sender") or "")
    quoted_buyer = str(quote.get("buyer") or "")
    if quoted_buyer and buyer.strip() != quoted_buyer:
        logger.warning(
            "TaskReject for %s from %s does not match quoting buyer %s — quote kept",
            task_id,
            buyer,
            quoted_buyer,
        )
        return
    state["quotes"].pop(task_id, None)


def _process_inbox_message(
    message: dict[str, Any],
    done: list[str],
    provider_wallet: str,
    price_table: dict[str, dict[str, Any]],
    state: dict[str, Any],
    stats: dict[str, int],
) -> None:
    """Handle one unread inbox envelope: dedup, signature gate, dispatch."""
    msg_id = str(message.get("message_id") or message.get("id") or "")
    if not msg_id or msg_id in done:
        return
    # Inbound envelope verification (advisory): the coordinator stamps
    # ``signature_status`` on stored records — a definitively invalid
    # signature means a spoofed/tampered sender; drop it. ``verified`` and
    # absent (unsigned / pre-Phase-A traffic) are processed as before.
    if message.get("signature_status") == "invalid":
        logger.warning("Dropping inbox message %s: signature_status=invalid", msg_id)
        _drop_inbox_message(msg_id, done)
        return
    message_type = message.get("message_type", "")
    content = _parse_content(message)
    if content is None:
        _drop_inbox_message(msg_id, done)
        return

    # #3683: a task-scoped envelope without a usable task_id can never be
    # handled — dispatch raises a deterministic TypeError (e.g. an unhashable
    # list task_id) on every sweep and the message stays unread until its
    # 7-day TTL, eventually filling the executor's only inbox page. Drop it
    # as read immediately; the sender's task simply goes unanswered.
    if not _task_id_usable(message_type, content):
        logger.warning(
            "Dropping inbox message %s (%s): task_id missing or not a non-empty string",
            msg_id,
            message_type,
        )
        _drop_inbox_message(msg_id, done)
        return

    outcome = None
    try:
        # One malformed envelope must not abort the sweep — transient
        # failures leave the message unread for the next pass (#1488) while
        # permanent ones are dropped (#3683).
        outcome = _dispatch_inbox_message(message_type, message, content, provider_wallet, price_table, state)
    except _OPS_ERRORS as e:
        if _inbox_failure_is_fatal(state, msg_id, e):
            # Deterministic data-shape failure, or transient failures that
            # never cleared — retrying cannot help, so mark the message
            # read instead of letting it poison the inbox page (#3683).
            logger.error("Dropping poison inbox message %s (%s): %s", msg_id, message_type, e)
            _drop_inbox_message(msg_id, done)
        else:
            logger.error("Inbox message %s (%s) handling failed (will retry): %s", msg_id, message_type, e)
        return
    if outcome in stats:
        stats[outcome] += 1
    _drop_inbox_message(msg_id, done)


def sweep_once(provider_wallet: str, price_table: dict[str, dict[str, Any]] | None = None) -> dict[str, int]:
    """One executor pass: register, poll inbox, handle pending messages.

    ``price_table`` maps ``service_type`` → offer dict with at least ``price``
    and ``model`` keys (production_miner passes its DEFAULT_SOFTWARE_OFFERS
    keyed by service type).
    """
    stats = {"quoted": 0, "rejected": 0, "executed": 0, "failed": 0, "released": 0}
    if price_table is None:
        price_table = {}
    state = _load_state()
    state["quotes"] = _prune_quotes(state.get("quotes", {}))
    _sweep_ipfs_pin_expiries(state)
    done: list[str] = state["done"]

    if not _register_agent(AGENT_EXECUTOR_ID, provider_wallet, list(price_table.keys() or SERVICE_HANDLERS.keys())):
        logger.warning("Agent registration failed — continuing anyway")

    for message in _fetch_inbox(AGENT_EXECUTOR_ID):
        _process_inbox_message(message, done, provider_wallet, price_table, state, stats)

    # #3080: parked accepts (unsealed lock) and finished work awaiting
    # attestation/release retry here — the inbox only carries new messages.
    _retry_waiting_accepts(state, provider_wallet)
    _retry_pending_releases(state, provider_wallet, stats)

    # #3683: bound the failure ledger before persisting — entries for
    # read/dropped messages are dead weight, and the map itself must not
    # grow without bound.
    fails = state.get("inbox_fails")
    if isinstance(fails, dict):
        done_set = set(done)
        live_fails = {k: v for k, v in fails.items() if k not in done_set}
        state["inbox_fails"] = dict(list(live_fails.items())[-_INBOX_FAILS_MAX_ENTRIES:])

    _save_state(state)
    # #3677: drop live requests for quotes that are gone — the map must not
    # grow past the live quote set or retain secrets for dead tasks.
    for task_id in list(_LIVE_REQUESTS):
        if task_id not in state.get("quotes", {}):
            _LIVE_REQUESTS.pop(task_id, None)
    return stats
