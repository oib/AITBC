"""Shared escrow helpers: auth, settlement keys, nonce floors, and finder lookups for the escrow RPC split (#1867 pure-move).

Import ``aitbc_chain.rpc.escrow_routes`` first (it wires these
modules into the ``escrow_routes`` facade); this module is not meant to be
imported directly. All facade-owned names are reached via ``_er.`` so
monkeypatching ``escrow_routes.<name>`` stays visible."""

from __future__ import annotations

from . import escrow_routes as _er

from aitbc.utils.tx_status import tx_sealed_for_money

# Chain-probe failure surface lives on the facade as _er._HTTP_PROBE_ERRORS
# (#1860): httpx transport/protocol errors, socket errors, and JSON decode /
# response-shape builtins.


def _chain_id() -> str:
    """This node's chain id, resolved lazily per call.

    Resolved per call rather than at import so a misconfigured process fails at
    the request site (503 via the ChainIdNotConfigured handler), not at module
    load, and so tests can set the id after import.
    """
    return _er.resolve_chain_id()


def _energy_operator_address() -> str:
    """Return the operator address that must have signed protected energy quotes.

    Read per call rather than pinned at import so the gate follows a config
    change on restart-free reloads and so tests can set it. Empty means the
    protected-create gate refuses with 503 (#4380): an unattributed quote
    must never fund an escrow, so the check can no longer be skipped.
    The same variable configures the coordinator's
    ``settings.energy_operator_address``, so setting it turns both gates on
    together.
    """
    return _er.os.getenv("ENERGY_OPERATOR_ADDRESS", "").strip()


def _energy_max_rate_age_seconds() -> int:
    """Return the freshness window applied to a protected quote's rate.

    Read per call rather than pinned at import, same pattern as
    ``_energy_operator_address``. The variable name matches the
    coordinator's ``settings.energy_max_rate_age_seconds`` so one operator
    setting aligns the issuance, funding, and node gates. Unset,
    non-integer, or non-positive values fall back to the shared
    ``DEFAULT_MAX_RATE_AGE_SECONDS`` (86400s) — the operator policy the
    coordinator already runs on hub.
    """
    try:
        value = int(_er.os.getenv("ENERGY_MAX_RATE_AGE_SECONDS", ""))
    except ValueError:
        return _er._FALLBACK_MAX_RATE_AGE_SECONDS
    return value if value > 0 else _er._FALLBACK_MAX_RATE_AGE_SECONDS


def _settled_leg_ait(stored_units: int | None, settled_at: _er.Any, locked_units: int) -> str:
    """Return one settled leg of an escrow as AIT.

    ``released_amount``/``refunded_amount`` are NULL on rows written before metered
    settlement and on rows rebuilt by a node that did not serve the release. Both
    are healed from the chain by ``backfill_settlement_legs`` on the way in, so
    this is the last resort for an escrow whose settlement txns this node has not
    synced. It reports the whole lock, which is the right order of magnitude but
    overstates a release by the platform fee the provider never received.
    """
    if stored_units is not None:
        return str(_er.units_to_ait(stored_units))
    return str(_er.units_to_ait(locked_units)) if settled_at else "0"


def get_node_wallet_address() -> str:
    """Return the node wallet that custodies escrow locks.

    This is the address ``_build_lock_tx`` requires as the ESCROW_LOCK ``to``.
    It is deliberately not the consensus ``proposer_id``: the proposer signs
    blocks and is per-node, while the node wallet holds escrow and is shared
    across the nodes that settle for a chain. ``/health`` advertises it so
    clients do not have to guess which of the two to lock against.
    """
    return _er._NODE_WALLET


def verify_rpc_api_key(api_key: str | None = _er.Security(_er._api_key_header)) -> str:
    """Require a valid X-API-Key header for all escrow RPC routes."""
    if not _er._RPC_API_KEY:
        raise _er.HTTPException(
            status_code=_er.status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Escrow RPC is not configured for authentication",
        )
    if api_key is None or not _er.hmac.compare_digest(api_key.encode(), _er._RPC_API_KEY.encode()):
        _er._logger.warning("Rejected escrow RPC request: missing or invalid X-API-Key")
        raise _er.HTTPException(
            status_code=_er.status.HTTP_403_FORBIDDEN,
            detail="Forbidden: missing or invalid API key",
        )
    return api_key


def verify_rpc_settlement_key(api_key: str | None = _er.Security(_er._settlement_key_header)) -> str:
    """Require the dedicated settlement credential on escrow release/refund.

    Applied as a route-level dependency on top of the router-wide
    ``verify_rpc_api_key``: the caller must present BOTH the shared RPC key
    (X-API-Key) and the settlement node's key (X-Settlement-Key). An unset
    ``BLOCKCHAIN_RPC_SETTLEMENT_API_KEY`` refuses with 503 — a keyless
    settlement path must never silently stay open.
    """
    if not _er._RPC_SETTLEMENT_API_KEY:
        raise _er.HTTPException(
            status_code=_er.status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Escrow settlement RPC is not configured for authentication",
        )
    if api_key is None or not _er.hmac.compare_digest(api_key.encode(), _er._RPC_SETTLEMENT_API_KEY.encode()):
        _er._logger.warning("Rejected escrow settlement RPC request: missing or invalid X-Settlement-Key")
        raise _er.HTTPException(
            status_code=_er.status.HTTP_403_FORBIDDEN,
            detail="Forbidden: missing or invalid settlement API key",
        )
    return api_key


def rpc_peer_key_accepted(api_key: str | None) -> bool:
    """True when ``api_key`` is this node's RPC key, a configured peer-node
    key, or a live issued join key.

    Shared by the HTTP dependency below and the /subscribe/ws handshake
    (#1702), which carries the key inside the WebSocket message instead of
    an X-API-Key header.
    """
    if not api_key:
        return False
    if _er._RPC_API_KEY and _er.hmac.compare_digest(api_key.encode(), _er._RPC_API_KEY.encode()):
        return True
    if any(_er.hmac.compare_digest(api_key.encode(), k.encode()) for k in _er._RPC_API_PEER_KEYS):
        return True
    from .peer_keys import is_issued_key

    return is_issued_key(api_key)


def verify_rpc_peer_key(api_key: str | None = _er.Security(_er._api_key_header)) -> str:
    """Accept this node's own RPC key, a configured peer-node key, or an
    issued join key.

    Node-to-hub internal routes (subscription register/heartbeat/lease
    revocation). Distinct from ``verify_rpc_api_key`` so a leaked peer key
    only ever reaches lease state, never the control plane.

    Issued keys come from ``POST /rpc/join`` (see ``peer_keys.py``) and are
    bound to a single node_id — the subscription routes enforce that binding,
    so an issued key can only ever manage its own lease.
    """
    if _er.rpc_peer_key_accepted(api_key):
        return api_key or ""
    _er._logger.warning("Rejected peer RPC request: missing or invalid X-API-Key")
    raise _er.HTTPException(
        status_code=_er.status.HTTP_403_FORBIDDEN,
        detail="Forbidden: missing or invalid API key",
    )


def rpc_fleet_key_accepted(api_key: str | None) -> bool:
    """True when ``api_key`` is this node's RPC key or a configured
    ``BLOCKCHAIN_RPC_API_KEY_PEERS`` fleet key — never an issued join key.

    Bulk/state-disclosure routes accept fleet keys only: an issued join key
    is self-serve (POST /rpc/join is anonymous, rate-limited) and must not
    unlock a full chain export (#1871).
    """
    if not api_key:
        return False
    if _er._RPC_API_KEY and _er.hmac.compare_digest(api_key.encode(), _er._RPC_API_KEY.encode()):
        return True
    return any(_er.hmac.compare_digest(api_key.encode(), k.encode()) for k in _er._RPC_API_PEER_KEYS)


def verify_rpc_fleet_read_key(api_key: str | None = _er.Security(_er._api_key_header)) -> str:
    """Require a fleet RPC key for cross-user operational reads.

    AI job lists/stats, GPU/edge registrations, genesis allocations, sync
    config and the chain/island registries describe the whole network, not the
    caller's own node. ``verify_rpc_peer_key`` also accepts issued join keys,
    and ``POST /rpc/join`` is anonymous, so using it here let any internet
    caller mint a key that unlocked the #1936 gate (#1966). Only this node's
    key or a configured ``BLOCKCHAIN_RPC_API_KEY_PEERS`` key passes.
    """
    if _er.rpc_fleet_key_accepted(api_key):
        return api_key or ""
    _er._logger.warning("Rejected operational RPC read: missing, invalid, or join-scoped X-API-Key")
    raise _er.HTTPException(
        status_code=_er.status.HTTP_403_FORBIDDEN,
        detail="Forbidden: missing or invalid API key",
    )


def verify_rpc_fleet_peer_key(api_key: str | None = _er.Security(_er._api_key_header)) -> str:
    """Accept this node's RPC key or a configured ``BLOCKCHAIN_RPC_API_KEY_PEERS``
    fleet key — never an issued join key.

    Base-key gate for the settlement routes (``/escrow/{id}/release`` and
    ``/refund``): those routes additionally require ``X-Settlement-Key``
    (#1917), a fleet-shared credential every node holds, so a customer node
    presenting its own RPC key plus the settlement key is a legitimate
    settlement caller. The own-key-only ``verify_rpc_api_key`` stranded
    exactly that caller — customer nodes could lock escrows but never
    settle them (#2742).
    """
    if _er.rpc_fleet_key_accepted(api_key):
        return api_key or ""
    _er._logger.warning("Rejected fleet settlement RPC request: missing or invalid X-API-Key")
    raise _er.HTTPException(
        status_code=_er.status.HTTP_403_FORBIDDEN,
        detail="Forbidden: missing or invalid API key",
    )


def verify_rpc_export_key(api_key: str | None = _er.Security(_er._api_key_header)) -> str:
    """Require a fleet RPC key (this node's admin key or a configured peer
    key) — issued join keys are rejected.

    Used by bulk/state-disclosure routes such as ``/rpc/export-chain``.
    ``force_sync`` callers keep working: each peer authenticates with its
    own ``BLOCKCHAIN_RPC_API_KEY``, which the exporting node accepts via
    its ``BLOCKCHAIN_RPC_API_KEY_PEERS`` list.
    """
    if _er.rpc_fleet_key_accepted(api_key):
        return api_key or ""
    _er._logger.warning("Rejected export RPC request: missing, invalid, or join-scoped X-API-Key")
    raise _er.HTTPException(
        status_code=_er.status.HTTP_403_FORBIDDEN,
        detail="Forbidden: missing or invalid API key",
    )


def _resolve_chain_account(address: str) -> str | None:
    """Return the canonical 0x form of ``address`` if it is valid.

    v0.25.5: do not require the account to exist.  The block state transition
    creates recipient accounts on first credit, so a provider can be paid even
    if it has never transacted before.
    """
    try:
        return _er._to_canonical(address)
    # uncanonicalizable address pays no one
    # intentional silent failure
    except Exception as e:  # noqa: BLE001,S110
        _er._logger.debug("escrow address canonicalization failed: %s", type(e).__name__)
        pass
    return None


def _parse_account_nonce(payload: _er.Any) -> int | None:
    """#3057: strict ``nonce`` parse for ``/accounts/{address}`` responses.

    A 200 response counts as nonce truth only when it carries a real
    non-negative int — explicit ``0`` included. A missing, null, string,
    bool, float or negative nonce, or a non-dict payload, is "no source",
    never a fabricated 0: the previous ``int(r.json().get("nonce", 0))``
    shape signed settlement envelopes at nonce 0 on every one of those
    responses (same contract as coordinator-api's ``_parse_account_nonce``
    from #3015 and wallet/bridge-monitor ``rpc_parse`` from #3041/#3044).
    """
    if not isinstance(payload, dict):
        return None
    nonce = payload.get("nonce")
    if not isinstance(nonce, int) or isinstance(nonce, bool) or nonce < 0:
        return None
    return nonce


async def _get_account_nonce(address: str) -> int | None:
    """Sealed nonce for an account, or None when the read yields no truth.

    Unlike the old degrade-to-0 shape, a failed probe or a malformed 200 is
    "unknown", not nonce 0 — callers that sign must treat None as
    fail-closed (#3057).
    """
    try:
        r = await _er.SharedHttpClient.get(f"{_er._HUB_RPC_URL}/accounts/{address}")
        if r.status_code == 200:
            nonce = _parse_account_nonce(r.json())
            if nonce is None:
                _er._logger.warning("escrow account nonce response for %s carried no valid nonce", address)
            return nonce
    # probe containment: nonce read failure reports unknown
    except Exception as e:  # noqa: BLE001
        _er._logger.debug("escrow account nonce probe failed: %s", type(e).__name__)
    return None


def _compute_tx_signing_hash(tx: dict[str, _er.Any]) -> str:
    """Return the keccak hash the RPC verifies for a transaction signature."""
    from eth_utils import keccak

    canonical = _er.json.dumps(_er._unsigned_tx_fields(tx), sort_keys=True, separators=(",", ":")).encode()
    return "0x" + keccak(canonical).hex()


def _to_canonical(address: str) -> str:
    """Return the canonical EIP-55 0x form of an address, falling back to input."""
    evm = _er.canonical_address(address)
    if evm.startswith("0x"):
        return evm
    return str(address)


def _optional_agent_binding(body: dict[str, _er.Any]) -> tuple[str | None, str | None]:
    buyer_agent_id = body.get("buyer_agent_id")
    provider_agent_id = body.get("provider_agent_id")
    for key, value in (("buyer_agent_id", buyer_agent_id), ("provider_agent_id", provider_agent_id)):
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise _er.HTTPException(status_code=400, detail=f"{key} must be a non-empty string")
    return (
        buyer_agent_id.strip() if isinstance(buyer_agent_id, str) else None,
        provider_agent_id.strip() if isinstance(provider_agent_id, str) else None,
    )


def _check_stored_agent_binding(row: _er.Escrow, buyer_agent_id: str | None, provider_agent_id: str | None) -> None:
    if buyer_agent_id and row.buyer_agent_id and row.buyer_agent_id != buyer_agent_id:
        raise _er.HTTPException(
            status_code=409,
            detail=f"escrow for job {row.job_id} is already bound to buyer agent {row.buyer_agent_id}",
        )
    if provider_agent_id and row.provider_agent_id and row.provider_agent_id != provider_agent_id:
        raise _er.HTTPException(
            status_code=409,
            detail=f"escrow for job {row.job_id} is already bound to provider agent {row.provider_agent_id}",
        )


def _escrow_agent_fields(db_record: _er.Escrow | None) -> dict[str, str]:
    if db_record is None:
        return {}
    out: dict[str, str] = {}
    if db_record.buyer_agent_id:
        out["buyer_agent_id"] = db_record.buyer_agent_id
    if db_record.provider_agent_id:
        out["provider_agent_id"] = db_record.provider_agent_id
    return out


def _get_settlement_key() -> str:
    """Return the configured non-treasury escrow release key, falling back to treasury."""
    if _er._ESCROW_RELEASE_PRIVATE_KEY:
        return _er._ESCROW_RELEASE_PRIVATE_KEY
    if _er._GENESIS_WALLET_PRIVATE_KEY:
        _er._logger.warning(
            "ESCROW_RELEASE: ESCROW_RELEASE_PRIVATE_KEY is not set; signing payouts with the "
            "treasury key. Configure a dedicated settlement key to decouple settlement from the treasury."
        )
    return _er._GENESIS_WALLET_PRIVATE_KEY


def _get_settlement_address() -> str | None:
    """Return the canonical settlement address for ESCROW_RELEASE signing.

    The address must be the one the signing key actually controls: the RPC
    verifies the signature against the transaction ``from`` field, so a
    key/address mismatch produces a 403 and the provider is never paid. When
    ``ESCROW_RELEASE_ADDRESS`` is set it is checked against the address derived
    from the signing key and a mismatch is refused rather than submitted.
    """
    key = _er._get_settlement_key()
    if not key:
        return None
    try:
        derived = _er.canonical_address(_er.derive_ethereum_address(key))
    except (ImportError, ValueError, AttributeError, TypeError) as e:
        _er._logger.error("ESCROW_RELEASE: failed to derive settlement address: %s", e)
        return None
    if not _er._ESCROW_RELEASE_ADDRESS:
        return derived
    configured = _er.canonical_address(_er._ESCROW_RELEASE_ADDRESS)
    if configured != derived:
        _er._logger.error(
            "ESCROW_RELEASE: settlement key/address mismatch - ESCROW_RELEASE_ADDRESS is %s but the "
            "configured signing key controls %s. Refusing to submit a transaction the RPC would "
            "reject; fix ESCROW_RELEASE_PRIVATE_KEY / ESCROW_RELEASE_ADDRESS in the node environment.",
            configured,
            derived,
        )
        return None
    return configured


def _settlement_signing_ready() -> bool:
    """True when this node can sign settlement legs: a key resolves (the
    dedicated ESCROW_RELEASE_PRIVATE_KEY or the genesis fallback) and the
    derived address matches ESCROW_RELEASE_ADDRESS when one is configured."""
    return bool(_er._get_settlement_key()) and _er._get_settlement_address() is not None


def _require_settlement_signing(job_id: str, op: str) -> None:
    """Refuse a settlement-capable escrow op on a node that cannot sign it.

    A node without the settlement key can still accept and submit the buyer's
    ESCROW_LOCK, yet can never serve the release or refund — every
    settlement-shaped op must fail before money moves. The 503 names the
    settlement node's RPC URL when the node knows it (HUB_RPC_URL), so a
    wrong-routed caller can fix the routing instead of retrying here.
    """
    if _er._settlement_signing_ready():
        return
    _er._logger.warning(
        "%s: refusing job_id=%s - settlement key/address is missing or mismatched",
        op,
        job_id,
    )
    _er.escrow_settlement_refused_total.labels(op=op.removeprefix("ESCROW_").lower()).inc()
    detail = "Settlement key/address is not configured correctly on this node"
    hub_rpc = _er.os.getenv("HUB_RPC_URL", "").strip().rstrip("/")
    if hub_rpc:
        detail += f"; the settlement node is at {hub_rpc}"
    raise _er.HTTPException(status_code=503, detail=detail)


def _fee_for(amount: int) -> int:
    """Default network fee for an escrow transaction.

    v0.25.6: use a 1% fee with a dust floor rather than the flat
    DEFAULT_TX_FEE_UNITS. For small escrow amounts (e.g. 0.01 AIT)
    the flat fee was equal to the value, which burned the entire
    payment if the lock was applied.
    """
    return max(36, amount // 100)


async def _find_existing_lock_tx_status(job_id: str) -> tuple[dict[str, _er.Any] | None, bool]:
    """Return ``(row, probe_ok)`` for the sealed ESCROW_LOCK lookup.

    ``probe_ok`` is False when the lookup itself failed (non-200 or a probe
    error) — distinct from a successful empty answer. Callers that gate on
    "the lock is absent" must not treat a failed probe as absence
    (ESCROW-ACCEPT-UNSEALED-1, #2295): during an RPC outage the old shape
    reported "lock not yet sealed" (425) for a lock that was in fact
    confirmed, and the coordinator burned its 425-deferral budget against
    what was really an unavailable lookup.
    """
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/transactions?transaction_type=ESCROW_LOCK&job_id={job_id}&limit={_er._RELEASE_LOOKUP_LIMIT}"
        )
        if r.status_code != 200:
            _er._logger.warning("ESCROW_LOCK: settled-lock lookup for job_id=%s returned HTTP %s", job_id, r.status_code)
            return None, False
        for tx in r.json() or []:
            if isinstance(tx, dict) and tx_sealed_for_money(tx) and (tx.get("payload") or {}).get("job_id") == job_id:
                return tx, True
        return None, True
    except _er._HTTP_PROBE_ERRORS as e:
        _er._logger.warning("ESCROW_LOCK: settled-lock lookup failed for job_id=%s: %s", job_id, e)
    return None, False


async def _find_existing_lock_tx(job_id: str) -> dict[str, _er.Any] | None:
    """Return the sealed ESCROW_LOCK transaction row for ``job_id``, if any."""
    row, _probe_ok = await _find_existing_lock_tx_status(job_id)
    return row


async def _find_existing_lock(job_id: str) -> str | None:
    """Return the hash of an ESCROW_LOCK already on-chain for ``job_id``, if any.

    The create endpoint must be idempotent like the release/refund paths: a retry
    whose first attempt already mined must see the settled lock instead of
    submitting a second ESCROW_LOCK for the same job.
    """
    lock_tx = await _er._find_existing_lock_tx(job_id)
    settled_hash = (lock_tx or {}).get("tx_hash")
    return str(settled_hash) if settled_hash else None


def _settlement_probe_unavailable(what: str, job_id: str) -> _er.HTTPException:
    """503 for a settlement probe that could not answer (#4404).

    ``strict`` callers gate a settle decision on the probe: an unanswered
    lookup must not read as "no existing transaction" or a retry signs a
    duplicate leg. Informational callers keep the quiet ``None``.
    """
    return _er.HTTPException(
        status_code=503,
        detail=f"{what} probe unavailable for job_id={job_id}; retry",
        headers={"Retry-After": "5"},
    )


async def _find_existing_release(job_id: str, *, strict: bool = False) -> str | None:
    """Return the hash of an ESCROW_RELEASE already on-chain for ``job_id``, if any.

    A retry must never pay twice. Once a first attempt is mined the nonce check rejects
    a replay, which looks like a failure even though the provider was paid -- so a
    reconciler that trusted the failure alone would retry forever. This lookup tells the
    two apart, and lets a retry return the transaction that already settled.

    The query filters on payload job_id server-side. An unfiltered scan was not merely
    slow: /transactions returns rows oldest-first and truncates to ``limit``, so a bounded
    scan silently missed recent settlements -- exactly the ones a retry asks about.
    """
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/transactions?transaction_type=ESCROW_RELEASE&job_id={job_id}&limit={_er._RELEASE_LOOKUP_LIMIT}"
        )
        if r.status_code != 200:
            if strict:
                raise _settlement_probe_unavailable("ESCROW_RELEASE settled-tx", job_id)
            return None
        for tx in r.json() or []:
            # Re-check the payload: an older node without the job_id filter would
            # otherwise return unrelated releases and settle the wrong job.
            if tx_sealed_for_money(tx) and (tx.get("payload") or {}).get("job_id") == job_id:
                settled_hash = tx.get("tx_hash")
                return str(settled_hash) if settled_hash else None
    except _er._HTTP_PROBE_ERRORS as e:
        _er._logger.warning("ESCROW_RELEASE: settled-release lookup failed for job_id=%s: %s", job_id, e)
        if strict:
            raise _settlement_probe_unavailable("ESCROW_RELEASE settled-tx", job_id) from e
    return None


def _pending_escrow_probe_url() -> str:
    """Mempool probe URL for ``_find_pending_escrow_tx``.

    #4446: every settlement leg is signed by the settlement account —
    scope the page to that sender so a chain-wide mempool backlog cannot
    push the match past the window. The full-window guard then measures
    THIS sender's pending set, not the whole pool's; an unresolvable
    address keeps the unscoped probe.
    """
    query = f"chain_id={_chain_id()}&limit={_er._FUNDING_LOCK_MEMPOOL_LIMIT}"
    sender = _er._get_settlement_address()
    if sender:
        query += f"&sender={sender}"
    return f"{_er._HUB_RPC_URL}/mempool?{query}"


async def _find_pending_escrow_tx(job_id: str, tx_type: str, *, strict: bool = False) -> str | None:
    """Return the canonical hash of a ``tx_type`` mempool entry for ``job_id``.

    The sealed-tx finders (``_find_existing_release``/``_find_existing_refund``)
    only see mined transactions; a settlement tx whose submit response was
    lost after mempool admission is invisible to them, so a retry signs a
    second transaction for the same escrow leg. Apply then rejects the
    duplicate on the obligation check — after both were gossiped (#2376).
    Matching the pending entry lets the retry return the in-flight hash
    instead. The hash is recomputed with the mempool's own canonical hash,
    so it equals the ``transaction_hash`` the first submit returned.
    """
    try:
        r = await _er.SharedHttpClient.get(_pending_escrow_probe_url(), timeout=5.0)
        if r.status_code != 200:
            if strict:
                raise _settlement_probe_unavailable(f"{tx_type} pending-tx", job_id)
            return None
        body = r.json() or {}
        txs = body.get("transactions") or []
        # #4432: a window at the cap may be truncated — the matching entry
        # could sit past the page. That is "cannot tell", not "absent":
        # strict callers get the unknown-probe refusal, never a resubmit.
        if len(txs) >= _er._FUNDING_LOCK_MEMPOOL_LIMIT:
            if strict:
                raise _settlement_probe_unavailable(f"{tx_type} pending-tx (full window)", job_id)
            return None
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            payload = tx.get("payload") or {}
            if tx.get("type") != tx_type or payload.get("job_id") != job_id:
                continue
            # #3875: prefer the endpoint's stored tx_hash; the canonical
            # recompute remains for older nodes that omit the field.
            from ..mempool_common import mempool_response_tx_hash

            return mempool_response_tx_hash(tx)
    except _er._HTTP_PROBE_ERRORS as e:
        _er._logger.warning("%s: pending-tx lookup failed for job_id=%s: %s", tx_type, job_id, e)
        if strict:
            raise _settlement_probe_unavailable(f"{tx_type} pending-tx", job_id) from e
    return None


async def _find_existing_refund(job_id: str, *, strict: bool = False) -> str | None:
    """Return the hash of an ESCROW_REFUND already on-chain for ``job_id``, if any.

    Refund retries must be idempotent in the same way as releases: once a refund lands,
    a later attempt must return the settled transaction rather than build a new one.
    """
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/transactions?transaction_type=ESCROW_REFUND&job_id={job_id}&limit={_er._RELEASE_LOOKUP_LIMIT}"
        )
        if r.status_code != 200:
            if strict:
                raise _settlement_probe_unavailable("ESCROW_REFUND settled-tx", job_id)
            return None
        for tx in r.json() or []:
            if tx_sealed_for_money(tx) and (tx.get("payload") or {}).get("job_id") == job_id:
                settled_hash = tx.get("tx_hash")
                return str(settled_hash) if settled_hash else None
    except _er._HTTP_PROBE_ERRORS as e:
        _er._logger.warning("ESCROW_REFUND: settled-refund lookup failed for job_id=%s: %s", job_id, e)
        if strict:
            raise _settlement_probe_unavailable("ESCROW_REFUND settled-tx", job_id) from e
    return None


def _seal_tx_payload(tx: dict) -> dict:
    payload = tx.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = _er.json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    return payload if isinstance(payload, dict) else {}


def _seal_state_from_tx(tx: dict, tx_type: str, job_id: str) -> str:
    if tx.get("type") != tx_type or _seal_tx_payload(tx).get("job_id") != job_id:
        return "absent"
    status = tx.get("status")
    if status == "confirmed" and tx.get("block_height") is not None:
        return "sealed"
    if status == "rejected":
        return "rejected"
    return "pending"


async def _settlement_tx_seal_state(tx_hash: str, job_id: str, tx_type: str) -> str:
    """Seal state of one settlement tx hash: ``sealed``/``rejected``/``pending``/``absent``/``unknown``.

    #3502: the release route marks the escrow row only for a leg that
    sealed — mempool acceptance is not settlement. ``sealed`` requires a
    confirmed row bound to this job and tx type; ``rejected``/``absent``
    mean the leg is dead (apply refusal or never admitted); ``pending``
    covers mempool-held entries; ``unknown`` is a probe failure the
    caller must not confuse with "not sealed".
    """
    try:
        r = await _er.SharedHttpClient.get(f"{_er._HUB_RPC_URL}/transaction/{tx_hash}?chain_id={_chain_id()}", timeout=5.0)
    except _er._HTTP_PROBE_ERRORS as e:
        _er._logger.warning("%s seal probe failed for %s: %s", tx_type, tx_hash, e)
        return "unknown"
    if r.status_code == 404:
        return "absent"
    if r.status_code != 200:
        return "unknown"
    try:
        tx = r.json() or {}
    except (TypeError, ValueError):
        return "unknown"
    if not isinstance(tx, dict):
        return "unknown"
    return _seal_state_from_tx(tx, tx_type, job_id)


def _fee_sweep_enabled() -> bool:
    return _er.os.getenv("ESCROW_FEE_SWEEP_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _fee_sweep_recipient() -> str | None:
    """Env-side fee recipient for sweep signing. Consensus re-checks the ``to``
    against the on-chain ``escrow_fee_recipient`` parameter at apply height;
    when they disagree the sweep is refused and stays visible in the metric."""
    raw = _er.os.getenv("ESCROW_FEE_RECIPIENT", "").strip()
    return _er._to_canonical(raw) if raw else None


async def _verify_job_tx_proof(job_tx_hash: str, job_id: str, buyer: str, provider: str) -> None:
    """Verify ``job_tx_hash`` binds a sealed ``software_job`` completion record (#1929).

    ``job_tx_hash`` is documented as proof of work but was previously stored
    unverified. The convention (operator-approved on #1927, option b): the
    buyer-side CLI submits a value-zero ``GPU_MARKET`` transaction whose
    payload carries ``action="software_job"``, ``status="completed"``, the
    escrow ``job_id``, both party addresses and a ``result_hash``. The
    record is buyer-signed — the buyer attests the work completed — so the
    chain ``sender`` must equal the escrow buyer and the payload parties
    must equal the escrow's recorded buyer/provider.

    Verify-when-present: callers that omit ``job_tx_hash`` are unaffected;
    a supplied hash that does not resolve to a matching sealed record
    rejects the release before any settlement state is touched.
    """
    if not buyer or not provider:
        raise _er.HTTPException(
            status_code=409,
            detail="cannot verify job_tx_hash: escrow buyer/provider unknown",
        )
    import re as _re

    if not _re.fullmatch(r"0x[0-9a-fA-F]{64}", job_tx_hash or ""):
        raise _er.HTTPException(status_code=400, detail="job_tx_hash must be a 0x-prefixed 32-byte hex hash")
    try:
        r = await _er.SharedHttpClient.get(f"{_er._HUB_RPC_URL}/transaction/{job_tx_hash}?chain_id={_er._chain_id()}")
    except Exception as e:
        _er._logger.warning("job_tx_hash lookup failed for %s: %s", job_tx_hash, e)
        raise _er.HTTPException(status_code=503, detail="job_tx_hash could not be verified right now; retry") from e
    if r.status_code != 200:
        # The CLI posts the software_job record and releases within one block:
        # an unresolved hash is retryable (425, like the unsealed lock) so the
        # existing wait-and-repost loop applies instead of a terminal 400 (#1973).
        raise _er.HTTPException(
            status_code=425,
            detail=f"job_tx_hash {job_tx_hash} does not resolve to a chain transaction yet; retry",
            headers={"Retry-After": "5"},
        )
    tx = r.json() or {}
    payload = tx.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = _er.json.loads(payload)
        except ValueError:
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    sealed = tx.get("status") == "confirmed" and tx.get("block_height") is not None
    bound_unsealed = (
        tx.get("type") == "GPU_MARKET"
        and payload.get("action") == "software_job"
        and payload.get("status") == "completed"
        and payload.get("job_id") == job_id
        and bool(payload.get("result_hash"))
        and _er._to_canonical(payload.get("provider_address") or "") == _er._to_canonical(provider)
        and _er._to_canonical(payload.get("buyer_address") or "") == _er._to_canonical(buyer)
        and _er._to_canonical(tx.get("sender") or "") == _er._to_canonical(buyer)
    )
    bound = bound_unsealed and sealed
    if bound_unsealed and not sealed and tx.get("status") != "rejected":
        raise _er.HTTPException(
            status_code=425,
            detail="job_tx_hash record is not sealed yet; retry",
            headers={"Retry-After": "5"},
        )
    if not bound:
        _er._logger.warning(
            "job_tx_hash %s rejected for job_id=%s: type=%s status=%s sealed=%s payload_action=%s",
            job_tx_hash,
            job_id,
            tx.get("type"),
            tx.get("status"),
            sealed,
            payload.get("action"),
        )
        raise _er.HTTPException(
            status_code=400,
            detail="job_tx_hash is not a sealed software_job completion record bound to this escrow",
        )


async def _find_existing_fee_sweep(job_id: str) -> str | None:
    """Return the hash of an ESCROW_FEE_SWEEP already on-chain for ``job_id``, if any.

    Same dedupe contract as _find_existing_release/_find_existing_refund: a
    sealed sweep makes every later attempt a no-op, which is what lets the
    retry path offer the leg again safely.
    """
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/transactions?transaction_type=ESCROW_FEE_SWEEP&job_id={job_id}&limit={_er._RELEASE_LOOKUP_LIMIT}"
        )
        if r.status_code != 200:
            return None
        for tx in r.json() or []:
            if tx_sealed_for_money(tx) and (tx.get("payload") or {}).get("job_id") == job_id:
                settled_hash = tx.get("tx_hash")
                return str(settled_hash) if settled_hash else None
    # probe containment: lookup failure must not fail the release
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("ESCROW_FEE_SWEEP: settled-sweep lookup failed for job_id=%s: %s", job_id, e)
    return None


async def _find_existing_receipt_claim(job_id: str) -> str | None:
    """Return the hash of a RECEIPT_CLAIM already on-chain for ``job_id``, if any.

    Same dedupe contract as _find_existing_release/_find_existing_fee_sweep: a
    sealed claim makes every later attempt a no-op.
    """
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/transactions?transaction_type=RECEIPT_CLAIM&job_id={job_id}&limit={_er._RELEASE_LOOKUP_LIMIT}"
        )
        if r.status_code != 200:
            return None
        for tx in r.json() or []:
            if tx_sealed_for_money(tx) and (tx.get("payload") or {}).get("job_id") == job_id:
                settled_hash = tx.get("tx_hash")
                return str(settled_hash) if settled_hash else None
    # probe containment: lookup failure must not fail the release
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("RECEIPT_CLAIM: settled-claim lookup failed for job_id=%s: %s", job_id, e)
    return None


async def _mempool_nonce_floor(sender: str, sealed: int) -> int:
    """Lowest nonce at or above ``sealed`` the sender's pending set leaves free (#5084).

    A probe miss (non-200, unreachable, malformed answer, full window) degrades
    to ``sealed``; the submit retry covers the admitted-but-unlisted window.
    #4432: the listing is ``sender``-scoped (#4216 filters before the limit
    slice) so the 500-entry page only truncates when THIS signer alone holds
    500 pendings — and a full window degrades like a probe failure rather
    than flooring on a partial view that could hide the highest nonce."""
    try:
        r = await _er.SharedHttpClient.get(
            f"{_er._HUB_RPC_URL}/mempool?chain_id={_er._chain_id()}&limit={_er._FUNDING_LOCK_MEMPOOL_LIMIT}&sender={sender}",
            timeout=5.0,
        )
        if r.status_code != 200:
            return sealed
        txs = r.json().get("transactions") or []
        if len(txs) >= _er._FUNDING_LOCK_MEMPOOL_LIMIT:
            return sealed
        pending_nonces = [
            tx["nonce"]
            for tx in txs
            if isinstance(tx, dict)
            and str(tx.get("from") or tx.get("sender") or "").lower() == sender.lower()
            and isinstance(tx.get("nonce"), int)
            and not isinstance(tx.get("nonce"), bool)
        ]
        if pending_nonces:
            # #5084: fill the lowest free slot at or above the sealed floor
            # rather than jumping past the highest pending — highest + 1
            # signs above a hole (a never-signed or dead entry), and apply
            # seals nonces sequentially, so the new tx stalls behind the
            # hole forever. The hole is the only slot that can land.
            occupied = set(pending_nonces)
            nonce = sealed
            while nonce in occupied:
                nonce += 1
            return nonce
    # probe containment: a mempool miss degrades to the sealed nonce
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("mempool nonce probe failed for %s: %s", sender, e)
    return sealed


async def _settlement_next_nonce(sender: str) -> int | None:
    """Next free nonce for the settlement sender: the sealed account nonce plus
    any txs the sender already holds in the proposer mempool. The release a
    claim follows occupies the sealed-nonce slot, so an in-request claim must
    queue behind it — the mempool lookahead admits the +1. None when the
    sealed read failed — never a fabricated 0 (#3057)."""
    sealed = await _er._get_account_nonce(sender)
    if sealed is None:
        return None
    return await _er._mempool_nonce_floor(sender, sealed)


async def _get_account_nonce_strict(address: str) -> int | None:
    """Sealed nonce, or None when the read fails or is malformed — a missed
    probe or a 200 without a valid nonce is "unknown", never 0. Signing at a
    fabricated 0 is a guaranteed refusal for a used settlement key (#781,
    #3057)."""
    try:
        r = await _er.SharedHttpClient.get(f"{_er._HUB_RPC_URL}/accounts/{address}")
        if r.status_code == 200:
            nonce = _parse_account_nonce(r.json())
            if nonce is None:
                _er._logger.warning("escrow settlement nonce response for %s carried no valid nonce", address)
            return nonce
    # nonce probe failure reports unknown
    except Exception as e:  # noqa: BLE001
        _er._logger.debug("escrow settlement nonce probe failed: %s", type(e).__name__)
    return None


async def _settlement_signing_nonce(sender: str) -> int | None:
    """Nonce for settlement signing: sealed account nonce plus the mempool
    lookahead, or None when the sealed read failed so a submitter never signs
    at nonce 0 on a missed probe (#781)."""
    sealed = await _er._get_account_nonce_strict(sender)
    if sealed is None:
        return None
    return await _er._mempool_nonce_floor(sender, sealed)


def _is_nonce_refusal(resp: _er.Any) -> bool:
    """The node refused the tx on its nonce, matched on the HTTP body. The
    node's admission texts (``transactions.py``) are 'nonce slot (...) already
    occupied', 'stale nonce for sender' and 'nonce too far ahead for sender' —
    #5087: this matcher carried only the slot text and the legacy 'invalid
    nonce' string, so the two live drift refusals never read as the
    recoverable nonce conflict they are (the coordinator copies were fixed in
    #5054; this one never got the same update). 'invalid nonce' stays as a
    legacy match for mixed-fleet nodes."""
    s = resp.text.lower()
    return "nonce slot" in s or "invalid nonce" in s or "stale nonce" in s or "nonce too far ahead" in s


def _escrow_busy(job_id: str) -> _er.HTTPException:
    """The reply when another worker is mid-release/refund on this escrow (#780).

    425 with Retry-After, like the not-yet-sealed lock: every existing caller already
    treats it as "try again shortly" without spending a release attempt.
    """
    _er._logger.warning("Escrow %s is busy: another worker holds its release/refund lock", job_id)
    return _er.HTTPException(
        status_code=425,
        detail=f"Escrow for job_id={job_id} is being released or refunded by another request; retry shortly",
        headers={"Retry-After": "5"},
    )


async def _find_contract_id(mgr: _er.Any, job_id: str) -> str | None:
    """Find contract_id by job_id, loading from DB if missing."""
    for cid, contract in mgr.escrow_contracts.items():
        if contract.job_id == job_id:
            note_read = getattr(mgr, "note_contract_read", None)
            if note_read is not None:
                note_read(str(cid))
            return str(cid)
    # Load from DB on demand before giving up.
    try:
        contract = await mgr.get_or_load_contract(job_id)
        if contract:
            return str(contract.contract_id)
    # best-effort contract-id probe: any manager/DB failure degrades to None
    except Exception as e:  # noqa: BLE001
        _er._logger.warning("Failed to load contract for job %s: %s", job_id, e)
    return None
