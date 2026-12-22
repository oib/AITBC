"""
Escrow RPC endpoints for the blockchain node.
Provides create/release/refund/get endpoints backed by EscrowManager and Escrow DB model.
"""

from __future__ import annotations
from aitbc.constants import BLOCKCHAIN_RPC_URL

import hmac as hmac
import httpx as httpx
import json as json
import os
from dataclasses import dataclass as dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, Security as Security, status as status
from fastapi.security import APIKeyHeader
from sqlalchemy.exc import SQLAlchemyError as SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from sqlmodel import Session as Session

from aitbc.network import SharedHttpClient as SharedHttpClient
from aitbc.crypto.crypto import (
    derive_ethereum_address as derive_ethereum_address,
    sign_transaction_hash as sign_transaction_hash,
)
from aitbc.crypto.signature_recovery import canonical_address as canonical_address
from aitbc.market.energy_pricing import (
    DEFAULT_MAX_RATE_AGE_SECONDS,
    EnergyPricingError,
    EnergyQuote,
    SettlementRoute,
    compute_energy_net_units,
    compute_funding_breakdown,
    evaluate_quote,
)
from aitbc.utils import UNITS_PER_AIT as UNITS_PER_AIT, ait_to_units, resolve_secret, units_to_ait

from ..chain_id import resolve_chain_id as resolve_chain_id
from ..config import settings as settings
from ..contracts.escrow import (
    EscrowState,
    backfill_settlement_legs,
    get_escrow_manager,
    promote_settled_row_from_chain,
    row_state_for,
    sealed_escrow_lock_from_chain,
    serialise_milestones,
)
from ..contracts.escrow_txn import EscrowBusy, EscrowMutation as EscrowMutation, escrow_mutation, escrow_row_lock
from ..database import session_scope
from ..logger import get_logger
from ..metrics import escrow_fee_sweep_total as escrow_fee_sweep_total, escrow_settlement_refused_total
from ..models import Escrow

from .escrow_lock_binding import energy_terms_match_row
from .utils import _unsigned_tx_fields as _unsigned_tx_fields

_raw_rpc_url = os.getenv("HUB_RPC_URL", BLOCKCHAIN_RPC_URL).rstrip("/")
_HUB_RPC_URL = _raw_rpc_url if _raw_rpc_url.endswith("/rpc") else f"{_raw_rpc_url}/rpc"
_NODE_WALLET = os.getenv("NODE_WALLET_ADDRESS", os.getenv("GENESIS_WALLET_ADDRESS", ""))
_logger = get_logger(__name__)
_FALLBACK_MAX_RATE_AGE_SECONDS = DEFAULT_MAX_RATE_AGE_SECONDS
_RPC_API_KEY = os.getenv("BLOCKCHAIN_RPC_API_KEY", "")
_api_key_header: APIKeyHeader = APIKeyHeader(name="X-API-Key", auto_error=False)
# Settlement-node credential (#1917): release/refund move money, so they
# require a dedicated key in addition to the router-wide X-API-Key. Until
# now any holder of the shared BLOCKCHAIN_RPC_API_KEY — including every
# issued join key's parent credential — could settle any escrow. The
# settlement key is a second header (X-Settlement-Key) so the base RPC key
# check is untouched; unset means the routes refuse (fail-closed, same
# contract as verify_rpc_api_key).
_RPC_SETTLEMENT_API_KEY = os.getenv("BLOCKCHAIN_RPC_SETTLEMENT_API_KEY", "")
if not _RPC_SETTLEMENT_API_KEY:
    _logger.warning(
        "BLOCKCHAIN_RPC_SETTLEMENT_API_KEY is not set; escrow release/refund endpoints will "
        "refuse all requests until it is configured"
    )
_settlement_key_header: APIKeyHeader = APIKeyHeader(name="X-Settlement-Key", auto_error=False)
_RPC_API_PEER_KEYS = frozenset(k.strip() for k in os.getenv("BLOCKCHAIN_RPC_API_KEY_PEERS", "").split(",") if k.strip())
_GENESIS_WALLET_PRIVATE_KEY = resolve_secret("GENESIS_WALLET_PRIVATE_KEY")

# Expected failure surfaces for the escrow RPC paths (#1860): SQLAlchemyError
# covers session/driver failures in the session_scope probes; httpx covers the
# SharedHttpClient chain/mempool lookups; the builtins cover JSON decode and
# response/record shape edges. Anything outside propagates.
_DB_PROBE_ERRORS: tuple[type[BaseException], ...] = (
    SQLAlchemyError,
    ArithmeticError,
    AttributeError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)
_HTTP_PROBE_ERRORS: tuple[type[BaseException], ...] = (
    httpx.HTTPError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
)
_HTTP_PROBE_ERRORS_WITH_IMPORTS: tuple[type[BaseException], ...] = _HTTP_PROBE_ERRORS + (ImportError,)
_ESCROW_RELEASE_PRIVATE_KEY = resolve_secret("ESCROW_RELEASE_PRIVATE_KEY")
_ESCROW_RELEASE_ADDRESS = os.getenv("ESCROW_RELEASE_ADDRESS", "")
_RELEASE_LOOKUP_LIMIT = int(os.getenv("ESCROW_RELEASE_LOOKUP_LIMIT", "10"))
# #4432: the node clamps /rpc/mempool limit to 500 — asking for 1000 made
# every "count >= LIMIT" truncation guard dead (count can never reach 1000)
# and let partial windows read as complete. 500 is the real cap; a full
# window is "cannot tell", never "absent".
_FUNDING_LOCK_MEMPOOL_LIMIT = 500

from .escrow_routes_helpers import (
    _chain_id as _chain_id,
    _check_stored_agent_binding as _check_stored_agent_binding,
    _compute_tx_signing_hash as _compute_tx_signing_hash,
    _energy_max_rate_age_seconds as _energy_max_rate_age_seconds,
    _energy_operator_address as _energy_operator_address,
    _escrow_agent_fields as _escrow_agent_fields,
    _escrow_busy as _escrow_busy,
    _fee_for as _fee_for,
    _fee_sweep_enabled as _fee_sweep_enabled,
    _fee_sweep_recipient as _fee_sweep_recipient,
    _find_contract_id as _find_contract_id,
    _find_existing_fee_sweep as _find_existing_fee_sweep,
    _find_existing_lock as _find_existing_lock,
    _find_existing_lock_tx as _find_existing_lock_tx,
    _find_existing_lock_tx_status as _find_existing_lock_tx_status,
    _find_existing_receipt_claim as _find_existing_receipt_claim,
    _find_existing_refund as _find_existing_refund,
    _find_existing_release as _find_existing_release,
    _find_pending_escrow_tx as _find_pending_escrow_tx,
    _get_account_nonce as _get_account_nonce,
    _get_account_nonce_strict as _get_account_nonce_strict,
    _get_settlement_address as _get_settlement_address,
    _get_settlement_key as _get_settlement_key,
    _is_nonce_refusal as _is_nonce_refusal,
    _mempool_nonce_floor as _mempool_nonce_floor,
    _optional_agent_binding as _optional_agent_binding,
    _require_settlement_signing as _require_settlement_signing,
    _resolve_chain_account as _resolve_chain_account,
    _settled_leg_ait as _settled_leg_ait,
    _settlement_next_nonce as _settlement_next_nonce,
    _settlement_signing_nonce as _settlement_signing_nonce,
    _settlement_signing_ready as _settlement_signing_ready,
    _settlement_tx_seal_state as _settlement_tx_seal_state,
    _to_canonical as _to_canonical,
    _verify_job_tx_proof as _verify_job_tx_proof,
    get_node_wallet_address as get_node_wallet_address,
    rpc_fleet_key_accepted as rpc_fleet_key_accepted,
    rpc_peer_key_accepted as rpc_peer_key_accepted,
    verify_rpc_api_key as verify_rpc_api_key,
    verify_rpc_export_key as verify_rpc_export_key,
    verify_rpc_fleet_peer_key as verify_rpc_fleet_peer_key,
    verify_rpc_fleet_read_key as verify_rpc_fleet_read_key,
    verify_rpc_peer_key as verify_rpc_peer_key,
    verify_rpc_settlement_key as verify_rpc_settlement_key,
)
from .escrow_routes_lock import (
    _assert_lock_matches_contract as _assert_lock_matches_contract,
    _build_lock_tx as _build_lock_tx,
    _canonical_lock_fields as _canonical_lock_fields,
    _ensure_lock_sealed as _ensure_lock_sealed,
    _pending_identical_lock_hash as _pending_identical_lock_hash,
    _pending_lock_tx_hashes as _pending_lock_tx_hashes,
    _refuse_v2_lock as _refuse_v2_lock,
    _same_lock_binding as _same_lock_binding,
    _sealed_lock_payload as _sealed_lock_payload,
    _submit_lock_tx as _submit_lock_tx,
    _submit_or_adopt_lock as _submit_or_adopt_lock,
    _verify_funding_lock as _verify_funding_lock,
)
from .escrow_routes_submit import (
    _escrow_custody_balance as _escrow_custody_balance,
    _existing_settlement_tx_hash as _existing_settlement_tx_hash,
    _retry_sweep_released_escrow as _retry_sweep_released_escrow,
    _submit_fee_sweep_tx as _submit_fee_sweep_tx,
    _submit_market_signed as _submit_market_signed,
    _submit_payment_tx as _submit_payment_tx,
    _submit_receipt_claim_tx as _submit_receipt_claim_tx,
    _submit_refund_tx as _submit_refund_tx,
)
from .escrow_routes_release import (
    _ReleasePlan as _ReleasePlan,
    _already_released_result as _already_released_result,
    _read_release_row as _read_release_row,
    _release_read_locked as _release_read_locked,
    _release_settle_locked as _release_settle_locked,
    _release_settle_locked_impl as _release_settle_locked_impl,
)
from .escrow_routes_refund import (
    _RefundPlan as _RefundPlan,
    _RefundRow as _RefundRow,
    _read_refund_row as _read_refund_row,
    _refund_read_locked as _refund_read_locked,
    _refund_settle_locked as _refund_settle_locked,
    _refund_settle_locked_impl as _refund_settle_locked_impl,
)
from .escrow_routes_residue import residue_settle as residue_settle

router = APIRouter(tags=["escrow"])


def _parse_create_request(body: dict[str, Any]) -> tuple[str, str, str, Decimal, str | None, str | None]:
    """Validate the create request body and return its canonical fields.

    Raises the same 400s the route raised inline, in the same order.
    """
    job_id = body.get("job_id")
    buyer = body.get("buyer")
    provider = body.get("provider")
    amount = body.get("amount")
    if not all([job_id, buyer, provider, amount is not None]):
        raise HTTPException(status_code=400, detail="job_id, buyer, provider, and amount are required")
    try:
        amount_dec = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=400, detail=f"Invalid amount: {amount}") from None
    if not isinstance(job_id, str) or not isinstance(buyer, str) or not isinstance(provider, str):
        raise HTTPException(status_code=400, detail="Invalid types for job_id, buyer, or provider") from None
    # NaN/sNaN/±Infinity parse fine but must never reach a comparison or the
    # unit conversion (NaN <= 0 raises InvalidOperation, Infinity raises
    # OverflowError in ait_to_units) — same guard as the release route.
    if not amount_dec.is_finite():
        raise HTTPException(status_code=400, detail="amount must be a finite decimal number") from None
    if amount_dec <= 0:
        raise HTTPException(status_code=400, detail="escrow amount must be positive") from None
    if _to_canonical(buyer) == _to_canonical(_NODE_WALLET):
        raise HTTPException(status_code=400, detail="escrow buyer cannot be the node wallet") from None

    buyer_agent_id, provider_agent_id = _optional_agent_binding(body)
    return job_id, buyer, provider, amount_dec, buyer_agent_id, provider_agent_id


def _sealed_lock_core_payload_create(
    lock_tx: dict[str, Any], *, job_id: str, buyer: str, amount_units: int, tx_hash: str, provider: str
) -> dict[str, Any] | None:
    """The lock payload when the create/row core binding matches, else ``None``."""
    try:
        _assert_lock_matches_contract(lock_tx, job_id=job_id, buyer=buyer, amount_units=amount_units, tx_hash=tx_hash)
    except HTTPException:
        return None
    payload = _sealed_lock_payload(lock_tx)
    if payload is None or payload.get("action") != "escrow_lock":
        return None
    if _to_canonical(str(payload.get("provider") or "")) != _to_canonical(provider):
        return None
    return payload


def _sealed_lock_matches_create(
    lock_tx: dict[str, Any],
    *,
    job_id: str,
    buyer: str,
    provider: str,
    amount_units: int,
    tx_hash: str,
    row: Escrow,
    payload: dict[str, Any] | None = None,
) -> bool:
    """True when a sealed lock carries exactly this create/row's escrow binding."""
    if payload is None:
        payload = _sealed_lock_core_payload_create(
            lock_tx, job_id=job_id, buyer=buyer, amount_units=amount_units, tx_hash=tx_hash, provider=provider
        )
    if payload is None:
        return False
    return energy_terms_match_row(
        payload,
        protected=bool(row.protected),
        energy_quote_id=row.energy_quote_id,
        energy_quote_digest=row.energy_quote_digest,
        settlement_route=row.energy_settlement_route,
        settlement_asset=row.energy_settlement_asset,
        settlement_unit_scale=row.energy_settlement_unit_scale,
    )


def _revive_void_escrow_row_sync(
    job_id: str,
    *,
    buyer: str,
    provider: str,
    amount_units: int,
    lock_tx_hash: str,
    lock_payload: dict[str, Any],
) -> bool:
    """Set a void row back to locked under its row lock when the binding still matches."""
    with session_scope() as session:
        with escrow_row_lock(session, job_id, timeout=2.0) as locked:
            if not locked:
                _logger.warning("Could not lock escrow row for void revival: job_id=%s", job_id)
                return False
            row = session.get(Escrow, job_id)
            if row is not None:
                session.refresh(row)
            if (
                row is None
                or row.status != "void"
                or row.released_at is not None
                or row.refunded_at is not None
                or _to_canonical(row.buyer) != _to_canonical(buyer)
                or _to_canonical(row.provider) != _to_canonical(provider)
                or int(row.amount or 0) != amount_units
                or not energy_terms_match_row(
                    lock_payload,
                    protected=bool(row.protected),
                    energy_quote_id=row.energy_quote_id,
                    energy_quote_digest=row.energy_quote_digest,
                    settlement_route=row.energy_settlement_route,
                    settlement_asset=row.energy_settlement_asset,
                    settlement_unit_scale=row.energy_settlement_unit_scale,
                )
            ):
                return False
            row.status = "locked"
            row.lock_tx_hash = lock_tx_hash
            session.add(row)
            session.commit()
            return True


def _evict_cached_contracts_for_job(mgr: Any, job_id: str) -> None:
    """Forget cached contracts after row truth changed outside the state machine."""
    for cid, contract in list(mgr.escrow_contracts.items()):
        if contract.job_id == job_id:
            mgr.evict_contract(cid)


async def _existing_lock_create_result(
    mgr: Any,
    job_id: str,
    buyer: str,
    provider: str,
    amount_dec: Decimal,
    buyer_agent_id: str | None,
    provider_agent_id: str | None,
    existing_lock_hash: str,
    quote: EnergyQuote | None,
) -> dict[str, Any]:
    """The idempotent response for a create whose ESCROW_LOCK already landed on-chain."""

    def _read_lock_row() -> Escrow | None:
        with session_scope() as session:
            return session.get(Escrow, job_id)

    existing_row = await run_in_threadpool(_read_lock_row)
    if existing_row and (
        _to_canonical(existing_row.buyer) != _to_canonical(buyer)
        or _to_canonical(existing_row.provider) != _to_canonical(provider)
        or int(existing_row.amount) != ait_to_units(amount_dec)
    ):
        raise HTTPException(
            status_code=409,
            detail=(f"escrow for job {job_id} is already locked on-chain with different parameters (tx {existing_lock_hash})"),
        ) from None
    if existing_row:
        _check_stored_agent_binding(existing_row, buyer_agent_id, provider_agent_id)
    if existing_row and existing_row.status == "void":
        amount_units = ait_to_units(amount_dec)
        lock_tx = await _find_existing_lock_tx(job_id)
        confirmed_hash = str((lock_tx or {}).get("tx_hash") or existing_lock_hash)
        lock_payload = (
            _sealed_lock_core_payload_create(
                lock_tx,
                job_id=job_id,
                buyer=buyer,
                amount_units=amount_units,
                tx_hash=confirmed_hash,
                provider=provider,
            )
            if lock_tx
            else None
        )
        if lock_payload and (existing_row.protected or _lock_payload_is_protected(lock_payload)):
            # A protected row rebuilt by the pre-#5002 path may not yet carry
            # the digest it must be matched against. Heal those terms first —
            # from the supplied operator-signed quote only — so the binding
            # check below never has to choose between guessing and refusing a
            # recoverable escrow.
            healed_before_match = await _heal_protected_escrow_terms(mgr, job_id, quote, existing_row)
            if healed_before_match is not None:
                existing_row = healed_before_match
        if lock_tx and _sealed_lock_matches_create(
            lock_tx,
            job_id=job_id,
            buyer=buyer,
            provider=provider,
            amount_units=amount_units,
            tx_hash=confirmed_hash,
            row=existing_row,
            payload=lock_payload,
        ):
            revived = await run_in_threadpool(
                _revive_void_escrow_row_sync,
                job_id,
                buyer=buyer,
                provider=provider,
                amount_units=amount_units,
                lock_tx_hash=confirmed_hash,
                lock_payload=dict(lock_payload or {}),
            )
            if revived:
                # The object read above is detached from its session; mirror the
                # committed fields for the response and force the contract cache
                # to reload the revived row rather than the void/dead-hash view.
                existing_row.status = "locked"
                existing_row.lock_tx_hash = confirmed_hash
                _evict_cached_contracts_for_job(mgr, job_id)
    # ``_find_contract_id`` falls back to loading the contract from the DB
    # row and finally to reconstructing row + contract from the on-chain
    # lock, so a create whose response was lost after the lock landed still
    # heals the local state here instead of returning contract_id=None.
    existing_contract_id = await _find_contract_id(mgr, job_id)
    healed_row = await _heal_protected_escrow_terms(mgr, job_id, quote, existing_row)
    if healed_row is not None:
        existing_row = healed_row
    _logger.info(
        "ESCROW_LOCK already settled for job_id=%s (%s); returning existing escrow",
        job_id,
        existing_lock_hash,
    )
    return {
        "success": True,
        "duplicate": True,
        "contract_id": existing_contract_id,
        "job_id": job_id,
        "buyer": buyer,
        "provider": provider,
        "amount": str(amount_dec),
        "lock_tx_hash": (existing_row.lock_tx_hash if existing_row and existing_row.lock_tx_hash else existing_lock_hash),
        "message": "escrow already locked",
        **_escrow_agent_fields(existing_row),
    }


def _read_row_lock_state(job_id: str) -> tuple[str | None, bool]:
    """``(lock_tx_hash, unsettled)`` for the job's Escrow row; ``(None, False)`` when absent."""
    with session_scope() as session:
        row = session.get(Escrow, job_id)
        if row is None:
            return None, False
        return row.lock_tx_hash, row.released_at is None and row.refunded_at is None


def _delete_unsettled_row(job_id: str) -> None:
    with session_scope() as session:
        stale_row = session.get(Escrow, job_id)
        if stale_row is not None and stale_row.released_at is None and stale_row.refunded_at is None:
            session.delete(stale_row)
            session.commit()


async def _stale_create_lock_is_live(lock_hashes: set[str]) -> bool:
    """True when a recorded lock hash may still land: pending in the mempool,
    or the probe could not be answered. Reached only after the sealed-lock
    lookup for the job came back empty, so "live" reduces to the mempool."""
    if not lock_hashes:
        return False
    pending = await _pending_lock_tx_hashes()
    return pending is None or bool(lock_hashes & pending)


async def _drop_stale_create_state(mgr: Any, job_id: str) -> None:
    """Drop only state that is provably residue of a create whose lock never landed.

    Reached after the sealed-lock lookup for ``job_id`` came back empty, so a
    recorded ``lock_tx_hash`` is live exactly while its tx is still in the
    mempool. A funded escrow whose ESCROW_LOCK has not sealed yet is not
    residue: dropping it would orphan the buyer's in-flight lock along with
    the row's agent bindings and energy columns
    (AUDIT-BN-ESCROW-CREATE-DROPS-FUNDED-PENDING-LOCK-1). State drops only
    when every recorded lock hash is confirmed absent from the mempool; an
    unanswered probe keeps everything.
    """
    stale_contract_id = next((cid for cid, c in mgr.escrow_contracts.items() if c.job_id == job_id), None)
    stale_contract = mgr.escrow_contracts.get(stale_contract_id) if stale_contract_id is not None else None

    try:
        row_lock_hash, row_unsettled = await run_in_threadpool(_read_row_lock_state, job_id)
    except _DB_PROBE_ERRORS as e:
        _logger.warning("Failed to probe escrow record for job_id=%s: %s", job_id, e)
        row_lock_hash, row_unsettled = None, False

    lock_hashes = {h for h in (stale_contract.lock_tx_hash if stale_contract else None, row_lock_hash) if h}
    if await _stale_create_lock_is_live(lock_hashes):
        _logger.info(
            "Keeping escrow state for job_id=%s: ESCROW_LOCK still pending or mempool probe inconclusive",
            job_id,
        )
        return
    # Every recorded lock hash is confirmed absent from the mempool and no
    # lock sealed for the job — the locks are dead, so the state is residue.

    if stale_contract_id is not None:
        mgr.escrow_contracts.pop(stale_contract_id, None)
        mgr.active_contracts.discard(stale_contract_id)
        mgr.disputed_contracts.discard(stale_contract_id)
        _logger.info(
            "Dropped stale escrow contract %s for job_id=%s: no live ESCROW_LOCK",
            stale_contract_id,
            job_id,
        )
    if not row_unsettled:
        return
    try:
        await run_in_threadpool(_delete_unsettled_row, job_id)
    except _DB_PROBE_ERRORS as e:
        _logger.warning("Failed to drop stale escrow record for job_id=%s: %s", job_id, e)


def _create_energy_quote(body: dict[str, Any]) -> EnergyQuote | None:
    """Parse the energy quote up front so the lock_signature reconstruction can bind it."""
    # E1: parse the energy quote up front so the lock_signature reconstruction
    # below can bind the quote id and digest into the payload. The signature
    # check downstream rejects any tx that differs from what the buyer signed,
    # so a field the buyer did not sign can never be smuggled in this way.
    energy_quote_data = body.get("energy_quote") or body.get("energy_quote_snapshot")
    if not energy_quote_data:
        return None
    try:
        return EnergyQuote.from_dict(energy_quote_data)
    except EnergyPricingError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid energy quote: {exc}") from exc


def _resolve_create_lock_tx(
    body: dict[str, Any],
    job_id: str,
    buyer: str,
    provider: str,
    amount_dec: Decimal,
    quote: EnergyQuote | None,
) -> dict[str, Any]:
    """Return the lock tx to submit: the caller's pre-built one, or one rebuilt from lock_signature."""
    # Accept a pre-built signed lock tx or build one from the provided signature.
    signed_lock_tx = body.get("lock_tx")
    lock_signature = body.get("lock_signature")

    if signed_lock_tx:
        if not isinstance(signed_lock_tx, dict):
            raise HTTPException(status_code=400, detail="lock_tx must be an object") from None
        if signed_lock_tx.get("type") != "ESCROW_LOCK":
            raise HTTPException(status_code=400, detail="lock_tx type must be ESCROW_LOCK") from None
        return signed_lock_tx
    if lock_signature:
        nonce = body.get("lock_nonce")
        if nonce is None:
            raise HTTPException(
                status_code=400,
                detail="lock_nonce is required with lock_signature: the nonce is inside the signed envelope and cannot be reconstructed",
            )
        try:
            nonce = int(nonce)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="lock_nonce must be an integer") from None
        fee = body.get("lock_fee")
        if fee is not None:
            try:
                fee = int(fee)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="lock_fee must be an integer") from None
        try:
            tx_to_submit, _ = _build_lock_tx(
                job_id,
                buyer,
                provider,
                amount_dec,
                nonce,
                fee,
                energy_quote_id=quote.quote_id if quote else None,
                energy_quote_digest=quote.digest_sha256().hex() if quote else None,
                settlement_route=quote.settlement_route.value if quote else None,
                settlement_asset=quote.settlement_asset if quote else None,
                settlement_unit_scale=quote.settlement_unit_scale if quote else None,
            )
        except (ValueError, OverflowError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        tx_to_submit["signature"] = lock_signature
        return tx_to_submit
    raise HTTPException(status_code=400, detail="escrow lock is required: provide lock_tx or lock_signature") from None


def _verify_create_lock_tx(tx_to_submit: dict[str, Any], job_id: str, buyer: str, provider: str, amount_dec: Decimal) -> None:
    """Verify the lock tx moves the expected amount to the node wallet."""
    try:
        expected_tx, _ = _build_lock_tx(job_id, buyer, provider, amount_dec, tx_to_submit.get("nonce", 0))
    except (ValueError, OverflowError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from None

    if tx_to_submit.get("from") != expected_tx["from"]:
        raise HTTPException(status_code=400, detail="lock_tx from must be the buyer") from None
    if _to_canonical(tx_to_submit.get("to", "")) != _to_canonical(expected_tx["to"]):
        raise HTTPException(status_code=400, detail="lock_tx to must be the node wallet") from None
    amount_units = ait_to_units(amount_dec)
    if int(tx_to_submit.get("amount", 0)) != amount_units:
        raise HTTPException(status_code=400, detail=f"lock_tx amount must be {amount_units} compute-units") from None
    payload = tx_to_submit.get("payload") or {}
    if payload.get("job_id") != job_id:
        raise HTTPException(status_code=400, detail="lock_tx payload job_id mismatch") from None
    if _to_canonical(payload.get("provider", "")) != _to_canonical(provider):
        raise HTTPException(status_code=400, detail="lock_tx payload provider mismatch") from None


def _verify_energy_quote_identity(quote: EnergyQuote, job_id: str, buyer: str, provider: str) -> None:
    """The quote must name this job, provider, buyer, and the native settlement route."""
    if quote.job_id != job_id:
        raise HTTPException(status_code=400, detail="energy quote job_id mismatch") from None
    if _to_canonical(quote.provider) != _to_canonical(provider):
        raise HTTPException(status_code=400, detail="energy quote provider mismatch") from None
    if _to_canonical(quote.buyer) != _to_canonical(buyer):
        raise HTTPException(status_code=400, detail="energy quote buyer mismatch") from None
    if quote.settlement_route != SettlementRoute.NATIVE:
        raise HTTPException(status_code=400, detail="energy quote settlement route is not native") from None


def _verify_energy_quote_payload_binding(quote: EnergyQuote, payload: dict[str, Any], lock_amount_units: int) -> None:
    """Bind the quote to the signed lock payload: principal, digest, route, and unit scale."""
    if quote.principal_units != lock_amount_units:
        raise HTTPException(
            status_code=400,
            detail=f"energy quote principal {quote.principal_units} does not match lock amount {lock_amount_units}",
        ) from None
    # Bind the quote digest and settlement metadata so a replay or
    # substitution cannot fund a different route/asset/amount against the
    # same quote id. The digest covers the canonical signed payload, so a
    # mismatch here means the quote was altered after signing.
    payload_energy_quote_digest = payload.get("energy_quote_digest")
    if payload_energy_quote_digest and payload_energy_quote_digest != quote.digest_sha256().hex():
        raise HTTPException(
            status_code=400,
            detail="energy quote digest in lock payload does not match supplied quote",
        ) from None
    if payload.get("settlement_route") and payload.get("settlement_route") != quote.settlement_route.value:
        raise HTTPException(
            status_code=400,
            detail="energy quote settlement route in lock payload does not match quote",
        ) from None
    payload_unit_scale = payload.get("settlement_unit_scale")
    if payload_unit_scale is not None and int(payload_unit_scale) != quote.settlement_unit_scale:
        raise HTTPException(
            status_code=400,
            detail="energy quote settlement unit scale in lock payload does not match quote",
        ) from None


def _verify_energy_quote_operator_signature(quote: EnergyQuote) -> None:
    """Require the configured operator's attestation on the exact quote digest."""
    # Verify the operator signature against the configured operator address
    # so a self-attested quote cannot fund or repair an escrow. The create
    # path's ``evaluate_quote`` still compares the quote against
    # ``quote.to_profile()`` / ``quote.to_rate()``, which is self-referential
    # and therefore proves nothing on its own; this signature is what makes
    # those embedded terms attributable to the operator. Replacing them with
    # an authoritative oracle read is tracked separately.
    _operator = _energy_operator_address()
    if not _operator:
        # #4380: fail closed — an unset operator address must not silently
        # skip the signature check on the protected-create path; the quote's
        # embedded terms would be attributable to nobody.
        raise HTTPException(
            status_code=503,
            detail="ENERGY_OPERATOR_ADDRESS is not configured; protected energy quotes cannot be verified",
        ) from None
    if not quote.verify_operator_signature(_operator):
        raise HTTPException(
            status_code=422,
            detail="Energy quote operator signature is missing or invalid",
        ) from None


def _approved_energy_quote_breakdown(quote: EnergyQuote, max_rate_age_seconds: int) -> Any:
    """Verify the operator signature and freshness of the quote; return its funding breakdown."""
    _verify_energy_quote_operator_signature(quote)
    result = evaluate_quote(
        quote=quote,
        profile=quote.to_profile(),
        rate=quote.to_rate(),
        now=int(datetime.now(UTC).timestamp()),
        max_rate_age_seconds=max_rate_age_seconds,
    )
    if not result.approved:
        raise HTTPException(
            status_code=422,
            detail=f"Energy quote refused: {result.refusal_reason} ({result.refusal_code})",
        ) from None
    if result.breakdown is None:
        raise HTTPException(status_code=422, detail="Energy quote did not produce a funding breakdown") from None
    return result.breakdown


def _create_energy_kwargs(
    body: dict[str, Any],
    tx_to_submit: dict[str, Any],
    job_id: str,
    buyer: str,
    provider: str,
    amount_dec: Decimal,
    quote: EnergyQuote | None,
    max_rate_age_seconds: int,
) -> tuple[dict[str, Any], Decimal]:
    """Validate a protected energy quote against the lock tx and return its contract kwargs.

    Returns ``(energy_kwargs, amount_dec)``; ``amount_dec`` is re-quantized to the
    quote's principal units when a protected quote applies, exactly as the route
    did inline.
    """
    energy_kwargs: dict[str, Any] = {}
    # E1: validate the energy quote for fixed-duration GPU rentals.
    energy_quote_data = body.get("energy_quote") or body.get("energy_quote_snapshot")
    payload = tx_to_submit.get("payload") or {}
    if not (payload.get("energy_quote_id") or energy_quote_data):
        return energy_kwargs, amount_dec
    if quote is None:
        raise HTTPException(
            status_code=400,
            detail="Protected ESCROW_LOCK payload references an energy quote but no quote was supplied",
        ) from None
    _verify_energy_quote_identity(quote, job_id, buyer, provider)
    _verify_energy_quote_payload_binding(quote, payload, int(tx_to_submit.get("amount", 0)))
    breakdown = _approved_energy_quote_breakdown(quote, max_rate_age_seconds)

    # Use the exact locked units as the authoritative gross amount.
    amount_dec = units_to_ait(quote.principal_units)
    return _energy_kwargs_from_quote(quote, breakdown), amount_dec


def _energy_kwargs_from_quote(quote: EnergyQuote, breakdown: Any) -> dict[str, Any]:
    """The row/contract energy columns for a verified protected quote."""
    return {
        "protected": True,
        "energy_quote_snapshot": quote.to_dict(include_signature=False),
        "energy_quote_id": quote.quote_id,
        "energy_quote_digest": quote.digest_sha256().hex(),
        "energy_settlement_route": quote.settlement_route.value,
        "energy_settlement_asset": quote.settlement_asset,
        "energy_settlement_unit_scale": quote.settlement_unit_scale,
        "energy_net_floor_units": quote.net_energy_floor_units,
        "energy_provider_credit_units": breakdown.provider_credit_units,
        "energy_fee_basis_points": quote.fee_basis_points,
    }


def _funded_energy_quote_breakdown(quote: EnergyQuote) -> Any:
    """Breakdown for a quote recovery after funding, with no rate-age gate.

    Freshness is a funding-time admission rule. Once the buyer's ESCROW_LOCK
    sealed, recovery must restore exactly the terms the lock funded; refusing
    them because the embedded rate has since aged would strand the escrow.
    The operator signature and the lock-payload digest still bind the terms.
    """
    _verify_energy_quote_operator_signature(quote)
    try:
        floor = compute_energy_net_units(
            tbp_watts=quote.tbp_watts,
            eur_per_kwh_scaled=quote.eur_per_kwh_scaled,
            ait_per_eur_scaled=quote.ait_per_eur_scaled,
            gpu_count=quote.gpu_count,
            duration_seconds=quote.duration_seconds,
            settlement_unit_scale=quote.settlement_unit_scale,
        )
    except EnergyPricingError as exc:
        raise HTTPException(status_code=422, detail=f"Energy quote refused: {exc}") from exc
    if floor != quote.net_energy_floor_units:
        raise HTTPException(
            status_code=422,
            detail="Energy quote refused: quote net_energy_floor_units does not match recomputed floor",
        ) from None
    try:
        return compute_funding_breakdown(
            principal_units=quote.principal_units,
            fee_basis_points=quote.fee_basis_points,
            fee_model=quote.fee_model,
            net_energy_floor_units=floor,
        )
    except EnergyPricingError as exc:
        raise HTTPException(status_code=422, detail=f"Energy quote refused: {exc}") from exc


def _funded_energy_kwargs(
    quote: EnergyQuote,
    *,
    job_id: str,
    buyer: str,
    provider: str,
    payload: dict[str, Any],
    lock_amount_units: int,
) -> dict[str, Any]:
    """Validated energy terms recovered from a supplied quote and its funded lock."""
    _verify_energy_quote_identity(quote, job_id, buyer, provider)
    payload_digest = payload.get("energy_quote_digest")
    if not isinstance(payload_digest, str) or payload_digest != quote.digest_sha256().hex():
        raise HTTPException(
            status_code=400,
            detail="energy quote digest in lock payload does not match supplied quote",
        ) from None
    _verify_energy_quote_payload_binding(quote, payload, lock_amount_units)
    return _energy_kwargs_from_quote(quote, _funded_energy_quote_breakdown(quote))


@dataclass(frozen=True)
class _FundedLockFacts:
    """The lock facts recovery needs from the sealed ESCROW_LOCK."""

    payload: dict[str, Any]
    amount_units: int
    sender: str | None


def _payload_dict(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            decoded = json.loads(payload)
        except ValueError:
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _local_funded_lock_facts_sync(job_id: str) -> _FundedLockFacts | None:
    with session_scope() as session:
        lock_tx = sealed_escrow_lock_from_chain(session, job_id)
        if lock_tx is None:
            return None
        payload = _payload_dict(lock_tx.payload)
        if payload is None:
            return None
        return _FundedLockFacts(
            payload=payload,
            amount_units=int(lock_tx.value or 0),
            sender=lock_tx.sender,
        )


async def _funded_lock_facts(job_id: str) -> _FundedLockFacts | None:
    """Sealed lock facts, preferring the local chain view and falling back to the hub probe."""
    try:
        facts = await run_in_threadpool(_local_funded_lock_facts_sync, job_id)
    except _DB_PROBE_ERRORS as e:
        # This scan is a recovery enhancement for rows that may have been
        # rebuilt by the pre-fix code. A probe-shape/DB failure must not break
        # ordinary unprotected settlement; a protected row whose terms are
        # missing still fails closed below when no facts can be recovered.
        _logger.warning("protected-lock recovery scan failed for job_id=%s: %s", job_id, e)
        facts = None
    if facts is not None:
        return facts
    lock_tx = await _find_existing_lock_tx(job_id)
    if lock_tx is None:
        return None
    payload = _sealed_lock_payload(lock_tx)
    if payload is None:
        return None
    try:
        amount_units = int(lock_tx.get("value", lock_tx.get("amount", 0)) or 0)
    except (TypeError, ValueError):
        amount_units = 0
    sender = lock_tx.get("sender")
    return _FundedLockFacts(
        payload=payload,
        amount_units=amount_units,
        sender=str(sender) if sender else None,
    )


def _lock_payload_is_protected(payload: dict[str, Any]) -> bool:
    return bool(payload.get("energy_quote_id") or payload.get("energy_quote_digest"))


def _read_escrow_row_detached_sync(job_id: str) -> Escrow | None:
    with session_scope() as session:
        record = session.get(Escrow, job_id)
        if record is not None:
            session.refresh(record)
            session.expunge(record)
        return record


def _protected_energy_terms_missing(record: Escrow) -> bool:
    """True when a protected row lacks any signed term release must enforce."""
    return any(
        getattr(record, column, None) is None
        for column in (
            "energy_quote_snapshot",
            "energy_quote_id",
            "energy_quote_digest",
            "energy_settlement_route",
            "energy_settlement_asset",
            "energy_settlement_unit_scale",
            "energy_net_floor_units",
            "energy_provider_credit_units",
            "energy_fee_basis_points",
        )
    )


def _protected_record_complete(record: Escrow | None) -> bool:
    return bool(record is not None and record.protected and not _protected_energy_terms_missing(record))


def _missing_protected_terms_error() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=(
            "protected escrow energy quote terms are missing; supply the original energy_quote "
            "so it can be verified against the funded lock payload"
        ),
    )


def _apply_energy_kwargs_to_row(record: Escrow, energy_kwargs: dict[str, Any]) -> None:
    record.protected = True
    record.energy_quote_snapshot = energy_kwargs.get("energy_quote_snapshot")
    record.energy_quote_id = energy_kwargs.get("energy_quote_id")
    record.energy_quote_digest = energy_kwargs.get("energy_quote_digest")
    record.energy_settlement_route = energy_kwargs.get("energy_settlement_route")
    record.energy_settlement_asset = energy_kwargs.get("energy_settlement_asset")
    record.energy_settlement_unit_scale = energy_kwargs.get("energy_settlement_unit_scale")
    record.energy_net_floor_units = energy_kwargs.get("energy_net_floor_units")
    record.energy_provider_credit_units = energy_kwargs.get("energy_provider_credit_units")
    record.energy_fee_basis_points = energy_kwargs.get("energy_fee_basis_points")
    record.fee_bps = energy_kwargs.get("energy_fee_basis_points")


def _write_healed_energy_row_sync(job_id: str, energy_kwargs: dict[str, Any]) -> bool:
    """Write recovered terms onto the existing row; never rewrite its lifecycle state."""
    with session_scope() as session:
        record = session.get(Escrow, job_id)
        if record is None:
            return False
        _apply_energy_kwargs_to_row(record, energy_kwargs)
        session.add(record)
        session.commit()
        return True


def _apply_energy_kwargs_to_contract(contract: Any, energy_kwargs: dict[str, Any]) -> None:
    contract.protected = True
    contract.energy_quote_snapshot = energy_kwargs.get("energy_quote_snapshot")
    contract.energy_quote_id = energy_kwargs.get("energy_quote_id")
    contract.energy_quote_digest = energy_kwargs.get("energy_quote_digest")
    contract.energy_settlement_route = energy_kwargs.get("energy_settlement_route")
    contract.energy_settlement_asset = energy_kwargs.get("energy_settlement_asset")
    contract.energy_settlement_unit_scale = energy_kwargs.get("energy_settlement_unit_scale")
    contract.energy_net_floor_units = energy_kwargs.get("energy_net_floor_units")
    contract.energy_provider_credit_units = energy_kwargs.get("energy_provider_credit_units")
    contract.energy_fee_basis_points = energy_kwargs.get("energy_fee_basis_points")
    contract.fee_rate = Decimal(energy_kwargs["energy_fee_basis_points"]) / Decimal(10000)


async def _force_reconstruct_row(mgr: Any, job_id: str) -> None:
    method = getattr(mgr, "reconstruct_escrow_row_from_chain", None)
    if method is None:
        return
    result = method(job_id)
    if hasattr(result, "__await__"):
        await result


async def _write_recovered_energy_terms(
    mgr: Any,
    job_id: str,
    record: Escrow | None,
    facts: _FundedLockFacts,
    quote: EnergyQuote,
) -> Escrow | None:
    """Validate the supplied quote against the funded lock and persist its terms."""
    buyer = record.buyer if record is not None else str(facts.payload.get("buyer") or facts.sender or "")
    provider = record.provider if record is not None else str(facts.payload.get("provider") or "")
    energy_kwargs = _funded_energy_kwargs(
        quote,
        job_id=job_id,
        buyer=buyer,
        provider=provider,
        payload=facts.payload,
        lock_amount_units=facts.amount_units,
    )
    wrote = await run_in_threadpool(_write_healed_energy_row_sync, job_id, energy_kwargs)
    if not wrote:
        raise HTTPException(
            status_code=409,
            detail="protected escrow row is unavailable; refusing to release without the frozen quote terms",
        ) from None
    for contract in list(getattr(mgr, "escrow_contracts", {}).values()):
        if getattr(contract, "job_id", None) == job_id:
            _apply_energy_kwargs_to_contract(contract, energy_kwargs)
    return await run_in_threadpool(_read_escrow_row_detached_sync, job_id)


async def _heal_protected_escrow_terms(
    mgr: Any, job_id: str, quote: EnergyQuote | None, row_hint: Escrow | None = None
) -> Escrow | None:
    """Restore protected terms from a supplied quote when the funded lock proves them.

    Reconstruction can prove *that* the lock was protected from its payload, but
    not the terms — the payload carries only quote id and digest. Until the
    original quote is supplied, operator-verified, and digest-matched, the row
    stays protected with its terms missing and release must fail closed.
    """
    record = row_hint
    if _protected_record_complete(record):
        return record
    facts = await _funded_lock_facts(job_id)
    payload_protected = bool(facts is not None and _lock_payload_is_protected(facts.payload))
    if record is None and payload_protected:
        record = await run_in_threadpool(_read_escrow_row_detached_sync, job_id)
    row_protected = bool(record is not None and record.protected)
    if not payload_protected and not row_protected:
        return record

    if record is None and payload_protected:
        # A same-process row-write failure can leave a protected contract in the
        # cache, which means the normal contract lookup never reconstructs the
        # missing row. Recovery of the row must not depend on that cache state.
        await _force_reconstruct_row(mgr, job_id)
        record = await run_in_threadpool(_read_escrow_row_detached_sync, job_id)

    if _protected_record_complete(record):
        return record
    if facts is None or not payload_protected:
        raise _missing_protected_terms_error()
    if quote is None:
        raise _missing_protected_terms_error()

    return await _write_recovered_energy_terms(mgr, job_id, record, facts, quote)


def _drop_created_contract(mgr: Any, contract_id: str) -> None:
    """Evict a just-created contract whose funding could not be proven."""
    mgr.escrow_contracts.pop(contract_id, None)
    mgr.active_contracts.discard(contract_id)
    mgr.disputed_contracts.discard(contract_id)


async def _fund_created_contract(
    mgr: Any,
    contract_id: str,
    lock_tx_hash: str,
    job_id: str,
    buyer: str,
    amount_units: int,
    submitted_tx: dict[str, Any] | None = None,
) -> str:
    """Verify the lock still exists and carries this contract's facts before marking FUNDED.

    Returns the hash the contract was actually funded against — the submitted
    hash, or the sealed same-escrow lock ``_verify_funding_lock`` adopted when
    the submitted envelope died and an earlier identical-binding lock sealed
    (AUDIT-COORD-LOCK-HASH-DIVERGENCE-STRANDS-ESCROW-1). The row and the
    response must record the funded hash, not the dead envelope's.
    """
    # Verify the lock still exists and carries this contract's facts before
    # marking FUNDED. Admission's hash is not proof: a mempool-evicted lock
    # would leave the job funded with nothing locked, and the settlement gates
    # would 425 forever on a hash that never seals. On any failure the
    # just-created contract is dropped, mirroring the stale-cleanup above, so
    # the retry starts clean.
    try:
        verified_lock = await _verify_funding_lock(
            lock_tx_hash, job_id=job_id, buyer=buyer, amount_units=amount_units, submitted_tx=submitted_tx
        )
        funded_hash = str(verified_lock.get("tx_hash") or verified_lock.get("hash") or lock_tx_hash)
        funded, fund_message = await mgr.fund_contract(contract_id, funded_hash, verified_lock)
    except HTTPException:
        _drop_created_contract(mgr, contract_id)
        raise
    if not funded:
        _drop_created_contract(mgr, contract_id)
        raise HTTPException(status_code=425, detail=fund_message, headers={"Retry-After": "5"}) from None
    return funded_hash


def _create_state_columns(mgr: Any, contract_id: str) -> dict[str, Any]:
    """The contract's lifecycle columns, taken from the contract just funded so the row
    carries what the in-memory object does. The id is the one create_contract
    derived (contract_id_for), identical on every worker."""
    funded_contract = mgr.escrow_contracts.get(contract_id)
    if funded_contract is None:
        return {}
    return {
        "contract_id": contract_id,
        "state": EscrowState.FUNDED.value,
        "expires_at": datetime.fromtimestamp(funded_contract.expires_at, UTC),
        "fee_bps": int((funded_contract.fee_rate * 10000).to_integral_value()),
        "milestones": serialise_milestones(funded_contract.milestones),
        "current_milestone": funded_contract.current_milestone,
    }


def _persist_escrow_row_sync(
    job_id: str,
    buyer: str,
    provider: str,
    amount_units: int,
    lock_tx_hash: str,
    state_columns: dict[str, Any],
    buyer_agent_id: str | None,
    provider_agent_id: str | None,
    energy_kwargs: dict[str, Any],
) -> None:
    """Write or update the Escrow row for a just-locked create (runs in the threadpool)."""
    with session_scope() as session:
        existing = session.get(Escrow, job_id)
        if existing:
            existing.status = "locked"
            existing.lock_tx_hash = lock_tx_hash
            existing.buyer = _to_canonical(buyer)
            existing.provider = _to_canonical(provider)
            existing.amount = amount_units
            if buyer_agent_id:
                existing.buyer_agent_id = buyer_agent_id
            if provider_agent_id:
                existing.provider_agent_id = provider_agent_id
            for column, value in state_columns.items():
                setattr(existing, column, value)
            if energy_kwargs:
                existing.protected = True
                existing.energy_quote_snapshot = energy_kwargs.get("energy_quote_snapshot")
                existing.energy_quote_id = energy_kwargs.get("energy_quote_id")
                existing.energy_quote_digest = energy_kwargs.get("energy_quote_digest")
                existing.energy_settlement_route = energy_kwargs.get("energy_settlement_route")
                existing.energy_settlement_asset = energy_kwargs.get("energy_settlement_asset")
                existing.energy_settlement_unit_scale = energy_kwargs.get("energy_settlement_unit_scale")
                existing.energy_net_floor_units = energy_kwargs.get("energy_net_floor_units")
                existing.energy_provider_credit_units = energy_kwargs.get("energy_provider_credit_units")
                existing.energy_fee_basis_points = energy_kwargs.get("energy_fee_basis_points")
        else:
            escrow_record = Escrow(
                job_id=job_id,
                chain_id=_chain_id(),
                buyer=_to_canonical(buyer),
                provider=_to_canonical(provider),
                amount=amount_units,
                status="locked",
                lock_tx_hash=lock_tx_hash,
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
                **state_columns,
                **(
                    {
                        "protected": True,
                        "energy_quote_snapshot": energy_kwargs.get("energy_quote_snapshot"),
                        "energy_quote_id": energy_kwargs.get("energy_quote_id"),
                        "energy_quote_digest": energy_kwargs.get("energy_quote_digest"),
                        "energy_settlement_route": energy_kwargs.get("energy_settlement_route"),
                        "energy_settlement_asset": energy_kwargs.get("energy_settlement_asset"),
                        "energy_settlement_unit_scale": energy_kwargs.get("energy_settlement_unit_scale"),
                        "energy_net_floor_units": energy_kwargs.get("energy_net_floor_units"),
                        "energy_provider_credit_units": energy_kwargs.get("energy_provider_credit_units"),
                        "energy_fee_basis_points": energy_kwargs.get("energy_fee_basis_points"),
                    }
                    if energy_kwargs
                    else {}
                ),
            )
            session.add(escrow_record)
        session.commit()


@router.post(
    "/escrow/create",
    summary="Create escrow for a job",
    dependencies=[Depends(verify_rpc_api_key)],
)
async def create_escrow(body: dict[str, Any]) -> dict[str, Any]:
    """Create a new escrow contract after the buyer has signed an ESCROW_LOCK transaction.

    The request must include either a fully signed `lock_tx` dict or the
    `lock_signature` plus the lock transaction fields (nonce/fee).  The lock
    transaction must transfer the escrow amount from the buyer to the node
    wallet and include the job_id and provider in the payload.
    """
    job_id, buyer, provider, amount_dec, buyer_agent_id, provider_agent_id = _parse_create_request(body)
    amount = body.get("amount")

    mgr = get_escrow_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="EscrowManager not initialised")

    # Settlement capability gates create: a node that cannot sign the release
    # or refund would still accept and submit the buyer's ESCROW_LOCK, leaving
    # the funds locked with no settlement path on this node. The release gate's
    # own predicate runs here — before the idempotent lock probe, before any
    # submission, before any row or contract is written.
    _require_settlement_signing(job_id, "ESCROW_CREATE")

    # Parse the quote before the idempotent path too: when the lock landed but
    # the row did not, the retry is the recovery point that can rebind those
    # exact signed terms to the funded lock payload.
    quote = _create_energy_quote(body)

    # Idempotency: a retry whose first create already landed an ESCROW_LOCK
    # on-chain must not submit a second lock. Mirrors the
    # _find_existing_release/_find_existing_refund guards on the settlement
    # paths — this was the one submission path without it.
    existing_lock_hash = await _find_existing_lock(job_id)
    if existing_lock_hash:
        return await _existing_lock_create_result(
            mgr, job_id, buyer, provider, amount_dec, buyer_agent_id, provider_agent_id, existing_lock_hash, quote
        )

    # Resolve and verify the lock material *before* any cleanup: a create that
    # carries no lock_tx/lock_signature is refused here, so it cannot delete
    # the state of a healthy escrow whose lock is still pending
    # (AUDIT-BN-ESCROW-CREATE-DROPS-FUNDED-PENDING-LOCK-1).
    tx_to_submit = _resolve_create_lock_tx(body, job_id, buyer, provider, amount_dec, quote)
    _verify_create_lock_tx(tx_to_submit, job_id, buyer, provider, amount_dec)
    energy_kwargs, amount_dec = _create_energy_kwargs(
        body,
        tx_to_submit,
        job_id,
        buyer,
        provider,
        amount_dec,
        quote,
        max_rate_age_seconds=_energy_max_rate_age_seconds(),
    )

    # No ESCROW_LOCK for this job_id reached the chain, so any contract or
    # Escrow row still carrying the id may be residue of a create whose lock
    # submission failed -- or of a restart, since ``load_from_db`` revives every
    # unsettled row. The drop itself keeps state whose recorded lock is still
    # pending in the mempool: only provably dead locks are cleaned, so a retry
    # is not rejected as a duplicate ("Invalid contract inputs") with no funds
    # locked to show for it, and a funded pending-lock escrow is never orphaned.
    await _drop_stale_create_state(mgr, job_id)

    # v0.25.5: do not call POST /register-account to bootstrap the buyer.  The
    # buyer must already have an on-chain account (genesis allocation or previous transfer)
    # before the lock transaction can be admitted.

    # The contract is created only after the submit below, so run its input
    # validation up front: rejecting a bad address or a job_id that raced in
    # after the cleanup once the lock is on-chain would leave money moved with
    # no escrow behind it.
    if not mgr._validate_contract_inputs(job_id, buyer, provider, amount_dec):
        raise HTTPException(status_code=400, detail="Invalid contract inputs") from None

    # Broadcast the lock *before* creating any local state. Doing it the other
    # way left an orphan behind whenever the submit failed: the row sat at
    # status="created" and the in-memory contract kept the job_id, so a
    # same-job_id retry died on "Invalid contract inputs" with nothing on-chain.
    # A submit whose response is lost after the tx landed stays safe -- the next
    # create sees the settled lock via ``_find_existing_lock`` above.
    # A same-binding lock already pending in the mempool is adopted rather
    # than duplicated: the retry's freshly signed envelope would otherwise
    # put two payload-equal locks in flight and both could seal,
    # double-funding the escrow (#2673). The pending hash flows into
    # ``_verify_funding_lock`` exactly like a submitted one.
    lock_tx_hash = await _pending_identical_lock_hash(tx_to_submit, job_id) or await _submit_or_adopt_lock(
        tx_to_submit, job_id
    )

    success, message, contract_id = await mgr.create_contract(
        job_id=job_id,
        client_address=buyer,
        agent_address=provider,
        amount=amount_dec,
        **energy_kwargs,
    )
    if not success:
        raise HTTPException(status_code=400, detail=message) from None
    if contract_id is None:
        raise HTTPException(status_code=500, detail="escrow contract_id missing after create")

    amount_units = int(tx_to_submit.get("amount", 0)) if energy_kwargs else ait_to_units(amount_dec)

    funded_lock_hash = await _fund_created_contract(
        mgr, contract_id, lock_tx_hash, job_id, buyer, amount_units, submitted_tx=tx_to_submit
    )

    # #780 (b): the contract's lifecycle columns, taken from the contract just funded so
    # the row carries what the in-memory object does. The id is the one create_contract
    # derived (contract_id_for), identical on every worker.
    state_columns = _create_state_columns(mgr, contract_id)

    # Persist the Escrow DB record only once the lock was accepted. If the
    # process dies between submit and this write the row is missing; the next
    # create or release rebuilds it from the on-chain lock as protected-but-
    # terms-missing when the lock carries a quote digest. That reconstruction
    # deliberately cannot restore the signed terms by itself — recovery needs
    # the original quote supplied again and verified against the lock digest.
    try:
        await run_in_threadpool(
            _persist_escrow_row_sync,
            job_id,
            buyer,
            provider,
            amount_units,
            funded_lock_hash,
            state_columns,
            buyer_agent_id,
            provider_agent_id,
            energy_kwargs,
        )
    except Exception as e:
        _logger.error("Failed to persist escrow to DB after lock: %s", e)
        raise HTTPException(status_code=500, detail="Failed to persist escrow") from e

    _logger.info(
        "Escrow created and locked: contract_id=%s job_id=%s amount=%s tx=%s",
        contract_id,
        job_id,
        amount,
        funded_lock_hash,
    )
    return {
        "success": True,
        "contract_id": contract_id,
        "job_id": job_id,
        "buyer": buyer,
        "provider": provider,
        "amount": str(amount_dec),
        "lock_tx_hash": funded_lock_hash,
        "message": message,
        **({"buyer_agent_id": buyer_agent_id} if buyer_agent_id else {}),
        **({"provider_agent_id": provider_agent_id} if provider_agent_id else {}),
    }


def _mark_inflight_response_status(result: dict[str, Any], response: Response) -> None:
    """#4491: an admitted-but-unsealed release leg is reported with the truthful
    202 Accepted — the mutation is in flight exactly once — not a 4xx failure."""
    if result.get("inflight"):
        response.status_code = 202


@router.post(
    "/escrow/{job_id}/release",
    summary="Release escrow to provider",
    dependencies=[Depends(verify_rpc_fleet_peer_key), Depends(verify_rpc_settlement_key)],
)
async def release_escrow(job_id: str, request: dict[str, Any], response: Response) -> dict[str, Any]:
    """Release locked funds to the provider after job completion.
    Accepts optional job_tx_hash as proof of work reference."""
    mgr = get_escrow_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="EscrowManager not initialised")

    # Settlement must be possible before any escrow state is mutated. A node whose
    # settlement key and address disagree cannot pay the provider, and releasing
    # first would leave the escrow marked paid with nothing on-chain.
    if not _settlement_signing_ready():
        _logger.error(
            "ESCROW_RELEASE: refusing to release job_id=%s - settlement key/address is missing or mismatched",
            job_id,
        )
        escrow_settlement_refused_total.labels(op="release").inc()
        raise HTTPException(
            status_code=503,
            detail="Settlement key/address is not configured correctly; escrow was not released",
        )

    # Metered services lock an upper bound and bill what the job actually used, so
    # honour the requested amount instead of always paying out the whole lock. The
    # unbilled remainder is reported as owed change and paid by the settlement
    # sweeper's change pass once the release seals; without that it would sit in
    # the job's custody account with nothing left to claim it. Omitting the
    # amount bills the whole escrow, which is what a fixed-price job wants.
    requested_amount: Decimal | None = None
    raw_amount = request.get("amount")
    if raw_amount is not None:
        try:
            requested_amount = Decimal(str(raw_amount))
        except (InvalidOperation, ValueError):
            raise HTTPException(status_code=400, detail="amount must be a decimal number") from None
        # A7e: NaN/sNaN/±Infinity parse fine but must never reach a
        # comparison or the unit conversion (NaN <= 0 raises, Infinity
        # raises in ait_to_units).
        if not requested_amount.is_finite():
            raise HTTPException(status_code=400, detail="amount must be a finite decimal number") from None
        if requested_amount <= 0:
            raise HTTPException(status_code=400, detail="amount must be positive") from None
        # A7d: quantize to whole compute-units — sub-unit precision cannot be
        # billed on-chain and would wedge billed_legs vs the sealed leg (the
        # real CLI sends e.g. str(Decimal(tokens)/1000*price): 1234 tokens at
        # 0.0073 AIT/1k = 324295.2 units). ROUND_HALF_UP via ait_to_units; the
        # sub-unit dust stays in custody as unbilled change. An amount that
        # quantizes to zero units cannot be billed at all — refuse it rather
        # than sign a 1-unit leg against a recorded billed of 0.
        requested_amount = units_to_ait(ait_to_units(requested_amount))
        if ait_to_units(requested_amount) == 0:
            raise HTTPException(status_code=400, detail="amount is below one billable compute-unit")

    try:
        async with escrow_mutation(job_id, session_scope) as txn:
            plan = await _release_read_locked(mgr, job_id, request)
            if isinstance(plan, dict):
                return plan
            # The lock must be sealed before the release can apply — checked before any
            # contract state is touched, like the settlement-key preamble above.
            await _ensure_lock_sealed(job_id)
            # And it must not be a v2-era lock: re-driving one pays out of the authority
            # with no apply-time dedup. Demoted settlement_failed rows reach this too,
            # so the guard is what keeps a sweeper demote + coordinator retry from
            # replaying the v2 dead-set without an operator go.
            await _refuse_v2_lock(job_id)
            result = await _release_settle_locked(mgr, job_id, request, requested_amount, plan, txn)
            _mark_inflight_response_status(result, response)
            return result
    except EscrowBusy:
        raise _escrow_busy(job_id) from None


@router.post(
    "/escrow/{job_id}/refund",
    summary="Refund escrow to buyer",
    dependencies=[Depends(verify_rpc_fleet_peer_key), Depends(verify_rpc_settlement_key)],
)
async def refund_escrow(job_id: str, body: dict[str, Any] | None = None, *, response: Response) -> dict[str, Any]:
    """Refund locked funds back to the buyer."""
    mgr = get_escrow_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="EscrowManager not initialised")
    # The refund leg is settlement-signed like the release: a keyless node
    # cannot serve it, so it refuses before touching any state — the same gate
    # create and release already carry.
    _require_settlement_signing(job_id, "ESCROW_REFUND")
    try:
        async with escrow_mutation(job_id, session_scope) as txn:
            plan = await _refund_read_locked(mgr, job_id, body)
            if isinstance(plan, dict):
                return plan
            # The lock must be sealed before the refund can apply — same race as release.
            await _ensure_lock_sealed(job_id)
            # Same v2-era refusal as the release path: no route re-drive on a lock that
            # predates per-escrow custody — operator repair only.
            await _refuse_v2_lock(job_id)
            result = await _refund_settle_locked(mgr, job_id, plan, txn)
            # #4861: an admitted-but-unsealed refund leg is 202 Accepted, same
            # contract as the release path (#4491).
            _mark_inflight_response_status(result, response)
            return result
    except EscrowBusy:
        raise _escrow_busy(job_id) from None


@router.post(
    "/escrow/{job_id}/residue-settle",
    summary="Manually disposition unprovable escrow residue (operator path)",
    dependencies=[Depends(verify_rpc_fleet_peer_key), Depends(verify_rpc_settlement_key)],
)
async def residue_settle_escrow(job_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Settlement-authority disposition of residue on a released, unprovable escrow (#3953).

    For rows the automatic change/fee passes can never prove
    (``recompute_release_proofs`` fails): pays ``buyer_change`` back to the
    lock sender via an ``ESCROW_REFUND`` leg and ``fee`` to the governed fee
    recipient via an ``ESCROW_FEE_SWEEP`` leg. ``reason`` is required and is
    stamped into the signed payload; ``attestation`` carries the operator's
    evidence reference. See docs/ops/escrow-settlement-ops.md.
    """
    return await residue_settle(job_id, body)


# Contract states that claim settlement. ``release_payment`` and
# ``refund_contract`` flip the cached contract to RELEASED/REFUNDED at submit
# time — before the settlement leg seals — so the value is a claim, not a
# fact (#4860). Every other state is lifecycle bookkeeping with no on-chain
# settlement attached and stays trustworthy from the contract alone.
_SETTLEMENT_STATE_VALUES = frozenset({EscrowState.RELEASED.value, EscrowState.REFUNDED.value})


def _reported_escrow_state(contract_state: str, db_record: Escrow | None, derived_state: str) -> str:
    """The ``state`` field for ``GET /escrow/{job_id}``.

    ``derived_state`` — the row's settlement timestamps folded through
    ``row_state_for`` — wins whenever it exists: the row was already promoted
    from sealed chain legs on the way in, so it is the settlement proof. A
    contract claiming RELEASED/REFUNDED that the row has not confirmed is the
    submit-time mark described above; it reports the row's persisted
    lifecycle state instead, or FUNDED for a legacy row whose ``state``
    column is NULL (or one corruptly holding a settlement value with no
    timestamps). With no row at all — the DB probe failed — the contract is
    the only source and its answer stands.
    """
    if derived_state:
        return derived_state
    if db_record is None or contract_state not in _SETTLEMENT_STATE_VALUES:
        return contract_state
    if db_record.state and db_record.state not in _SETTLEMENT_STATE_VALUES:
        return db_record.state
    return EscrowState.FUNDED.value


@router.get("/escrow/{job_id}", summary="Get escrow state", dependencies=[Depends(verify_rpc_api_key)])
async def get_escrow(job_id: str) -> dict[str, Any]:
    """Get current escrow state for a job."""
    mgr = get_escrow_manager()
    db_record: Escrow | None = None
    try:

        def _read_escrow_row() -> None:
            nonlocal db_record
            with session_scope() as session:
                db_record = session.get(Escrow, job_id)
                if db_record is not None:
                    # A row rebuilt on a node that did not serve the release knows the
                    # escrow settled but not what it moved; take that from the chain.
                    backfill_settlement_legs(session, db_record)
                    # A row built before the settlement sealed still reads
                    # locked/funded on this host; the settlement txns are on the
                    # shared chain, so promote the row from them (#2287).
                    promote_settled_row_from_chain(session, db_record)

        await run_in_threadpool(_read_escrow_row)
    except _DB_PROBE_ERRORS as e:
        _logger.warning("Failed to query Escrow DB: %s", e)
    derived_state = ""
    if db_record and (db_record.released_at is not None or db_record.refunded_at is not None):
        derived_state = row_state_for(db_record.released_at, db_record.refunded_at)
    if mgr is not None:
        contract_id = await _find_contract_id(mgr, job_id)
        if contract_id:
            contract = mgr.escrow_contracts.get(contract_id)
            if contract:
                # Prefer the DB timestamps over the in-memory contract state; the
                # in-memory state can lag behind a settled on-chain transaction —
                # and claim settlement early, at submit rather than at seal (#4860).
                state = _reported_escrow_state(contract.state.value, db_record, derived_state)
                return {
                    "job_id": job_id,
                    "contract_id": contract_id,
                    "state": state,
                    "buyer": contract.client_address,
                    "provider": contract.agent_address,
                    # The row is authoritative for the money: it holds what was locked
                    # on-chain, while ``contract.amount`` is the lock plus the platform
                    # fee that create_contract adds on top and no one ever locked. The
                    # contract also never learns what a partial release returned, since
                    # the change is settled by the route rather than by the manager.
                    "amount": str(units_to_ait(db_record.amount)) if db_record else str(contract.amount),
                    "released_amount": (
                        _settled_leg_ait(db_record.released_amount, db_record.released_at, db_record.amount)
                        if db_record
                        else str(contract.released_amount)
                    ),
                    "refunded_amount": (
                        _settled_leg_ait(db_record.refunded_amount, db_record.refunded_at, db_record.amount)
                        if db_record
                        else str(contract.refunded_amount)
                    ),
                    "created_at": db_record.created_at.isoformat() if db_record else None,
                    "released_at": db_record.released_at.isoformat() if db_record and db_record.released_at else None,
                    "refunded_at": db_record.refunded_at.isoformat() if db_record and db_record.refunded_at else None,
                    "expires_at": db_record.expires_at.isoformat() if db_record and db_record.expires_at else None,
                    "release_tx_hash": db_record.release_tx_hash if db_record else None,
                    "refund_tx_hash": db_record.refund_tx_hash if db_record else None,
                    "status": db_record.status if db_record else None,
                    "lock_tx_hash": db_record.lock_tx_hash if db_record else None,
                    **_escrow_agent_fields(db_record),
                }
    if db_record:
        record_amount_ait = str(units_to_ait(db_record.amount))
        state = derived_state or (db_record.status or "funded")
        return {
            "job_id": job_id,
            "contract_id": None,
            "state": state,
            "buyer": db_record.buyer,
            "provider": db_record.provider,
            "amount": record_amount_ait,
            "released_amount": _settled_leg_ait(db_record.released_amount, db_record.released_at, db_record.amount),
            "refunded_amount": _settled_leg_ait(db_record.refunded_amount, db_record.refunded_at, db_record.amount),
            "created_at": db_record.created_at.isoformat(),
            "released_at": db_record.released_at.isoformat() if db_record.released_at else None,
            "refunded_at": db_record.refunded_at.isoformat() if db_record.refunded_at else None,
            "expires_at": db_record.expires_at.isoformat() if db_record and db_record.expires_at else None,
            "release_tx_hash": db_record.release_tx_hash,
            "refund_tx_hash": db_record.refund_tx_hash,
            "status": db_record.status,
            "lock_tx_hash": db_record.lock_tx_hash,
            **_escrow_agent_fields(db_record),
        }
    raise HTTPException(status_code=404, detail=f"No escrow found for job_id={job_id}") from None


def __getattr__(name: str):
    """Lazy re-export of ``eth_utils.keccak`` for the ``escrow_routes_*``
    helper modules (``_er.keccak`` in ``escrow_routes_helpers``).

    #3851: keeps eth_utils/eth_hash out of the import graph — the hash is only
    needed when an escrow transaction signature is actually verified.
    """
    if name == "keccak":
        from eth_utils import keccak

        return keccak
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
