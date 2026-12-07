"""Coin-request execution-claim recovery scan, shared by hub and CLI (#4389).

A ``claiming:<ts>[:nonce=N]`` marker in ``CoinRequest.transaction_hash``
means an execute attempt was claimed — and, once ``:nonce=N`` is folded
in, signed — but never settled to a real transaction hash: a crash or an
ambiguous submit. Whether re-arming the request is safe depends on
whether that signed attempt reached the chain, and both the
agent-coordinator ``/execute`` replay path and ``aitbc coin-requests
reopen`` must answer it the same way. The scan helpers live here, in the
shared package, so the two callers cannot drift — the CLI previously
skipped the check entirely and could re-arm a request whose payment was
already sealed or sitting in the mempool.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError

logger = get_logger(__name__)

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

# Expected failure surface for the best-effort scan below: transport,
# filesystem/OS, data-shape decode and lazy-import errors. AITBCError
# covers the network client's NetworkError; genuine BaseExceptions still
# propagate.
_OPS_ERRORS = (
    AITBCError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ImportError,
    RuntimeError,
)


def claim_nonce(claim: str) -> int | None:
    """Parse ``:nonce=N`` from a nonce-marked claim.

    Claims written before #3408 may still carry a ``:tx=`` suffix — it is
    ignored: the hash was computed on the pre-normalisation body and could
    never match a node tx hash, so recovery always ran on the nonce leg.
    """
    for part in claim.split(":"):
        if part.startswith("nonce="):
            try:
                return int(part[6:])
            except ValueError:
                return None
    return None


def claim_age_seconds(claim: str) -> float | None:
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


def entry_is_our_payout(entry: dict, body: dict, amount: int) -> bool:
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
    # #3405: /rpc/transactions history rows carry ``status``/``block_height``;
    # a proposer-rejected tx has status='rejected' and block_height NULL —
    # it consumed the nonce slot but never paid out, so adopting it would
    # finalize the request as paid while the recipient got nothing. Only a
    # sealed (block_height set), non-rejected history row may match.
    # Mempool entries carry neither field and pass through untouched.
    if "status" in entry or "block_height" in entry:
        if entry.get("block_height") is None or str(entry.get("status") or "").lower() == "rejected":
            return False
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
    entries, nonce: int, genesis: str, recipient: str, request_id: str, amount: int, compute: bool
) -> str | None:
    """Match one mempool/sealed entry to a claimed attempt. Returns the found
    tx hash, "keep" when the match cannot be hashed (the claim must stay),
    or None when nothing matched.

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
        if (
            body.get("nonce") == nonce
            and _canon(sender) == _canon(genesis)
            and _canon(target) == _canon(recipient)
            and entry_is_our_payout(entry, body, amount)
        ):
            # A nonce-leg match with no recoverable hash is still a live
            # payout — "keep" so the claim survives and the retry 409s
            # instead of releasing into a second payment (#3400).
            return entry_hash if entry_hash else "keep"
    return None


# #4426: the mempool listing is fee-sorted top-N capped at 500 — a full
# window is "cannot tell", never "absent".
_MEMPOOL_SCAN_LIMIT = 500

# #4467: the sealed listing is newest-first, node-clamped (500 max) — the
# old unbounded read took the default newest-100 page as the whole
# sender+recipient history, so 100 newer faucet payouts to the same
# recipient pushed the claimed payout out of the window and the scan
# reported "absent" -> claim released -> paid twice. Page with the
# ``before_id`` cursor (same scheme as cli tx_history.scan_transactions_
# for_payload_id): a short/empty page proves the history is exhausted, a
# capped scan is "keep", never absence.
_SEALED_SCAN_PAGE_SIZE = 500
_SEALED_SCAN_MAX_PAGES = 20  # 10 000 rows per sender+recipient pair


def _sealed_rows(payload: Any) -> list[dict] | None:
    """Normalise a ``/rpc/transactions`` body: bare list or
    ``{"transactions": [...]}`` (#2241). ``None`` when the body is neither —
    an unparseable page cannot prove absence."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        rows = payload.get("transactions")
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return None


def _scan_sealed_history(
    client: Any,
    genesis: str,
    recipient: str,
    nonce: int,
    amount: int,
    request_id: str,
) -> str | None:
    """Page the sealed sender+recipient history newest->oldest.

    Returns the found tx hash, ``"keep"`` when absence cannot be proven
    (unparseable page, full page without a cursor, or the page cap), or
    None only when a short/empty page proves the history is exhausted.
    """
    before_id: int | None = None
    for _ in range(_SEALED_SCAN_MAX_PAGES):
        params: dict[str, Any] = {
            "sender": genesis,
            "recipient": recipient,
            "limit": _SEALED_SCAN_PAGE_SIZE,
        }
        if before_id is not None:
            params["before_id"] = before_id
        rows = _sealed_rows(client.get_json("/rpc/transactions", params=params))
        if rows is None:
            return "keep"
        found = _scan_entries(rows, nonce, genesis, recipient, request_id, amount, compute=False)
        if found is not None:
            return found
        if len(rows) < _SEALED_SCAN_PAGE_SIZE:
            return None
        ids = [tid for r in rows if isinstance((tid := r.get("transaction_id")), int)]
        if not ids:
            return "keep"
        before_id = min(ids)
    return "keep"


def scan_claimed_attempt_on_chain(
    request_id: str,
    nonce: int,
    amount: int,
    recipient: str,
    *,
    rpc_url: str | None = None,
    tx_service: Any | None = None,
) -> str | None:
    """Chain-side half of claim recovery (#3400, shared for #4389).

    Returns the found tx hash, the literal ``"keep"`` when the claim must
    survive regardless of age (foreign match, unhashable entry, unreachable
    node, or no sender configured to match against), or None when the
    chain definitively shows nothing.

    ``rpc_url`` overrides the service's configured RPC — the CLI's
    ``--rpc-url``. ``tx_service`` supplies the payout sender and default
    RPC; callers that have their own signer context (the coordinator,
    whose tests substitute a fake) pass it in. The default is
    ``FaucetTransactionService``: every ``claiming:`` marker was written by
    a hub payout from the FAUCET_* account (#3406), so scanning as any
    other sender would report "absent" for a payment that happened.
    """
    try:
        if tx_service is None:
            from aitbc.crypto import FaucetTransactionService

            tx_service = FaucetTransactionService()
        from aitbc.network import AITBCHTTPClient

        genesis = getattr(tx_service, "genesis_address", None) or ""
        if not genesis:
            # Without the payout address the nonce leg can never match —
            # report "keep" (unknown) rather than "absent", which would
            # invite a second payment (#4389).
            logger.warning(
                "Claim scan for %s: no payout address configured; treating the claim as unverifiable",
                request_id,
            )
            return "keep"
        client = AITBCHTTPClient(base_url=rpc_url or tx_service.rpc_url, timeout=15)
        found = None
        # #4426: scope the listing to the payout sender BEFORE the limit
        # slice (#4216) — the fee-desc top-N could push a low-fee faucet
        # payout past the cut and the scan would read "absent". Older nodes
        # ignore ``sender``; the full-window check below covers that case.
        mempool_resp = client.get_json("/rpc/mempool", params={"limit": _MEMPOOL_SCAN_LIMIT, "sender": genesis})
        pending = mempool_resp.get("transactions", []) if isinstance(mempool_resp, dict) else []
        found = _scan_entries(pending, nonce, genesis, recipient, request_id, amount, compute=True)
        if found == "keep":
            return "keep"
        if found is None and len(pending) >= _MEMPOOL_SCAN_LIMIT:
            # A window this full cannot prove absence — the matching entry
            # may sit past the fee-sorted cut (or an old node ignored
            # sender= and returned the global top-N). "keep" so the claim
            # survives for reconcile instead of releasing into a second
            # payment (#4426).
            return "keep"
        if found is None:
            found = _scan_sealed_history(client, genesis, recipient, nonce, amount, request_id)
        return found
    except _OPS_ERRORS:
        logger.exception("Chain check for claimed attempt on %s failed; keeping the claim", request_id)
        return "keep"
