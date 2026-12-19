"""
Job commands: run, transcribe, process
"""

import hashlib
import json
import os
import secrets
import subprocess
import time
import urllib.request
import wave
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import urlparse

import click

from aitbc.config.hub import normalize_hub_base
from aitbc.exceptions import AITBCError
from aitbc.crypto.crypto import sign_transaction_data
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market.job_request_signature import jobs_request_message
from aitbc.network.client import add_trusted_api_key_host
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

from ...config import _resolve_market_api_key, get_config
from ...utils import OUTPUT_FORMAT_OPTION, error, info, output, resolve_output_format, success, warning
from ...utils.http_client import AITBCHTTPClient, auth_client_kwargs, get_logger, http_error_detail, http_response_status

# Initialize logger
logger = get_logger(__name__)

# Provider endpoints are offer-controlled: bound both the upload we buffer
# and the response body we parse so a hostile or buggy provider cannot
# exhaust CLI memory (#2796). Input caps mirror the services' own upload
# defaults (apps/whisper WHISPER_MAX_UPLOAD_MB=100, apps/ffmpeg
# FFMPEG_MAX_UPLOAD_MB=512); the response cap matches the 64 MiB precedent
# in agent_task._RESULT_MAX_BYTES.
_PROVIDER_RESPONSE_MAX_BYTES = 64 * 1024 * 1024
_WHISPER_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
_FFMPEG_UPLOAD_MAX_BYTES = 512 * 1024 * 1024


def _read_response_json_capped(resp: Any, what: str) -> Any:
    """``json.loads`` of a provider response body, refusing oversized payloads."""
    data = resp.read(_PROVIDER_RESPONSE_MAX_BYTES + 1)
    if len(data) > _PROVIDER_RESPONSE_MAX_BYTES:
        raise ValueError(f"{what} response exceeds {_PROVIDER_RESPONSE_MAX_BYTES} bytes")
    return json.loads(data)


def _checked_input_size(path: str, max_bytes: int, what: str) -> None:
    """Refuse an input file above ``max_bytes`` before it is buffered whole."""
    size = os.path.getsize(path)
    if size > max_bytes:
        error(f"{what} input {path} is {size} bytes — over the {max_bytes // (1024 * 1024)}MB limit")
        raise click.Abort()


# Expected failure surface for the job fallbacks below (#1860): aitbc error
# hierarchy plus filesystem, crypto-shape and data-shape builtins.
_JOBS_ERRORS = (
    AITBCError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

# refund_escrow signals failure with click.Abort/click.ClickException, which
# the orphan-refund swallow must still catch so it never masks the primary
# job error (#1860).
_REFUND_ERRORS = _JOBS_ERRORS + (click.Abort, click.ClickException)

from ...utils.error_handling import CLIError, abort
from ._group import market
from . import get_chain_id, get_market_wallet, get_next_nonce
from .escrow import _escrow_create, _post_escrow_rpc, _wait_for_escrow_lock_sealed, refund_escrow


def _refund_orphaned_escrow(ctx: click.Context, job_id: str, contract_id: str | None) -> None:
    """Best-effort buyer refund when the provider call fails after escrow lock.

    HERMES-ESCROW-SIGKILL-1 (#1767): a SIGKILL'd provider child (or a killed
    service/CLI) fails the request after ``_escrow_create`` already locked
    funds on-chain. The paid-shop runners register a market job for their
    gate token before locking, so the market-cancel path is the authoritative
    pre-execution recovery; without it the escrow can sit behind the
    coordinator relay's live-hire window.

    ``refund_escrow`` raises ``click.Abort`` on failure; swallow it here — the
    caller re-raises the original error and this only adds a warning with the
    manual recovery path.
    """
    if not contract_id:
        return
    try:
        if _refund_registered_market_job(ctx, job_id, reason="job_failed"):
            return
        refund_escrow(ctx, job_id, reason="job_failed")
    except _REFUND_ERRORS:
        warning(
            f"Escrow refund failed for job {job_id} — the escrow stays locked; "
            f"recover a pre-execution job with `aitbc market cancel --job-id {job_id}`"
        )


_REFUND_SYNCABLE_PAYMENT = frozenset({"escrowed", "refund_pending"})


def _escrow_absent_failures(failures: list[str]) -> bool:
    """True when every escrow-RPC failure is the node's 'no escrow' 404.

    #4771: distinguishes the empty state — no escrow was ever bound — from
    a real outage. Only a unanimous absence counts: one unreachable
    endpoint means the escrow may exist where we could not look.
    """
    return bool(failures) and all("no escrow" in f.lower() for f in failures)


def _payment_refund_syncable(job_result: Any) -> bool:
    """True when ``POST /v1/market/jobs/{id}/refund`` can settle the payment.

    #4771: the route only accepts ``escrowed``/``refund_pending`` payments
    (``_guard_refund_settlement``) — a ``pending`` payment (lock proven
    on-chain but not yet adopted), a released/refunded one, or no payment
    at all answers 400 'has no refundable escrowed payment'. Firing that
    doomed call prints a failure-looking warning for an empty state; the
    settlement sweeper reconciles the mirror on its own cadence instead.
    A response without ``payment_status`` keeps the legacy attempt.
    """
    if not isinstance(job_result, dict) or "payment_status" not in job_result:
        return True
    return job_result.get("payment_status") in _REFUND_SYNCABLE_PAYMENT


def _refund_sync_skip_note(job_id: str, tx_hash: Any, job_result: Any) -> str:
    """Info line for a sealed chain refund with nothing to sync market-side."""
    status = job_result.get("payment_status") if isinstance(job_result, dict) else None
    return (
        f"On-chain refund sealed (tx {tx_hash}); job {job_id} has no escrowed market "
        f"payment to sync (payment_status={status if status is not None else 'none'})."
    )


def _refund_registered_market_job(ctx: click.Context, job_id: str, reason: str) -> bool:
    """Cancel a registered pre-execution market job and refund its escrow.

    ``market escrow refund`` goes through the coordinator relay, whose live
    hire window correctly refuses ``job_failed`` refunds for these freshly
    locked jobs. The market-cancel path is the intended pre-execution
    recovery: it records the cancellation first and then refunds the lock
    through the chain RPC. Returns False only when the market job itself
    cannot be cancelled/found, so the caller can keep its legacy fallback.
    """
    from ..ipfs import _hub_market_client
    from ._signing import signed_job_request_fields

    payload: dict[str, Any] = {"reason": reason}
    try:
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=False)
        chain_id = get_chain_id()
        if private_key and wallet_address and chain_id:
            issued_at = int(time.time())
            route = f"/v1/market/jobs/{job_id}/cancel"
            payload.update(
                {
                    "signer_address": wallet_address,
                    "chain_id": chain_id,
                    "issued_at": issued_at,
                    "signature": sign_transaction_data(
                        jobs_request_message(wallet_address, chain_id, issued_at, route), private_key
                    ),
                }
            )
    except _JOBS_ERRORS as e:
        warning(f"Could not sign market cancel request for orphan refund: {e}")

    client = _hub_market_client(api_key=_market_api_key(ctx))
    result = cast(Any, client.post(f"/v1/market/jobs/{job_id}/cancel", json=payload))
    if not isinstance(result, dict):
        return False
    if result.get("error"):
        return False

    payload_obj = result.get("payload")
    cancel_payload = payload_obj if isinstance(payload_obj, dict) else {}
    escrow_key = str(cancel_payload.get("escrow_job_id") or job_id)
    refund_result, failures = _post_escrow_rpc(
        get_config(), f"/rpc/escrow/{escrow_key}/refund", {"reason": reason}, timeout=20, retry_seal=True
    )
    if refund_result is None:
        raise CLIError(f"market job cancelled but escrow refund failed: {'; '.join(failures)}")
    tx_hash = refund_result.get("tx_hash") or refund_result.get("refund_tx_hash")
    if tx_hash:
        if _payment_refund_syncable(result):
            refund_payload: dict[str, Any] = {
                "tx_hash": tx_hash,
                "refunded_amount": refund_result.get("refunded_amount"),
                "reason": reason,
            }
            refund_payload.update(signed_job_request_fields(ctx, f"/v1/market/jobs/{job_id}/refund"))
            try:
                client.post(f"/v1/market/jobs/{job_id}/refund", json=refund_payload)
            except _JOBS_ERRORS as e:
                warning(f"Could not sync market refund state for job {job_id}: {e}")
        else:
            info(_refund_sync_skip_note(job_id, tx_hash, result))
    success(f"Cancelled pre-execution market job {job_id} and refunded its escrow")
    return True


def _provider_billing_decimal(ctx: click.Context, job_id: str, contract_id: str | None, value: Any, field: str) -> Decimal:
    """Parse a shop-reported billing field; refund and abort on garbage.

    ESCROW-LEAK-RESIDUAL-1 (#1775): post-success parse errors (non-numeric
    token/duration fields, NaN/Infinity Decimals) used to propagate with the
    escrow still locked and no release attempted. A malformed provider
    response means the charge cannot be computed correctly — refund the lock
    and abort instead of leaking it.
    """
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        result = Decimal("NaN")
    if not result.is_finite():
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error(f"Provider returned malformed {field}: {value!r}")
        raise click.Abort()
    return result


def _escrow_parties_for_market_run(
    ctx: click.Context,
    wallet_address: str,
    provider_address: str,
    buyer_agent_id: str | None,
    provider_agent_id: str | None,
) -> tuple[str, str, str | None, str | None]:
    """Resolve optional agent ids before on-chain escrow lock (market run paths)."""
    if not buyer_agent_id and not provider_agent_id:
        return wallet_address, provider_address or wallet_address, None, None
    from ...utils.agent_identity_resolve import resolve_escrow_parties

    buyer, provider, ba, pa = resolve_escrow_parties(
        ctx,
        buyer=wallet_address,
        provider=provider_address or wallet_address,
        buyer_agent_id=buyer_agent_id,
        provider_agent_id=provider_agent_id,
        chain_id=get_chain_id(),
    )
    return buyer, provider, ba, pa


def _shop_access_headers(job_id: str, access_key: str | None = None, access_secret: str | None = None) -> dict[str, str]:
    """Headers for the paid-shop access gate (#803, ruling 6A + strict binding).

    The per-job token (access_key + access_secret) is issued at payment
    confirm; the buyer CLI carries it as X-Access-Key/X-Access-Secret bound
    to the job via X-Job-Id. Creds come from the market job registered for
    this run (``_register_paid_market_job``), falling back to the
    AITBC_JOB_ACCESS_KEY / AITBC_JOB_ACCESS_SECRET env pair for manual
    flows — when neither exists the headers are omitted and a gated shop
    answers 401, which is the intended refusal.
    """
    key = access_key or os.environ.get("AITBC_JOB_ACCESS_KEY", "")
    secret = access_secret or os.environ.get("AITBC_JOB_ACCESS_SECRET", "")
    if not key or not secret:
        return {}
    return {"X-Access-Key": key, "X-Access-Secret": secret, "X-Job-Id": job_id}


def _new_sw_job_id() -> str:
    """Unpredictable market job id — it doubles as the on-chain escrow key.

    #2326 MARKET-ESCROW-SQUAT-1: the old ``sha256(offer_id + buyer_wallet)
    [:8]`` suffix was deterministic — offer ids and buyer wallets are public,
    so a squatter could enumerate the second-granularity timestamp space and
    pre-register predicted future escrow keys. The suffix is now
    cryptographic randomness.
    """
    return f"sw_job_{datetime.now().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(8)}"


def _market_api_key(ctx: click.Context | None) -> str | None:
    """Market API key: the group's ``--api-key`` wins over env/config."""
    obj = getattr(ctx, "obj", None) or {}
    override = obj.get("market_api_key")
    if override:
        return str(override)
    return _resolve_market_api_key(get_config())


def _register_paid_market_job(
    ctx: click.Context,
    job_id: str,
    offer: dict[str, Any],
    buyer: str,
    provider: str,
    service_type: str,
    amount: Decimal,
    access_key: str | None = None,
    access_secret: str | None = None,
    escrow_job_id: str | None = None,
    signer_key: str | None = None,
    token_only: bool = False,
) -> tuple[str, str] | None:
    """Register the paid job with the market service and mint its access token.

    The shop gate (#803) verifies X-Access-Key/X-Access-Secret against
    ``GET /v1/market/access/{key}``, which only knows jobs created through
    ``POST /v1/market/jobs`` — the raw ``_escrow_create`` path never made
    one, so every gated shop call 401'd (#2311). The caller-generated
    access_key/access_secret ride in the job payload; the market service
    stores only the secret digest. ``ai submit`` passes the creds it already
    embedded in the coordinator payload plus ``escrow_job_id`` — the
    coordinator job id its on-chain escrow is keyed by — because its market
    job id is deliberately distinct (#2322). Returns ``(key, secret)`` or
    None when registration fails — the caller then falls back to env creds
    and the shop's own 401 remains the refusal.
    """
    from ..ipfs import _hub_market_client

    access_key = access_key or secrets.token_urlsafe(16)
    access_secret = access_secret or secrets.token_urlsafe(32)
    token_payload: dict[str, Any] = {"access_key": access_key, "access_secret": access_secret}
    if escrow_job_id:
        token_payload["escrow_job_id"] = escrow_job_id
    if token_only:
        # #3968: the escrow settles on its own rail (agent-task attest /
        # chain expiry) — this row only vends the shop-gate token, so the
        # market sweeper must never adopt or settle its payment.
        token_payload["token_only"] = True
    job_data = {
        "id": job_id,
        "offer_id": offer.get("offer_id", ""),
        "plugin_id": offer.get("plugin_id", ""),
        "service_type": service_type,
        "model": offer.get("model", ""),
        "buyer_address": buyer,
        "provider_address": provider,
        "payload": token_payload,
        # Long enough for the slowest gated call (ffmpeg's 3600s timeout)
        # plus release bookkeeping; the sweeper expires QUEUED rows after it.
        "ttl_seconds": 7200,
        "payment": {"amount": str(amount), "currency": "AITBC"},
    }
    if escrow_job_id:
        # #2326: alias claims need a buyer-wallet signature over the escrow
        # key + buyer they assert — the user-tier API key alone no longer
        # authorizes pointing a market job at someone else's locked escrow.
        from ._signing import signed_job_request_fields

        sig = signed_job_request_fields(
            ctx,
            "/v1/market/jobs",
            wallet=(buyer, signer_key, ""),
            binding={"escrow_job_id": escrow_job_id, "buyer_address": buyer},
        )
        job_data.update(sig)
    try:
        result = _hub_market_client(api_key=_market_api_key(ctx)).post("/v1/market/jobs", json=job_data)
    except _JOBS_ERRORS as e:
        warning(f"Market job registration failed ({type(e).__name__}) — shop access token unavailable: {e}")
        return None
    if isinstance(result, dict) and not result.get("error"):
        return access_key, access_secret
    warning(f"Market job registration refused: {result}")
    return None


def _paid_shop_headers(
    ctx: click.Context,
    job_id: str,
    offer: dict[str, Any],
    buyer: str,
    provider: str,
    service_type: str,
    amount: Decimal,
) -> dict[str, str]:
    """Shop-gate headers for one paid run: registered job creds, env fallback."""
    access = _register_paid_market_job(ctx, job_id, offer, buyer, provider, service_type, amount)
    key, secret = access if access else (None, None)
    return _shop_access_headers(job_id, key, secret)


def _compute_plugin_id(service_type: str, model: str) -> str:
    """Derive the plugin_id used by the market service."""
    return f"{service_type}-{model.replace(':', '-')}"


_SERVICE_TYPE_COMMAND_HINTS = {
    "ollama": "run",
    "whisper": "transcribe",
    "ffmpeg": "process",
    "hermes": "hermes",
}


def _require_offer_service_type(offer: dict[str, Any], expected: str) -> None:
    """Abort before any escrow work when the offer's service_type does not
    match the command's runner — #4509: `market process` accepted a whisper
    offer unchecked, locked buyer escrow, and only then 404'd against the
    wrong endpoint shape, stranding the funds until chain-expiry refund."""
    actual = str(offer.get("service_type") or "")
    if actual == expected:
        return
    hint = _SERVICE_TYPE_COMMAND_HINTS.get(actual)
    msg = f"Offer {offer.get('offer_id') or '?'} is service_type '{actual or 'unknown'}', not '{expected}'"
    if hint and hint != expected:
        msg += f" — use `aitbc market {hint}` for this offer"
    error(msg)
    raise click.Abort()


def _offer_listed_minimum(offer: dict[str, Any]) -> Decimal | None:
    """Listed minimum the market service enforces for one paid job."""
    try:
        price = Decimal(str(offer.get("price", 0)))
    except (InvalidOperation, ValueError):
        return None
    if not price.is_finite() or price <= 0:
        return None
    # The market service floors every unit at one billed unit when no rental
    # length exists in the job payload. The metered CLI runners have no such
    # length field, so one unit is their floor too.
    return price


def _lock_amount_respecting_offer_minimum(offer: dict[str, Any], estimated_cost: Decimal) -> Decimal:
    """Raise a metered estimate to the offer floor before registration/lock."""
    floor = _offer_listed_minimum(offer)
    if floor is not None and estimated_cost < floor:
        info(f"Raising escrow lock to the offer's listed minimum: {floor:.8f} AIT")
        return floor
    return estimated_cost


def _record_job_on_chain(config: Any, job_data: dict[str, Any], private_key: str) -> str | None:
    """Submit the ``software_job`` proof-of-work record and return its transaction hash.

    ``/rpc/transactions/market`` requires a secp256k1 signature on every action —
    the V23-90 unsigned-offer exemption is closed. This record included must be
    signed or it is refused with 403 "Signature required". The job commands once
    built this record unsigned, caught the refusal, warned, and released the escrow
    anyway -- so no ``software_job`` has ever reached the chain, and the only
    symptom was a warning line.

    ``sign_transaction_data`` is the shared signer, and it mirrors the node verifier's
    canonical encoding: same excluded fields, same sorted separator-free JSON. A copy of
    the format here would be easy to almost match, and a near miss is another silent 403.

    A failure is deliberately still non-fatal. By this point the work is done and the
    buyer has already paid, so the caller must go on to release the escrow; the record is
    proof of work, not the settlement itself.
    """
    try:
        job_data["signature"] = sign_transaction_data(job_data, private_key)
        hub_host = config.hub_discovery_url or "hub.aitbc.invalid"
        hub_url = normalize_hub_base(hub_host) or hub_host
        client = AITBCHTTPClient(base_url=hub_url, timeout=10)
        try:
            job_tx_hash: str | None = client.post("/rpc/transactions/market", json=job_data).get("transaction_hash")
        except _JOBS_ERRORS as e:
            # The nonce read is sealed-state only: the escrow lock can still be
            # pending in the mempool at nonce N when this record also claims N.
            # Only the occupied-slot refusal gets one re-signed retry at N+1 —
            # any other 400 is a payload problem a bumped nonce cannot fix.
            detail = http_error_detail(e) or str(e)
            if http_response_status(e) == 400 and "already occupied" in detail:
                job_data["nonce"] = int(job_data.get("nonce", 0)) + 1
                job_data.pop("signature", None)
                job_data["signature"] = sign_transaction_data(job_data, private_key)
                job_tx_hash = client.post("/rpc/transactions/market", json=job_data).get("transaction_hash")
            else:
                raise
        info(f"Job recorded on-chain: {job_tx_hash}")
        return job_tx_hash
    except _JOBS_ERRORS as e:
        warning(f"Failed to record job on-chain: {e} — continuing with escrow release")
        return None


def _resolve_offer_from_market(http_client: AITBCHTTPClient, offer_id_or_plugin_id: str) -> dict[str, Any] | None:
    """Resolve an offer from the market service by offer_id or plugin_id."""
    try:
        result = http_client.get("/v1/market/offer")
        offers = result.get("offers", []) if result else []
    # market probe failure means the offer is unresolved
    except Exception as e:  # noqa: BLE001
        logger.debug("market offer lookup failed: %s", type(e).__name__)
        return None

    # First pass: exact offer_id match.
    for offer in offers:
        if offer.get("offer_id") == offer_id_or_plugin_id:
            return cast(dict[str, Any], offer)

    # Second pass: plugin_id match.
    for offer in offers:
        if offer.get("plugin_id") == offer_id_or_plugin_id:
            return cast(dict[str, Any], offer)

    # Third pass: derive plugin_id from service_type-model and match.
    for offer in offers:
        st = offer.get("service_type", "")
        model = offer.get("model", "")
        if _compute_plugin_id(st, model) == offer_id_or_plugin_id:
            return cast(dict[str, Any], offer)

    return None


def _resolve_offer_from_blockchain(http_client: AITBCHTTPClient, offer_id_or_plugin_id: str) -> dict[str, Any] | None:
    """Resolve an offer from on-chain GPU_MARKET transactions."""
    try:
        # Server-side type filter: an unfiltered newest-N window drops
        # old-but-active offers once the chain outgrows it (#2310 — same
        # defect class as the market list fallback, #2307).
        result = http_client.get_json("/rpc/transactions", params={"transaction_type": "GPU_MARKET", "limit": 500})
    # chain probe failure means the offer is unresolved
    except Exception as e:  # noqa: BLE001
        logger.debug("blockchain offer lookup failed: %s", type(e).__name__)
        return None

    if isinstance(result, dict):
        return None

    for tx in result:
        if not isinstance(tx, dict):
            continue
        payload = tx.get("payload", {})
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                continue
        if payload.get("action") != "software_offer":
            continue
        if payload.get("offer_id") == offer_id_or_plugin_id:
            return cast(dict[str, Any], payload)
        st = payload.get("service_type", "")
        model = payload.get("model", "")
        if _compute_plugin_id(st, model) == offer_id_or_plugin_id:
            return cast(dict[str, Any], payload)
    return None


def _resolve_offer(ctx, offer_id_or_plugin_id: str) -> dict[str, Any]:
    """Resolve an offer by on-chain offer_id or market plugin_id."""
    config = get_config()
    hub_host = config.hub_discovery_url or "hub.aitbc.invalid"
    hub_url = normalize_hub_base(hub_host) or hub_host
    http_client = AITBCHTTPClient(base_url=hub_url, timeout=15)

    # Prefer the market service, which has the liveliest view and plugin_id.
    offer = _resolve_offer_from_market(http_client, offer_id_or_plugin_id)
    if offer:
        return offer

    # Fall back to on-chain transactions.
    offer = _resolve_offer_from_blockchain(http_client, offer_id_or_plugin_id)
    if offer:
        return offer

    error(f"Offer '{offer_id_or_plugin_id}' not found on hub")
    raise click.Abort()


def _shop_offer_fields(offer: dict[str, Any]) -> dict[str, Any]:
    """Normalize a resolved offer/bid payload to the fields a shop token needs."""
    service_type = str(offer.get("service_type") or "")
    model = str(offer.get("model") or "")
    plugin_id = str(offer.get("plugin_id") or "") or _compute_plugin_id(service_type, model)
    return {
        "offer_id": str(offer.get("offer_id") or ""),
        "plugin_id": plugin_id,
        "model": model,
    }


def _shop_gate_offer(
    *,
    offer_id: str | None = None,
    provider_address: str | None = None,
    service_type: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Resolve the offer a shop-gate token must name (#4450).

    ``GET /v1/market/access/{key}`` answers ``provider_address``,
    ``service_type`` and ``model`` from the job offer's ``SoftwareService``
    row — a registration carrying no offer mints a token the gate 403s
    after the buyer's escrow locked. An explicitly named ``offer_id``
    resolves through the same market→chain lookup ``market run`` uses; a
    bare provider+service_type pair finds the provider's live listing
    (``GET /v1/market/offer``), keeping only exact canonical
    provider-address/node-id matches (#4464 — a foreign provider's listing
    would mint a token the escrow's provider cannot serve). Returns ``{}``
    when nothing resolves — the
    registration then carries no offer and the market's 422 is the honest
    refusal.
    """
    config = get_config()
    hub_host = config.hub_discovery_url or "hub.aitbc.invalid"
    hub_url = normalize_hub_base(hub_host) or hub_host
    http_client = AITBCHTTPClient(base_url=hub_url, timeout=15)

    if offer_id:
        offer = _resolve_offer_from_market(http_client, offer_id) or _resolve_offer_from_blockchain(http_client, offer_id)
        if offer:
            return _shop_offer_fields(offer)
        # Unresolved here still rides the raw id — the market's
        # _require_known_offer validates it and the #4450 check refuses
        # offers with no local service row, so a bogus id fails loudly.
        return {"offer_id": str(offer_id)}

    if not (provider_address and service_type):
        return {}
    return _provider_listing_offer(http_client, provider_address, service_type, model)


def _fetch_offer_listing(
    http_client: AITBCHTTPClient,
    service_type: str,
    *,
    provider: str | None = None,
) -> list[dict[str, Any]] | None:
    """``GET /v1/market/offer`` offers list, or ``None`` when unreachable —
    token registration degrades to no offer either way."""
    params: dict[str, str] = {"service_type": service_type}
    if provider:
        params["provider"] = provider
    try:
        result = http_client.get("/v1/market/offer", params=params)
    except _JOBS_ERRORS as e:
        logger.debug("shop-gate offer lookup failed: %s", type(e).__name__)
        return None
    offers = result.get("offers", []) if isinstance(result, dict) else []
    return [o for o in offers if isinstance(o, dict)]


def _offer_belongs_to_provider(offer: dict[str, Any], want: str, service_type: str) -> bool:
    """#4464: exact canonical provider_address or node_id match on an active
    listing for ``service_type`` — a foreign provider's offer would mint a
    token the escrow's provider cannot serve (gate 403 after the lock)."""
    if str(offer.get("service_type") or "") != service_type:
        return False
    if str(offer.get("status") or "active") not in ("", "active"):
        return False
    op = str(offer.get("provider_address") or "")
    nid = str(offer.get("node_id") or "")
    return canonical_address(op) == want or canonical_address(nid) == want


def _provider_listing_offer(
    http_client: AITBCHTTPClient,
    provider_address: str,
    service_type: str,
    model: str | None,
) -> dict[str, Any]:
    """Pick the provider's OWN live listing for ``service_type`` from
    ``GET /v1/market/offer`` — exact canonical provider_address or node_id
    match only, then exact model, then deterministic plugin_id. ``{}`` when
    the catalog is unreachable or the provider lists nothing: a foreign
    provider's offer would mint a token naming a service the escrow's
    provider cannot serve — the gate 403s after the lock (#4464)."""
    offers = _fetch_offer_listing(http_client, service_type, provider=canonical_address(provider_address))
    if offers is None:
        return {}
    if not offers:
        # The server-side provider= filter is a case-sensitive substring
        # match (#2553) — a case difference between the caller's address and
        # the stored row must not hide the provider's own listings. Refetch
        # unfiltered; the strict client-side match below still decides.
        offers = _fetch_offer_listing(http_client, service_type)
        if offers is None:
            return {}
    want = canonical_address(provider_address)
    candidates = [offer for offer in offers if _offer_belongs_to_provider(offer, want, service_type)]
    if not candidates:
        return {}

    # Exact model first, then deterministic plugin_id.
    def _rank(offer: dict[str, Any]) -> tuple[int, str]:
        model_hit = 0 if (model and str(offer.get("model") or "") == model) else 1
        return (model_hit, str(offer.get("plugin_id") or ""))

    candidates.sort(key=_rank)
    return _shop_offer_fields(candidates[0])


def _track_coordinator_job(
    ctx: click.Context,
    job_id: str,
    offer: dict[str, Any],
    wallet_address: str,
    provider_address: str,
    actual_cost: Decimal,
    service_type: str,
    result_hash: str = "",
) -> dict[str, Any] | None:
    """Create a lightweight coordinator job record for a direct market-run job."""
    if not ctx.obj:
        return None
    config = get_config()
    # #2246: explicit --api-key > stored `auth login` credential > config.api_key.
    auth_kwargs = auth_client_kwargs(ctx.obj.get("api_key"), getattr(config, "api_key", None))
    if not auth_kwargs:
        warning("Job tracking skipped: no client token. Run `aitbc auth login --wallet <name>` first.")
        return None
    coord_url = config.coordinator_api_url or "http://localhost:8203"
    if coord_url.endswith("/v1"):
        coord_url = coord_url[:-3]
    coord_url = coord_url.rstrip("/")

    payload: dict[str, Any] = {
        "type": service_type,
        "model": offer.get("model", ""),
        "source": "market_run",
        "market_job_id": job_id,
        "offer_id": offer.get("offer_id", ""),
        "result_hash": result_hash,
        "actual_cost_ait": str(round(actual_cost, 6)),
        "buyer_address": wallet_address,
        "provider_address": provider_address or wallet_address,
    }
    job_data = {
        "payload": payload,
        "constraints": {},
        "ttl_seconds": 86400,
        "payment_amount": 0,
        "payment_currency": "AITBC",
        "buyer_address": wallet_address,
        "provider_address": provider_address or wallet_address,
    }

    try:
        client = AITBCHTTPClient(base_url=coord_url, timeout=10, **auth_kwargs)
        result = client.post("/v1/jobs", json=job_data)
        info(f"Tracked market-run job with coordinator: {result.get('job_id')}")
        return result
    except _JOBS_ERRORS as e:
        warning(f"Failed to track market-run job with coordinator: {e}")
        return None


def _require_sealed_escrow_lock(ctx: click.Context, config: Any, job_id: str, contract_id: str | None) -> None:
    """Refuse to call a paid shop before its ESCROW_LOCK is visible as sealed."""
    if _wait_for_escrow_lock_sealed(config, job_id):
        return
    _refund_orphaned_escrow(ctx, job_id, contract_id)
    error(f"Escrow lock for job {job_id} did not seal in time; the paid shop call was not attempted")
    raise click.Abort()


def _run_ollama(
    ctx: click.Context,
    offer: dict[str, Any],
    prompt: str,
    wallet_address: str,
    private_key: str,
    max_tokens: int,
    stream: bool,
    output_format: str,
    track: bool = False,
    node_wallet: str | None = None,
    buyer_agent_id: str | None = None,
    provider_agent_id: str | None = None,
) -> None:
    """Run an Ollama inference job against a software offer and pay metered escrow."""
    _require_offer_service_type(offer, "ollama")
    config = get_config()
    get_chain_id()

    service_type = offer.get("service_type", "")
    model = offer.get("model", "")
    price = Decimal(str(offer.get("price", 0)))
    price_unit = offer.get("price_unit", "per_1k_tokens")
    provider_address = offer.get("provider_address", "")

    info(f"Offer: {service_type} — {model} at {price} AIT/{price_unit}")
    info(f"Provider: {provider_address}")

    # Resolve and validate the Ollama endpoint BEFORE locking escrow —
    # rejecting an unsafe scheme after _escrow_create would strand the lock.
    # Customers always reach the public endpoint.
    ollama_endpoint = offer.get("public_endpoint") or offer.get("endpoint") or "http://localhost:11434"
    if not ollama_endpoint.startswith(("http://", "https://")):
        error(f"Rejecting offer with unsafe endpoint scheme: {ollama_endpoint}")
        raise click.Abort()
    ollama_base = ollama_endpoint.rstrip("/")

    # Lock escrow upfront (estimated max cost)
    estimated_tokens = max_tokens
    estimated_cost = (Decimal(estimated_tokens) / 1000) * price
    job_id = _new_sw_job_id()
    info(f"Locking escrow: ~{estimated_cost:.8f} AIT (est. {estimated_tokens} tokens)")
    buyer, provider, buyer_agent_id, provider_agent_id = _escrow_parties_for_market_run(
        ctx, wallet_address, provider_address, buyer_agent_id, provider_agent_id
    )
    escrow_amount = _lock_amount_respecting_offer_minimum(offer, estimated_cost)
    shop_headers = _paid_shop_headers(ctx, job_id, offer, buyer, provider, "ollama", escrow_amount)
    contract_id = _escrow_create(
        ctx,
        job_id,
        buyer,
        provider,
        escrow_amount,
        config,
        private_key=private_key,
        node_wallet=node_wallet,
        buyer_agent_id=buyer_agent_id,
        provider_agent_id=provider_agent_id,
    )
    _require_sealed_escrow_lock(ctx, config, job_id, contract_id)

    # Run inference via Ollama
    payload = json.dumps({"model": model, "prompt": prompt, "stream": False, "options": {"num_predict": max_tokens}}).encode()
    req = urllib.request.Request(
        f"{ollama_base}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json", **shop_headers},
        method="POST",
    )
    info("Running inference...")
    t_start = datetime.now()
    # URL validated
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # nosec B310
            resp_data = _read_response_json_capped(resp, "Ollama")
    except BaseException:
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        raise
    elapsed = (datetime.now() - t_start).total_seconds()

    if not isinstance(resp_data, dict):
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error("Ollama returned a non-object JSON response")
        raise click.Abort()
    response_text = resp_data.get("response", "")
    if not isinstance(response_text, str):
        response_text = str(response_text)
    tokens_used = resp_data.get("eval_count", len(response_text.split()) * 2)
    # #4045: per_1k_tokens prices prompt + completion tokens — mirror the
    # server-side meter, which sums eval_count + prompt_eval_count. Only a
    # real integer eval_count gets the prompt addend; a malformed value
    # keeps propagating so the caller's error path still fires.
    prompt_count = resp_data.get("prompt_eval_count")
    if isinstance(tokens_used, int) and isinstance(prompt_count, int):
        tokens_used += prompt_count
    actual_cost = (_provider_billing_decimal(ctx, job_id, contract_id, tokens_used, "eval_count") / 1000) * price

    info(f"Done in {elapsed:.2f}s — {tokens_used} tokens — actual cost: {actual_cost:.8f} AIT")
    click.echo(f"\n{response_text}\n")

    # #2365: metered escrow now settles server-side — the provider daemon
    # attested the billed usage to the market service, which releases the
    # priced actual (not the locked estimate) once the job's acceptance
    # window lapses. The buyer relay cannot name a partial amount (#1912),
    # so no client-side release is attempted here; `market escrow release`
    # stays the manual recovery path.
    info(
        f"Metered escrow settles server-side from the provider's attested billing "
        f"(~{actual_cost:.8f} AIT of the locked estimate). "
        f"Manual path: `aitbc market escrow release --job-id {job_id}`"
    )

    output(
        {
            "job_id": job_id,
            "offer_id": offer.get("offer_id"),
            "model": model,
            "tokens_used": tokens_used,
            "elapsed_seconds": round(elapsed, 2),
            "actual_cost_ait": str(round(actual_cost, 6)),
            "contract_id": contract_id,
        },
        output_format,
    )
    if track:
        result_hash = hashlib.sha256(response_text.encode()).hexdigest()[:32]
        _track_coordinator_job(ctx, job_id, offer, wallet_address, provider_address, actual_cost, service_type, result_hash)


def _release_metered_escrow(
    ctx: click.Context,
    config,
    job_id: str,
    contract_id: str | None,
    actual_cost: Decimal,
    provider_address: str,
    job_tx_hash: str | None = None,
) -> None:
    """Note the server-side metered settlement; the buyer never releases (#2365).

    The provider daemon attested the billed usage to the market service,
    which releases the priced actual once the job's acceptance window
    lapses. The buyer relay cannot name a partial amount (#1912), so this
    used to 400 and strand the escrow; `market escrow release` remains the
    manual recovery path.
    """
    del ctx, config, contract_id, provider_address, job_tx_hash  # settlement is server-side now
    info(
        f"Metered escrow settles server-side from the provider's attested billing "
        f"(~{actual_cost:.8f} AIT). Manual path: `aitbc market escrow release --job-id {job_id}`"
    )


def _software_job_tx_hash(
    config,
    *,
    job_id: str,
    offer_id: str,
    wallet_address: str,
    provider_address: str,
    result_hash: str,
    duration_minutes,
    actual_cost: Decimal,
    private_key: str,
    chain_id,
) -> str | None:
    """Post the software_job proof-of-work TX; None when there is no result hash."""
    if not result_hash:
        return None
    job_data = {
        "from": wallet_address,
        "to": "0x0000000000000000000000000000000000000000",
        "amount": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": get_next_nonce(wallet_address),
        "type": "GPU_MARKET",
        "chain_id": chain_id,
        "payload": {
            "action": "software_job",
            "job_id": job_id,
            "offer_id": offer_id,
            "buyer_address": wallet_address,
            "provider_address": provider_address or wallet_address,
            "result_hash": result_hash,
            "actual_duration_minutes": float(round(duration_minutes, 4)),
            "actual_cost": str(round(actual_cost, 6)),
            "status": "completed",
            "completed_at": datetime.now().isoformat(),
        },
    }
    return _record_job_on_chain(config, job_data, private_key)


def _wav_duration_seconds(audio_file: str) -> float | None:
    """Stdlib duration probe for PCM wav files; ``None`` when unreadable."""
    try:
        with wave.open(audio_file, "rb") as wav:
            rate = wav.getframerate()
            if not rate:
                return None
            return wav.getnframes() / float(rate)
    except (OSError, EOFError, wave.Error):
        return None


def _audio_duration_seconds(audio_file: str) -> float | None:
    """Audio duration in seconds; ``None`` when no probe can read the file.

    ffprobe is the primary probe; hosts without ffmpeg fall back to the
    stdlib ``wave`` reader for PCM wav. ``None`` — not 0.0 — lets the
    caller warn: a silent 0.0 printed ``Audio duration: 0.00 min`` and
    locked a zero estimate with no hint the probe had failed (#4737).
    """

    try:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                audio_file,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        duration = float(probe.stdout.strip() or 0)
        if duration > 0:
            return duration
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, RuntimeError):
        logger.debug("ffprobe duration probe failed", exc_info=True)
    return _wav_duration_seconds(audio_file)


def _whisper_multipart_body(audio_file: str, audio_bytes: bytes, language: str | None, task: str):
    """Build the multipart/form-data body for the Whisper /transcribe call."""
    filename = os.path.basename(audio_file)
    boundary = b"----WhisperBoundary"
    body = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="' + filename.encode() + b'"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n" + audio_bytes + b"\r\n"
    )
    if language:
        body += b"--" + boundary + b'\r\nContent-Disposition: form-data; name="language"\r\n\r\n' + language.encode() + b"\r\n"
    body += b"--" + boundary + b'\r\nContent-Disposition: form-data; name="task"\r\n\r\n' + task.encode() + b"\r\n"
    body += b"--" + boundary + b"--\r\n"
    return body, boundary.decode()


def _post_whisper_audio(
    ctx: click.Context,
    job_id: str,
    contract_id: str | None,
    whisper_transcribe_url: str,
    audio_file: str,
    audio_bytes: bytes,
    language: str | None,
    task: str,
    shop_headers: dict[str, str],
):
    """POST the audio to Whisper; refunds the orphaned escrow on any failure."""
    import urllib.request as _urllib

    body, boundary = _whisper_multipart_body(audio_file, audio_bytes, language, task)
    req = _urllib.Request(
        whisper_transcribe_url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            **shop_headers,
        },
    )
    # endpoint scheme validated
    try:
        with _urllib.urlopen(req, timeout=300) as resp:  # nosec B310
            return _read_response_json_capped(resp, "Whisper")
    except BaseException:
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        raise


def _whisper_transcript_output(fmt: str, resp_data: dict[str, Any]) -> None:
    """Print the transcript in the requested format."""
    transcript = resp_data.get("text", "")
    if fmt == "text":
        click.echo(f"\n{transcript}\n")
    elif fmt == "srt":
        try:
            for i, seg in enumerate(resp_data.get("segments", []), 1):

                def _ts(s):
                    return f"{int(s // 3600):02d}:{int((s % 3600) // 60):02d}:{s % 60:06.3f}".replace(".", ",")

                click.echo(f"{i}\n{_ts(seg['start'])} --> {_ts(seg['end'])}\n{seg['text']}\n")
        except (KeyError, TypeError, ValueError):
            warning("Provider returned malformed SRT segments — skipping transcript formatting")
    elif fmt == "json":
        click.echo(json.dumps(resp_data, indent=2))


def _run_whisper(
    ctx: click.Context,
    offer: dict[str, Any],
    audio_file: str,
    wallet_address: str,
    private_key: str,
    language: str | None,
    task: str,
    fmt: str,
    output_format: str,
    track: bool = False,
    node_wallet: str | None = None,
    buyer_agent_id: str | None = None,
    provider_agent_id: str | None = None,
) -> None:
    """Transcribe audio using a Whisper software offer and pay metered escrow."""
    _require_offer_service_type(offer, "whisper")
    config = get_config()
    chain_id = get_chain_id()

    price = Decimal(str(offer.get("price", 0)))
    price_unit = offer.get("price_unit", "per_audio_min")
    provider_address = offer.get("provider_address", "")
    model = offer.get("model", "base")
    offer_id = offer.get("offer_id", "")

    whisper_endpoint = offer.get("public_endpoint") or offer.get("endpoint") or "http://localhost:8110"
    if not whisper_endpoint.startswith(("http://", "https://")):
        error(f"Rejecting offer with unsafe endpoint scheme: {whisper_endpoint}")
        raise click.Abort()
    whisper_base = whisper_endpoint.rstrip("/").removesuffix("/transcribe")
    whisper_transcribe_url = whisper_base + "/transcribe"
    info(f"Offer: whisper/{model} at {price} AIT/{price_unit} — provider {provider_address}")
    info(f"Whisper endpoint: {whisper_transcribe_url}")

    # Read the input file BEFORE locking escrow — a missing/unreadable file
    # must fail before funds are locked, not leak the escrow afterwards.
    _checked_input_size(audio_file, _WHISPER_UPLOAD_MAX_BYTES, "Whisper")
    with open(audio_file, "rb") as af:
        audio_bytes = af.read()

    # Get audio duration for upfront escrow estimate
    duration_seconds = _audio_duration_seconds(audio_file)
    duration_unknown = duration_seconds is None
    if duration_seconds is None:
        warning("Could not probe audio duration (ffprobe missing?) — estimate uses 0 min; the offer minimum still applies")
        duration_seconds = 0.0
    duration_minutes = duration_seconds / 60
    estimated_cost = Decimal(str(duration_minutes)) * price if price_unit == "per_audio_min" else price

    job_id = _new_sw_job_id()
    duration_label = "unknown" if duration_unknown else f"{duration_minutes:.2f}"
    info(f"Audio duration: {duration_label} min — locking escrow: ~{estimated_cost:.8f} AIT")
    buyer, provider, buyer_agent_id, provider_agent_id = _escrow_parties_for_market_run(
        ctx, wallet_address, provider_address, buyer_agent_id, provider_agent_id
    )
    escrow_amount = _lock_amount_respecting_offer_minimum(offer, estimated_cost)
    shop_headers = _paid_shop_headers(ctx, job_id, offer, buyer, provider, "whisper", escrow_amount)
    contract_id = _escrow_create(
        ctx,
        job_id,
        buyer,
        provider,
        escrow_amount,
        config,
        private_key=private_key,
        node_wallet=node_wallet,
        buyer_agent_id=buyer_agent_id,
        provider_agent_id=provider_agent_id,
    )
    _require_sealed_escrow_lock(ctx, config, job_id, contract_id)

    # Submit audio to Whisper service
    info("Sending audio to Whisper service...")
    t_start = datetime.now()
    resp_data = _post_whisper_audio(
        ctx, job_id, contract_id, whisper_transcribe_url, audio_file, audio_bytes, language, task, shop_headers
    )

    elapsed = (datetime.now() - t_start).total_seconds()
    if not isinstance(resp_data, dict):
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error("Whisper service returned a non-object JSON response")
        raise click.Abort()
    actual_duration_minutes = _provider_billing_decimal(
        ctx, job_id, contract_id, resp_data.get("duration_minutes", duration_minutes), "duration_minutes"
    )
    actual_cost = actual_duration_minutes * price if price_unit == "per_audio_min" else price
    result_hash = resp_data.get("result_hash", "")

    info(f"Done in {elapsed:.1f}s — {resp_data.get('duration_seconds', 0):.1f}s audio — actual cost: {actual_cost:.8f} AIT")

    # Post software_job TX as proof of work
    job_tx_hash = _software_job_tx_hash(
        config,
        job_id=job_id,
        offer_id=offer_id,
        wallet_address=wallet_address,
        provider_address=provider_address,
        result_hash=result_hash,
        duration_minutes=actual_duration_minutes,
        actual_cost=actual_cost,
        private_key=private_key,
        chain_id=chain_id,
    )

    # Print transcript
    _whisper_transcript_output(fmt, resp_data)

    # Release metered escrow with job TX hash as proof
    _release_metered_escrow(ctx, config, job_id, contract_id, actual_cost, provider_address, job_tx_hash)

    output(
        {
            "job_id": job_id,
            "offer_id": offer_id,
            "model": model,
            "language": resp_data.get("language"),
            "duration_minutes": float(round(actual_duration_minutes, 4)),
            "actual_cost_ait": str(round(actual_cost, 6)),
            "elapsed_seconds": round(elapsed, 2),
            "contract_id": contract_id,
        },
        output_format,
    )
    if track:
        _track_coordinator_job(ctx, job_id, offer, wallet_address, provider_address, actual_cost, "whisper", result_hash)


def _run_ffmpeg(
    ctx: click.Context,
    offer: dict[str, Any],
    input_file: str,
    wallet_address: str,
    private_key: str,
    output_container: str,
    codec: str,
    resolution: str,
    bitrate: str,
    output_format: str,
    track: bool = False,
    node_wallet: str | None = None,
    buyer_agent_id: str | None = None,
    provider_agent_id: str | None = None,
) -> None:
    """Process video using an FFmpeg software offer and pay metered escrow."""
    _require_offer_service_type(offer, "ffmpeg")
    import urllib.request as _urllib

    config = get_config()
    chain_id = get_chain_id()

    price = Decimal(str(offer.get("price", 0)))
    price_unit = offer.get("price_unit", "per_processing_hour")
    provider_address = offer.get("provider_address", "")
    model = offer.get("model", "default")
    offer_id = offer.get("offer_id", "")

    info(f"Offer: {offer.get('service_type', 'ffmpeg')}/{model} at {price} AIT/{price_unit} — provider {provider_address}")
    info(f"Input file: {input_file}")

    ffmpeg_endpoint = offer.get("public_endpoint") or offer.get("endpoint") or "http://localhost:8230"
    if not ffmpeg_endpoint.startswith(("http://", "https://")):
        error(f"Rejecting offer with unsafe endpoint scheme: {ffmpeg_endpoint}")
        raise click.Abort()
    ffmpeg_base = ffmpeg_endpoint.rstrip("/").removesuffix("/process")
    ffmpeg_process_url = ffmpeg_base + "/process"
    info(f"FFmpeg endpoint: {ffmpeg_process_url}")

    # Read the input file BEFORE locking escrow — a missing/unreadable file
    # must fail before funds are locked, not leak the escrow afterwards.
    _checked_input_size(input_file, _FFMPEG_UPLOAD_MAX_BYTES, "FFmpeg")
    with open(input_file, "rb") as af:
        video_bytes = af.read()

    # Estimate cost (assume 6 min default if unknown)
    estimated_hours = Decimal("0.1")
    estimated_cost = estimated_hours * price if price_unit == "per_processing_hour" else price
    info(f"Estimated duration: {estimated_hours:.2f} hours — locking escrow: ~{estimated_cost:.8f} AIT")

    job_id = _new_sw_job_id()
    buyer, provider, buyer_agent_id, provider_agent_id = _escrow_parties_for_market_run(
        ctx, wallet_address, provider_address, buyer_agent_id, provider_agent_id
    )
    escrow_amount = _lock_amount_respecting_offer_minimum(offer, estimated_cost)
    shop_headers = _paid_shop_headers(ctx, job_id, offer, buyer, provider, "ffmpeg", escrow_amount)
    contract_id = _escrow_create(
        ctx,
        job_id,
        buyer,
        provider,
        escrow_amount,
        config,
        private_key=private_key,
        node_wallet=node_wallet,
        buyer_agent_id=buyer_agent_id,
        provider_agent_id=provider_agent_id,
    )
    _require_sealed_escrow_lock(ctx, config, job_id, contract_id)

    # Submit video to FFmpeg service
    info("Sending video to FFmpeg service...")
    t_start = datetime.now()
    filename = os.path.basename(input_file)
    boundary = b"----FFmpegBoundary"
    body = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="' + filename.encode() + b'"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n" + video_bytes + b"\r\n"
    )
    body += (
        b"--"
        + boundary
        + b'\r\nContent-Disposition: form-data; name="output_format"\r\n\r\n'
        + output_container.encode()
        + b"\r\n"
    )
    body += b"--" + boundary + b'\r\nContent-Disposition: form-data; name="codec"\r\n\r\n' + codec.encode() + b"\r\n"
    body += b"--" + boundary + b'\r\nContent-Disposition: form-data; name="resolution"\r\n\r\n' + resolution.encode() + b"\r\n"
    body += b"--" + boundary + b'\r\nContent-Disposition: form-data; name="bitrate"\r\n\r\n' + bitrate.encode() + b"\r\n"
    body += b"--" + boundary + b"--\r\n"

    req = _urllib.Request(
        ffmpeg_process_url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
            **shop_headers,
        },
    )
    # endpoint scheme validated
    try:
        # #3761: outwait the service's worst case (ffmpeg 3600s + probes +
        # IPFS add/pin ≈ 4950s) — 3600 used to abandon calls the provider
        # was still running and billing. Still under the 7200s job TTL.
        with _urllib.urlopen(req, timeout=5400) as resp:  # nosec B310
            resp_data = _read_response_json_capped(resp, "FFmpeg")
    except BaseException:
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        raise

    elapsed = (datetime.now() - t_start).total_seconds()
    if not isinstance(resp_data, dict):
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error("FFmpeg service returned a non-object JSON response")
        raise click.Abort()
    actual_hours = _provider_billing_decimal(
        ctx, job_id, contract_id, resp_data.get("processing_time_hours", estimated_hours), "processing_time_hours"
    )
    actual_cost = actual_hours * price if price_unit == "per_processing_hour" else price
    result_hash = resp_data.get("result_hash", "")

    info(f"Done in {elapsed:.1f}s — {actual_hours:.4f} hours processing — actual cost: {actual_cost:.8f} AIT")
    info(f"Output CID: {resp_data.get('output_cid') or resp_data.get('output_path')}")

    # Post software_job TX as proof of work
    if result_hash:
        job_data = {
            "from": wallet_address,
            "to": "0x0000000000000000000000000000000000000000",
            "amount": 0,
            "fee": DEFAULT_TX_FEE_UNITS,
            "nonce": get_next_nonce(wallet_address),
            "type": "GPU_MARKET",
            "chain_id": chain_id,
            "payload": {
                "action": "software_job",
                "job_id": job_id,
                "offer_id": offer_id,
                "buyer_address": wallet_address,
                "provider_address": provider_address or wallet_address,
                "result_hash": result_hash,
                "actual_processing_hours": float(round(actual_hours, 4)),
                "actual_cost": str(round(actual_cost, 6)),
                "status": "completed",
                "completed_at": datetime.now().isoformat(),
            },
        }
        _record_job_on_chain(config, job_data, private_key)

    # #2365: metered escrow settles server-side from the provider's
    # attested billing — the buyer relay cannot name a partial amount
    # (#1912). `market escrow release` stays the manual recovery path.
    info(
        f"Metered escrow settles server-side from the provider's attested billing "
        f"(~{actual_cost:.8f} AIT). Manual path: `aitbc market escrow release --job-id {job_id}`"
    )

    output(
        {
            "job_id": job_id,
            "offer_id": offer_id,
            "input_file": input_file,
            "output_cid": resp_data.get("output_cid") or resp_data.get("output_path"),
            "processing_hours": float(round(actual_hours, 4)),
            "actual_cost_ait": str(round(actual_cost, 6)),
            "elapsed_seconds": round(elapsed, 2),
            "contract_id": contract_id,
        },
        output_format,
    )
    if track:
        _track_coordinator_job(ctx, job_id, offer, wallet_address, provider_address, actual_cost, "ffmpeg", result_hash)


def _hermes_estimated_cost(price: Decimal, price_unit: str, max_time: int) -> Decimal:
    """Upfront escrow estimate from the buyer's chosen max_time."""
    if price_unit == "per_minute":
        estimated_minutes = Decimal(str(max_time)) / Decimal("60")
        return price * estimated_minutes
    if price_unit == "per_processing_hour":
        estimated_hours = Decimal(str(max_time)) / Decimal("3600")
        return price * estimated_hours
    return price


def _trust_hired_offer_host(endpoint: str) -> None:
    """Treat the hired offer's exact service host as consented credential target."""
    host = urlparse(endpoint).hostname
    if host:
        add_trusted_api_key_host(host)


def _post_hermes_run(
    ctx, job_id: str, contract_id: str | None, hermes_base: str, prompt: str, max_time: int, shop_headers: dict[str, str]
):
    """POST the prompt to the Hermes /run endpoint; refunds escrow on failure."""
    http_client = AITBCHTTPClient(base_url=hermes_base, timeout=max_time + 10)
    try:
        return http_client.post(
            "/run",
            json={"prompt": prompt, "max_time": max_time},
            headers=shop_headers,
        )
    except BaseException:
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        raise


def _hermes_billed_duration(
    ctx, job_id: str, contract_id: str | None, resp_data: dict, elapsed: float, max_time: int
) -> Decimal:
    """Provider-reported duration for billing, clamped to [0, max_time] minutes."""
    duration_minutes = _provider_billing_decimal(
        ctx, job_id, contract_id, resp_data.get("duration_minutes", elapsed / 60), "duration_minutes"
    )
    # HERMES-IPFS-DEPTH2-1 (#1633): duration_minutes is shop-reported over a
    # plain-HTTP endpoint — clamp billing input to [0, max_time] so a malicious
    # or MITM'd provider cannot inflate the charge past the locked escrow.
    max_duration_minutes = Decimal(str(max_time)) / Decimal("60")
    if duration_minutes < 0 or duration_minutes > max_duration_minutes:
        warning(
            f"Provider reported implausible duration {duration_minutes} min "
            f"(max {max_duration_minutes} min) — clamping for billing"
        )
        duration_minutes = min(max(duration_minutes, Decimal("0")), max_duration_minutes)
    return duration_minutes


def _hermes_actual_cost(price: Decimal, price_unit: str, duration_minutes: Decimal) -> Decimal:
    if price_unit == "per_minute":
        return price * duration_minutes
    if price_unit == "per_processing_hour":
        return price * (duration_minutes / Decimal("60"))
    return price


def _run_hermes(
    ctx: click.Context,
    offer: dict[str, Any],
    prompt: str,
    max_time: int,
    wallet_address: str,
    private_key: str,
    output_format: str,
    track: bool = False,
    node_wallet: str | None = None,
    buyer_agent_id: str | None = None,
    provider_agent_id: str | None = None,
) -> None:
    """Run a one-shot Hermes Agent prompt via a software offer and pay metered escrow."""
    _require_offer_service_type(offer, "hermes")
    config = get_config()
    chain_id = get_chain_id()

    price = Decimal(str(offer.get("price", 0)))
    price_unit = offer.get("price_unit", "per_minute")
    provider_address = offer.get("provider_address", "")
    model = offer.get("model", "default")
    offer_id = offer.get("offer_id", "")

    hermes_endpoint = offer.get("public_endpoint") or offer.get("endpoint") or "http://localhost:8270"
    if not hermes_endpoint.startswith(("http://", "https://")):
        error(f"Rejecting offer with unsafe endpoint scheme: {hermes_endpoint}")
        raise click.Abort()
    hermes_base = hermes_endpoint.rstrip("/").removesuffix("/run")
    hermes_run_url = hermes_base + "/run"
    info(f"Offer: hermes/{model} at {price} AIT/{price_unit} — provider {provider_address}")
    info(f"Hermes endpoint: {hermes_run_url}")

    # Estimate cost from the buyer's chosen max_time.
    estimated_cost = _hermes_estimated_cost(price, price_unit, max_time)
    info(f"Max time: {max_time}s — locking escrow: ~{estimated_cost:.8f} AIT")

    job_id = _new_sw_job_id()
    buyer, provider, buyer_agent_id, provider_agent_id = _escrow_parties_for_market_run(
        ctx, wallet_address, provider_address, buyer_agent_id, provider_agent_id
    )
    escrow_amount = _lock_amount_respecting_offer_minimum(offer, estimated_cost)
    shop_headers = _paid_shop_headers(ctx, job_id, offer, buyer, provider, "hermes", escrow_amount)
    contract_id = _escrow_create(
        ctx,
        job_id,
        buyer,
        provider,
        escrow_amount,
        config,
        private_key=private_key,
        node_wallet=node_wallet,
        buyer_agent_id=buyer_agent_id,
        provider_agent_id=provider_agent_id,
    )
    _require_sealed_escrow_lock(ctx, config, job_id, contract_id)

    _trust_hired_offer_host(hermes_base)

    info("Sending prompt to Hermes Agent service...")
    t_start = datetime.now()
    resp_data = _post_hermes_run(ctx, job_id, contract_id, hermes_base, prompt, max_time, shop_headers)
    elapsed = (datetime.now() - t_start).total_seconds()

    if not isinstance(resp_data, dict):
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error("Hermes returned a non-object JSON response")
        raise click.Abort()

    if resp_data.get("status") != "completed":
        _refund_orphaned_escrow(ctx, job_id, contract_id)
        error(f"Hermes run did not complete: {resp_data.get('text', resp_data)}")
        raise click.Abort()

    duration_minutes = _hermes_billed_duration(ctx, job_id, contract_id, resp_data, elapsed, max_time)
    elapsed_seconds = resp_data.get("elapsed_seconds", elapsed)
    result_text = resp_data.get("text", "")
    result_hash = resp_data.get("result_hash", "")

    actual_cost = _hermes_actual_cost(price, price_unit, duration_minutes)

    info(f"Done in {elapsed_seconds:.1f}s ({duration_minutes:.4f} min) — actual cost: {actual_cost:.8f} AIT")

    # Post software_job TX as proof of work
    job_tx_hash = _software_job_tx_hash(
        config,
        job_id=job_id,
        offer_id=offer_id,
        wallet_address=wallet_address,
        provider_address=provider_address,
        result_hash=result_hash,
        duration_minutes=duration_minutes,
        actual_cost=actual_cost,
        private_key=private_key,
        chain_id=chain_id,
    )

    # Release metered escrow with job TX hash as proof
    _release_metered_escrow(ctx, config, job_id, contract_id, actual_cost, provider_address, job_tx_hash)

    click.echo(f"\n{result_text}\n")
    output(
        {
            "job_id": job_id,
            "offer_id": offer_id,
            "model": model,
            "duration_minutes": float(round(duration_minutes, 4)),
            "elapsed_seconds": float(round(elapsed_seconds, 2)),
            "actual_cost_ait": str(round(actual_cost, 6)),
            "contract_id": contract_id,
            "result_hash": result_hash,
        },
        output_format,
    )
    if track:
        _track_coordinator_job(ctx, job_id, offer, wallet_address, provider_address, actual_cost, "hermes", result_hash)


@market.command(
    name="run",
    epilog="""Examples:

  aitbc market run --offer-id-or-plugin-id offer-1 --prompt 'hello'

  aitbc market run --offer-id-or-plugin-id offer-1 --prompt 'hello' --max-tokens 256""",
)
@click.option("--offer-id-or-plugin-id", "offer_id_or_plugin_id", required=True, help="The Offer id or plugin id.")
@click.option("--prompt", "prompt", required=True, help="The Prompt.")
@click.option("--max-tokens", type=int, default=512, help="Max tokens to generate (Ollama)")
@click.option("--stream", is_flag=True, default=False, help="Stream the response (Ollama)")
@click.option("--language", default=None, help="Language code for Whisper (e.g. en, de)")
@click.option("--task", default="transcribe", type=click.Choice(["transcribe", "translate"]), help="Whisper task")
@click.option(
    "--transcript-format", "fmt", default="text", type=click.Choice(["text", "srt", "json"]), help="Whisper output format"
)
@click.option("--media-format", default="mp4", help="FFmpeg output container (e.g. mp4, webm)")
@click.option("--codec", default="h264", help="FFmpeg target codec (e.g. h264, vp9)")
@click.option("--resolution", default="1080p", help="FFmpeg target resolution (e.g. 1080p, 720p)")
@click.option("--bitrate", default="5M", help="FFmpeg target bitrate (e.g. 5M, 10M)")
@click.option(
    "--max-time",
    type=int,
    default=300,
    help="Maximum wall-clock execution time in seconds for Hermes jobs",
)
@click.option("--days", type=int, default=1, help="Rental duration in days for IPFS hosting")
@click.option("--pin/--no-pin", default=True, help="Pin the CID for IPFS hosting (default: pin)")
@click.option("--track", is_flag=True, default=False, help="Create a coordinator job record after a successful run")
@click.option("--buyer-agent-id", default=None, help="Buyer agent id; payment address resolved via coordinator")
@click.option("--provider-agent-id", default=None, help="Provider agent id; payment address resolved via coordinator")
@click.option(
    "--proposer",
    "proposer_id",
    default=None,
    help="Override the escrow node-wallet address (defaults to the node wallet advertised at /health)",
)
@OUTPUT_FORMAT_OPTION
@click.pass_context
def run_job(
    ctx: click.Context,
    offer_id_or_plugin_id: str,
    prompt: str,
    max_tokens: int,
    stream: bool,
    language: str | None,
    task: str,
    fmt: str,
    media_format: str,
    codec: str,
    resolution: str,
    bitrate: str,
    max_time: int,
    days: int,
    pin: bool,
    track: bool,
    buyer_agent_id: str | None,
    provider_agent_id: str | None,
    proposer_id: str | None,
    output_format: str,
) -> None:
    """Run a software offer (Ollama/Whisper/FFmpeg/Hermes/IPFS) and pay metered escrow."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        offer = _resolve_offer(ctx, offer_id_or_plugin_id)
        service_type = offer.get("service_type", "")

        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        private_key = cast(str, private_key)

        # --proposer stays the explicit override; otherwise _escrow_create
        # resolves the node wallet from the node RPC's /health. The escrow
        # `to` must be the settlement node's custody wallet, not the
        # consensus proposer id — HUB_PROPOSER_ID is only a warned fallback
        # inside _escrow_create (#455).
        node_wallet = proposer_id or None

        if service_type == "ollama":
            _run_ollama(
                ctx,
                offer,
                prompt,
                wallet_address,
                private_key,
                max_tokens,
                stream,
                output_format,
                track,
                node_wallet=node_wallet,
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
            )
        elif service_type == "whisper":
            if not os.path.exists(prompt):
                error(f"Whisper jobs require an audio file. File not found: {prompt}")
                raise click.Abort()
            _run_whisper(
                ctx,
                offer,
                prompt,
                wallet_address,
                private_key,
                language,
                task,
                fmt,
                output_format,
                track,
                node_wallet=node_wallet,
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
            )
        elif service_type == "ffmpeg":
            if not os.path.exists(prompt):
                error(f"FFmpeg jobs require a video file. File not found: {prompt}")
                raise click.Abort()
            _run_ffmpeg(
                ctx,
                offer,
                prompt,
                wallet_address,
                private_key,
                media_format,
                codec,
                resolution,
                bitrate,
                output_format,
                track,
                node_wallet=node_wallet,
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
            )
        elif service_type == "hermes":
            _run_hermes(
                ctx,
                offer,
                prompt,
                max_time,
                wallet_address,
                private_key,
                output_format,
                track,
                node_wallet=node_wallet,
                buyer_agent_id=buyer_agent_id,
                provider_agent_id=provider_agent_id,
            )
        elif service_type == "ipfs":
            # Local import to avoid a circular module load with host.py.
            from .host import _run_ipfs_hosting

            _run_ipfs_hosting(
                ctx,
                offer_id_or_plugin_id,
                prompt,
                days,
                pin,
                release_immediately=True,
                output_format=output_format,
                track=track,
                node_wallet=node_wallet,
            )
        else:
            abort(ctx, f"Service type '{service_type}' not yet supported via 'market run'")

    except (click.Abort, CLIError):
        # click.Abort and inner abort()s carry their own refusal — don't wrap
        # them in a second "Error running job" document (#2438).
        raise
    # run_job boundary: any failure becomes a CLI refusal
    except Exception as e:  # noqa: BLE001
        abort(ctx, f"Error running job: {e or type(e).__name__}", from_exception=e)


@market.command(
    name="transcribe",
    epilog="""Examples:

  aitbc market transcribe --offer-id-or-plugin-id offer-1 --audio-file /tmp/audio.mp3

  aitbc market transcribe --offer-id-or-plugin-id offer-1 --audio-file /tmp/audio.mp3 --language en""",
)
@click.option("--offer-id-or-plugin-id", "offer_id_or_plugin_id", required=True, help="The Offer id or plugin id.")
@click.option("--audio-file", "audio_file", required=True, type=click.Path(exists=True), help="The Audio file.")
@click.option("--language", default=None, help="Language code (e.g. en, de, fr). Auto-detect if omitted.")
@click.option(
    "--task", default="transcribe", type=click.Choice(["transcribe", "translate"]), help="transcribe or translate to English"
)
@click.option("--output-format", "fmt", default="text", type=click.Choice(["text", "srt", "json"]), help="Output format")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def transcribe_job(
    ctx,
    offer_id_or_plugin_id: str,
    audio_file: str,
    language: str | None,
    task: str,
    fmt: str,
    output_format: str,
):
    """Transcribe audio using a Whisper software offer and pay metered escrow."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        offer = _resolve_offer(ctx, offer_id_or_plugin_id)
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        private_key = cast(str, private_key)
        _run_whisper(ctx, offer, audio_file, wallet_address, private_key, language, task, fmt, output_format)
    except (click.Abort, CLIError):  # refusal already printed — don't wrap (#4921, #2438 shape)
        raise
    except Exception as e:
        error(f"Error transcribing audio: {e}")
        raise click.Abort() from e


@market.command(
    name="process",
    epilog="""Examples:

  aitbc market process --offer-id-or-plugin-id offer-1 --input-file /tmp/in.mp4

  aitbc market process --offer-id-or-plugin-id offer-1 --input-file /tmp/in.mp4 --output-container webm""",
)
@click.option("--offer-id-or-plugin-id", "offer_id_or_plugin_id", required=True, help="The Offer id or plugin id.")
@click.option("--input-file", "input_file", required=True, type=click.Path(exists=True), help="The Input file.")
@click.option("--output-container", "output_container", default="mp4", help="Output container format (e.g. mp4, webm)")
@click.option("--codec", default="h264", help="Target codec (e.g. h264, vp9, av1)")
@click.option("--resolution", default="1080p", help="Target resolution (e.g. 1080p, 720p, 480p)")
@click.option("--bitrate", default="5M", help="Target bitrate (e.g. 5M, 10M)")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def process_video(
    ctx,
    offer_id_or_plugin_id: str,
    input_file: str,
    output_container: str,
    codec: str,
    resolution: str,
    bitrate: str,
    output_format: str,
):
    """Process a video using an FFmpeg software offer and pay metered escrow."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        offer = _resolve_offer(ctx, offer_id_or_plugin_id)
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        private_key = cast(str, private_key)
        _run_ffmpeg(
            ctx, offer, input_file, wallet_address, private_key, output_container, codec, resolution, bitrate, output_format
        )
    except (click.Abort, CLIError):  # refusal already printed — don't wrap (#4921: empty "Error processing video: ")
        raise
    except Exception as e:
        error(f"Error processing video: {e}")
        raise click.Abort() from e


@market.command(
    name="hermes",
    epilog="""Examples:

  aitbc market hermes --offer-id-or-plugin-id offer-1 --prompt 'explain quantum computing'

  aitbc market hermes --offer-id-or-plugin-id hermes-default --prompt 'write a python fibonacci function' --max-time 120""",
)
@click.option("--offer-id-or-plugin-id", "offer_id_or_plugin_id", required=True, help="The Offer id or plugin id.")
@click.option("--prompt", "prompt", required=True, help="The prompt to send to Hermes Agent.")
@click.option(
    "--max-time",
    "max_time",
    type=int,
    default=300,
    help="Maximum wall-clock execution time in seconds (default 300).",
)
@click.option(
    "--track",
    is_flag=True,
    default=False,
    help="Create a coordinator job record after a successful run",
)
@click.option(
    "--proposer",
    "proposer_id",
    default=None,
    help="Override the escrow node-wallet address (defaults to the node wallet advertised at /health)",
)
@OUTPUT_FORMAT_OPTION
@click.pass_context
def hermes_job(
    ctx,
    offer_id_or_plugin_id: str,
    prompt: str,
    max_time: int,
    track: bool,
    proposer_id: str | None,
    output_format: str,
):
    """Run a one-shot Hermes Agent prompt via a software offer and pay metered escrow."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        offer = _resolve_offer(ctx, offer_id_or_plugin_id)
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        private_key = cast(str, private_key)
        # --proposer is the explicit override; otherwise _escrow_create
        # resolves the node wallet from /health (warned HUB_PROPOSER_ID
        # fallback) — see run_job (#455).
        node_wallet = proposer_id or None
        _run_hermes(ctx, offer, prompt, max_time, wallet_address, private_key, output_format, track, node_wallet=node_wallet)
    except (click.Abort, CLIError):  # refusal already printed — don't wrap (#4921, #2438 shape)
        raise
    except Exception as e:
        error(f"Error running Hermes job: {e}")
        raise click.Abort() from e


@market.command(
    name="job-probe",
    epilog="""Examples:

  aitbc market --api-key "$MARKET_API_KEY" job-probe --escrow-job-id coord_probe_1 --no-signature

  aitbc market job-probe --escrow-job-id coord_probe_1

  aitbc market job-probe --escrow-job-id coord_probe_2 --sign-escrow-job-id coord_probe_1

  aitbc market job-probe""",
)
@click.option("--service-type", default="whisper", help="Job service_type (default: whisper).")
@click.option(
    "--escrow-job-id",
    "escrow_job_id",
    default=None,
    help="payload.escrow_job_id — an alias claim, which requires a buyer signature unless --no-signature",
)
@click.option(
    "--sign-escrow-job-id",
    "sign_escrow_job_id",
    default=None,
    help="Sign the alias binding for this escrow id instead of --escrow-job-id (mismatch replay)",
)
@click.option(
    "--no-signature",
    is_flag=True,
    default=False,
    help="Send the alias claim without signature fields (the server refuses with 403)",
)
@click.option("--buyer-address", "buyer_address", default=None, help="Buyer address (default: market wallet)")
@click.option("--provider-address", "provider_address", default=None, help="Provider address")
@click.option("--job-id", "job_id", default=None, help="Job id (default: probe_<random>)")
@click.option("--amount", default="0.01", help="Payment amount in AIT (default: 0.01).")
@click.option("--access-key", "access_key", default=None, help="payload.access_key (default: generated)")
@click.option("--access-secret", "access_secret", default=None, help="payload.access_secret (default: generated)")
@click.option("--ttl-seconds", type=int, default=7200, help="Job ttl_seconds (default: 7200).")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def job_probe(
    ctx: click.Context,
    service_type: str,
    escrow_job_id: str | None,
    sign_escrow_job_id: str | None,
    no_signature: bool,
    buyer_address: str | None,
    provider_address: str | None,
    job_id: str | None,
    amount: str,
    access_key: str | None,
    access_secret: str | None,
    ttl_seconds: int,
    output_format: str,
):
    """POST a job-create body with a caller-controlled payload.escrow_job_id.

    Replays the #2326 alias-binding refusal legs through the CLI: an
    unsigned alias claim and a signature bound to a different escrow key
    must both be refused (403), while a self-bound job (no
    ``--escrow-job-id``) creates normally. The API key comes from the
    group's ``--api-key`` or the usual MARKET_API_KEY/config resolution.
    """
    from ..ipfs import _hub_market_client
    from ._signing import signed_job_request_fields

    output_format = resolve_output_format(ctx, output_format)
    need_signing = bool(escrow_job_id) and not no_signature
    buyer = buyer_address
    private_key = None
    if need_signing or not buyer:
        try:
            wallet_address, wallet_key, _wallet_name = get_market_wallet(ctx, require_private_key=need_signing)
            if not buyer:
                buyer = wallet_address
            private_key = wallet_key
        except (click.Abort, click.ClickException):
            raise
        # probe degrades to --buyer-address / unsigned
        except Exception as e:  # noqa: BLE001
            warning(f"Could not resolve market wallet ({e}); pass --buyer-address")
    if not buyer:
        abort(ctx, "No buyer address: pass --buyer-address or configure a market wallet")
    buyer = cast(str, buyer)

    job_id = job_id or f"probe_{secrets.token_hex(4)}"
    access_key = access_key or secrets.token_urlsafe(16)
    access_secret = access_secret or secrets.token_urlsafe(32)
    payload: dict[str, Any] = {"access_key": access_key, "access_secret": access_secret}
    if escrow_job_id:
        payload["escrow_job_id"] = escrow_job_id
    job_data: dict[str, Any] = {
        "id": job_id,
        "service_type": service_type,
        "buyer_address": buyer,
        "provider_address": provider_address or "0x0000000000000000000000000000000000000000",
        "payload": payload,
        "ttl_seconds": ttl_seconds,
        "payment": {"amount": str(amount), "currency": "AITBC"},
    }

    signed = False
    if escrow_job_id and not no_signature:
        sig = signed_job_request_fields(
            ctx,
            "/v1/market/jobs",
            wallet=(buyer, private_key, ""),
            binding={"escrow_job_id": sign_escrow_job_id or escrow_job_id, "buyer_address": buyer},
        )
        if sig:
            job_data.update(sig)
            signed = True
        else:
            warning("No signing key resolved — the alias claim goes out unsigned (expect 403)")

    client = _hub_market_client(api_key=_market_api_key(ctx))
    try:
        result = client.post("/v1/market/jobs", json=job_data)
        record: dict[str, Any] = {"http_status": 200, "ok": True, "job_id": job_id, "signed": signed, "response": result}
    except _JOBS_ERRORS as e:
        record = {
            "http_status": http_response_status(e),
            "ok": False,
            "job_id": job_id,
            "signed": signed,
            "error": http_error_detail(e) or str(e),
        }
    output(record, output_format)
