"""Market-job routes (v0.25.7 first-class IPFS and future software jobs)
plus the access-token read routes.

Extracted verbatim from ``main.py`` — route paths, methods, dependencies,
and handler bodies are unchanged; only the registration target moved from
``app`` to an ``APIRouter`` included by ``main``. ``/v1/market/jobs/usage``
must stay registered before ``/v1/market/jobs/{job_id}`` — the order below
matches the original file.
"""

import json
import os
import re
from typing import Annotated, Any, cast

import requests
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.utils.chain_id import resolve_chain_id

from ..config import settings
from ..deps import (
    _has_operator_credential,
    _is_operator,
    get_market_service,
    require_market_api_key,
    require_market_operator_key,
)
from ..gates import (
    _alias_claim_signature_gate,
    _billing_access_gate,
    _billing_attestation_gate,
    _job_party_addresses,
    _job_party_signature_gate,
    _pin_attestation_expected_provider,
    _pin_confirm_attestation_gate,
    _pin_size_bound_gate,
    _pin_size_quota_mb,
    _provider_release_window_gate,
    _signed_jobs_request,
    _warn_secret_query_transport,
)
from ..services.market_service import (
    AccessKeyConflict,
    DisputeAlreadyResolvedError,
    EscrowReleaseNotYetSealed,
    JobProviderBindingError,
    MarketService,
    ShopTokenOfferUnresolvable,
    _secret_matches,
    max_page_size,
    operator_job_view,
    public_job_view,
)
from ..services.market_service.job_settlement import EscrowRefundInflight, EscrowReleaseInflight

# Keep the historic logger name: caplog filters and log-schema checks key on
# "market_service.main".
logger = get_logger("market_service.main")

router = APIRouter()


# ---------------------------------------------------------------------------
# #2968: provider-side content rescue proxy
#
# Market IPFS rentals are not agent-coordinator tasks, so the #2955 task
# payload proxy cannot authorize or serve them. The market job itself is the
# authority: it binds buyer, provider, rental CID and quota. The hub island
# daemon is a bootstrap member the buyer can reach even when the provider's
# direct bitswap leg is broken, so the market service can export that exact
# DAG as a CAR stream for the provider. The provider then imports the CAR
# into its own daemon only after verifying every CAR block hash locally;
# the proxy is transport, not a content authority.
_CONTENT_CID_RE = re.compile(r"[A-Za-z0-9]{1,256}")
_CAR_OVERHEAD_NUMERATOR = 11  # quota + 10% transfer framing overhead
_CAR_OVERHEAD_DENOMINATOR = 10
_CAR_OVERHEAD_FLOOR = 1024 * 1024


def _market_island_ipfs_api() -> str:
    return os.environ.get("MARKET_ISLAND_IPFS_API") or os.environ.get("ISLAND_IPFS_API", "http://127.0.0.1:5002")


def _content_car_cap(job: dict[str, Any], authoritative_quota_mb: int | None = None) -> int:
    """CAR transfer ceiling, preferring the offer's server-side quota.

    ``job.constraints`` is caller-writable at creation. When the offer row
    publishes ``disk_quota_mb`` it is the authority; the caller-supplied copy
    is only a compatibility fallback for rows whose offer cannot be resolved.
    """
    constraints = job.get("constraints") or {}
    try:
        quota_mb = authoritative_quota_mb or int(constraints.get("disk_quota_mb") or 100)
    except (TypeError, ValueError):
        quota_mb = 100
    quota = max(1, quota_mb) * 1024 * 1024
    return quota * _CAR_OVERHEAD_NUMERATOR // _CAR_OVERHEAD_DENOMINATOR + _CAR_OVERHEAD_FLOOR


def _dag_stat_total_size(text: str) -> int | None:
    total: int | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            size = json.loads(line).get("TotalSize")
            size = int(size) if size is not None else None
        except (TypeError, ValueError, AttributeError):
            continue
        if size is not None:
            total = size if total is None else max(total, size)
    return total


def _open_content_car(cid: str, cap: int) -> requests.Response:
    """Open a bounded Kubo ``dag/export`` stream for ``cid`` on the hub daemon."""
    base = _market_island_ipfs_api().rstrip("/")
    try:
        stat = requests.post(f"{base}/api/v0/dag/stat", params={"arg": cid}, timeout=30)
        if stat.status_code == 200:
            total = _dag_stat_total_size(stat.text)
            if total is not None and total > cap:
                raise JSONResponseError(413, f"content is {total} bytes, over the {cap}-byte proxy cap")
        upstream = requests.post(
            f"{base}/api/v0/dag/export",
            params={"arg": cid},
            timeout=(5, 120),
            stream=True,
        )
    except JSONResponseError:
        raise
    except requests.RequestException as e:
        raise JSONResponseError(502, f"hub island IPFS unreachable: {e}") from None
    if upstream.status_code == 200:
        return upstream
    try:
        detail = upstream.text[:200]
    except requests.RequestException:
        detail = f"HTTP {upstream.status_code}"
    upstream.close()
    raise JSONResponseError(502, f"hub island IPFS dag/export failed: {detail}") from None


class JSONResponseError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _stream_car_capped(upstream: requests.Response, cap: int):
    received = 0
    try:
        for chunk in upstream.iter_content(1024 * 1024):
            received += len(chunk)
            if received > cap:
                raise ValueError(f"content CAR exceeds {cap} bytes")
            yield chunk
    finally:
        upstream.close()


async def _provider_delivery_gate(
    svc: MarketService,
    job_id: str,
    proof: dict[str, Any],
    route: str,
    binding: dict[str, Any],
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Verify a provider-signed delivery-plane request bound to the job CID."""
    job = await svc.get_market_job(job_id)
    if not job:
        return None, JSONResponse(status_code=404, content={"error": f"Job not found: {job_id}"})
    error, signer = verify_jobs_request_signature(
        signer_address=proof.get("signer_address"),
        chain_id=proof.get("chain_id"),
        issued_at=proof.get("issued_at"),
        route=route,
        signature=proof.get("signature"),
        expected_chain_id=settings.default_chain_id or resolve_chain_id(),
        binding=binding,
    )
    if error or not signer:
        return None, JSONResponse(status_code=403, content={"error": error or "provider signature required"})
    expected = await _pin_attestation_expected_provider(svc, job)
    if not expected:
        return None, JSONResponse(status_code=403, content={"error": "provider identity unresolvable for this job"})
    if canonical_address(signer) != canonical_address(expected):
        return None, JSONResponse(status_code=403, content={"error": "signer is not this job's provider"})
    job_cid = str((job.get("payload") or {}).get("cid") or "")
    if str(binding.get("cid") or "") != job_cid:
        return None, JSONResponse(status_code=403, content={"error": "delivery-plane binding cid does not match this job"})
    return job, None


@router.post("/v1/market/jobs", dependencies=[Depends(require_market_api_key)])
async def create_market_job(
    job_data: dict[str, Any],
    svc: Annotated[MarketService, Depends(get_market_service)],
    request: Request,
) -> Any:
    """Create a market job and payment record."""
    try:
        logger.info("POST /v1/market/jobs called with data keys: %s", job_data.keys())
        gate_error = _alias_claim_signature_gate(request, job_data)
        if gate_error is not None:
            return gate_error
        result = await svc.create_market_job(job_data)
        logger.info("POST /v1/market/jobs created job: %s", result.get("job_id"))
        # #2606: an idempotent replay returns the stored row — but the
        # "same buyer" check compares self-asserted body fields, so the
        # replay is not proof of party. Non-operator callers get the public
        # view, same as the read routes.
        if result.get("deduplicated") and not _has_operator_credential(request):
            view = public_job_view(result)
            view["deduplicated"] = True
            return view
        return result
    except AccessKeyConflict as e:
        # #2607: a duplicate access_key is a conflict, not a bad request —
        # the key is the shop-gate lookup credential.
        return JSONResponse(status_code=409, content={"error": str(e)})
    except ShopTokenOfferUnresolvable as e:
        # #4450: well-formed request, unfulfillable token — the offer it
        # names resolves no software service, so verify could never answer
        # provider_address/service_type. 422, not 400: the buyer must fix
        # the offer reference, not the request shape.
        return JSONResponse(status_code=422, content={"error": str(e)})
    except JobProviderBindingError as e:
        # #4458: a token job bound to an offer must name the offer's
        # provider — semantically unprocessable, not a malformed request.
        return JSONResponse(status_code=422, content={"error": str(e)})
    except ValueError as e:
        logger.info("Rejecting market job creation: %s", e)
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/jobs")
async def list_market_jobs(
    svc: Annotated[MarketService, Depends(get_market_service)],
    request: Request,
    buyer_address: str | None = None,
    provider_address: str | None = None,
    service_type: str | None = None,
    state: str | None = None,
    offer_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    signer_address: str | None = None,
    chain_id: str | None = None,
    issued_at: int | None = None,
    signature: str | None = None,
) -> Any:
    """List market jobs.

    Anonymous callers get the redacted public view — no customer file or
    rental detail. A wallet-signed request (``signer_address`` +
    ``chain_id`` + ``issued_at`` + ``signature`` over the canonical
    jobs-request message) returns full rows for jobs the signer is a party
    to; the service API key returns full rows unfiltered.
    """
    try:
        logger.info("GET /v1/market/jobs called")
        limit = min(limit, max_page_size())
        signer, error_response = _signed_jobs_request(
            route="/v1/market/jobs",
            signer_address=signer_address,
            chain_id=chain_id,
            issued_at=issued_at,
            signature=signature,
        )
        if error_response is not None:
            return error_response
        if signer:
            # Full rows go only to the recovered signer — an address filter
            # naming someone else contradicts the proof and is a 403.
            for claimed in (buyer_address, provider_address):
                if not claimed:
                    continue
                try:
                    matches = canonical_address(claimed) == canonical_address(signer)
                except (AttributeError, TypeError, ValueError):
                    matches = False
                if not matches:
                    return JSONResponse(status_code=403, content={"error": "address filter does not match signer"})
            return await svc.list_market_jobs(
                buyer_address=buyer_address,
                provider_address=provider_address,
                service_type=service_type,
                state=state,
                offer_id=offer_id,
                limit=limit,
                offset=offset,
                owner_address=signer,
            )
        jobs = await svc.list_market_jobs(
            buyer_address=buyer_address,
            provider_address=provider_address,
            service_type=service_type,
            state=state,
            offer_id=offer_id,
            limit=limit,
            offset=offset,
        )
        # #2606: the user-tier key is distributed — it must not count as
        # "market admin" here. Full rows go to the operator credential,
        # signed parties, or the job's access credential only.
        if _has_operator_credential(request):
            # #2670: operator tooling gets the full row minus the job access
            # secret — the digest is credential material and is write-only.
            return [operator_job_view(job) for job in jobs]
        return [public_job_view(job) for job in jobs]
    except Exception as e:
        logger.error("Error in GET /v1/market/jobs: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/jobs/usage")
async def get_market_job_usage(
    buyer_address: str,
    offer_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Return active storage usage in bytes for a buyer/offer pair."""
    try:
        logger.info("GET /v1/market/jobs/usage called")
        return {
            "buyer_address": buyer_address,
            "offer_id": offer_id,
            "used_bytes": await svc.get_market_job_usage(buyer_address, offer_id),
        }
    except Exception as e:
        logger.error("Error in GET /v1/market/jobs/usage: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/jobs/{job_id}")
async def get_market_job(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    request: Request,
    signer_address: str | None = None,
    chain_id: str | None = None,
    issued_at: int | None = None,
    signature: str | None = None,
    x_access_key: str | None = Header(default=None),
    x_access_secret: str | None = Header(default=None),
) -> Any:
    """Get a market job by ID.

    Anonymous callers get the redacted public view. The full record goes to
    the service API key, the job's rental credential (``X-Access-Key`` +
    ``X-Access-Secret`` — the same check ``/v1/market/access/{key}`` runs),
    or a wallet signature from the job's buyer or provider.
    """
    try:
        logger.info("GET /v1/market/jobs/%s called", job_id)
        result = await svc.get_market_job(job_id)
        if not result:
            return JSONResponse(status_code=404, content={"error": f"Job not found: {job_id}"})
        # #2606: operator tier only — the distributed user key falls through
        # to the access-credential / party-signature / public-view paths.
        if _has_operator_credential(request):
            # #2670: same scrub as the list route — no access_secret echo.
            return operator_job_view(result)
        auth_attempted = False
        if x_access_key or x_access_secret:
            auth_attempted = True
            payload = result.get("payload") or {}
            if result.get("access_key") == x_access_key and _secret_matches(
                str(payload.get("access_secret") or ""), x_access_secret or ""
            ):
                return result
        signer, error_response = _signed_jobs_request(
            route=f"/v1/market/jobs/{job_id}",
            signer_address=signer_address,
            chain_id=chain_id,
            issued_at=issued_at,
            signature=signature,
        )
        if error_response is not None:
            return error_response
        if signer:
            if canonical_address(signer) in _job_party_addresses(result):
                return result
            auth_attempted = True
        if auth_attempted:
            return JSONResponse(status_code=403, content={"error": "not authorized for this job's full record"})
        return public_job_view(result)
    except Exception as e:
        logger.error("Error in GET /v1/market/jobs/%s: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/jobs/{job_id}/cancel", dependencies=[Depends(require_market_api_key)])
async def cancel_market_job(
    job_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    cancel_data: dict[str, Any] | None = None,
) -> Any:
    """Cancel a market job and request a refund."""
    try:
        cancel_data = cancel_data or {}
        logger.info("POST /v1/market/jobs/%s/cancel called", job_id)
        # #1634/#1893: a cancel flips the job to CANCELED and queues a refund,
        # so it needs a job-party wallet signature — or the operator
        # credential for sweeper/admin flows. The shared gate enforces both.
        gate = await _job_party_signature_gate(
            svc, job_id, cancel_data, f"/v1/market/jobs/{job_id}/cancel", request, action="cancel"
        )
        if gate is not None:
            return gate
        result = await svc.cancel_market_job(job_id, reason=cancel_data.get("reason", ""))
        return result
    except ValueError as e:
        # #2609: a state refusal (e.g. provider-confirmed delivery) is a
        # client error, not a missing job.
        status = 404 if str(e).startswith("Job not found") else 400
        return JSONResponse(status_code=status, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/cancel: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/jobs/{job_id}/dispute", dependencies=[Depends(require_market_api_key)])
async def dispute_market_job(
    job_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    dispute_data: dict[str, Any] | None = None,
) -> Any:
    """Open a dispute freeze on a market job's escrow settlement (#1783).

    Same rule as cancel (#1634/#1893): a job-party wallet signature, or the
    operator credential for sweeper/admin flows.
    """
    try:
        dispute_data = dispute_data or {}
        logger.info("POST /v1/market/jobs/%s/dispute called", job_id)
        gate = await _job_party_signature_gate(
            svc, job_id, dispute_data, f"/v1/market/jobs/{job_id}/dispute", request, action="dispute"
        )
        if gate is not None:
            return gate
        result = await svc.dispute_market_job(job_id, reason=dispute_data.get("reason", ""))
        return result
    except ValueError as e:
        return JSONResponse(status_code=404, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/dispute: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/admin/payments/needs-resolution", dependencies=[Depends(require_market_operator_key)])
async def list_payments_needing_resolution(
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """#5150: the escalation surface — pending payments the sweep stamped
    ``operator_resolution_needed`` after the lock lookup stayed
    inconclusive past the escalation bound. The sweep stops probing them;
    this listing is where they wait for the write-off command."""
    from sqlmodel import col as _col
    from sqlmodel import select as _select

    from ..domain.market import MarketJobPayment

    stmt = _select(MarketJobPayment).where(_col(MarketJobPayment.status) == "pending")
    rows = list((await svc.session.execute(stmt)).scalars().all())
    out = []
    for payment in rows:
        marker = (payment.meta_data or {}).get("operator_resolution_needed")
        if marker:
            out.append(
                {
                    "payment_id": payment.id,
                    "job_id": payment.job_id,
                    "amount": str(payment.amount),
                    "operator_resolution_needed": marker,
                }
            )
    return {"payments": out, "count": len(out)}


@router.post("/v1/market/admin/payments/{payment_id}/write-off", dependencies=[Depends(require_market_operator_key)])
async def write_off_payment(
    payment_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    body: dict[str, Any] | None = None,
    operator: str = "operator",
) -> Any:
    """#5150: ledger-first write-off of an unresolvable pending payment.

    The resolution path the escalation surfaces for — never manual db
    edits. The write-off record (operator, reason, time) lands in the
    payment meta in the same transaction as the flip to ``expired``.
    """
    body = body or {}
    try:
        result = await svc.write_off_pending_payment(
            payment_id,
            reason=str(body.get("reason", "")),
            operator=str(body.get("operator") or operator),
        )
        return result
    except ValueError as e:
        return JSONResponse(status_code=409, content={"error": str(e)})


@router.post("/v1/market/jobs/{job_id}/dispute/resolve", dependencies=[Depends(require_market_operator_key)])
async def resolve_market_job_dispute(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    resolve_data: dict[str, Any] | None = None,
) -> Any:
    """Clear a dispute freeze so the sweeper can settle/refund (#1783).

    Operator-tier only: resolution is an admin action, not a party one.
    ``resolve_data.resolution`` adjudicates the payout (#2852) and is
    REQUIRED (#5182): these requests are hand-written, and an omitted or
    misnamed key must never silently pay the provider. ``"provider"``
    pays the provider as before; ``"buyer"`` flips the escrowed payment
    to refund_pending so the refund pass pays the buyer — the only path
    that can reroute money after a cleared dispute. The ruling is
    one-shot: a re-resolution is refused 409 with the prior ruling named.
    """
    try:
        resolve_data = resolve_data or {}
        logger.info("POST /v1/market/jobs/%s/dispute/resolve called", job_id)
        # #5182: the resolution is required — a missing key, a wrong key
        # name or an empty body must never silently adjudicate for the
        # provider. These requests are hand-written by operators; the
        # mistake the default hid is exactly the one that routes money
        # to the wrong side.
        resolution = resolve_data.get("resolution")
        if not isinstance(resolution, str) or not resolution:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "resolution is required ('provider' or 'buyer') — an omitted or misnamed key refuses rather than adjudicates"
                },
            )
        result = await svc.resolve_market_job_dispute(job_id, resolution=resolution)
        return result
    except DisputeAlreadyResolvedError as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    except ValueError as e:
        return JSONResponse(status_code=404, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/dispute/resolve: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.get(
    "/v1/market/jobs/{job_id}/content-car",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Verified-provider CAR export stream",
            "content": {"application/vnd.ipld.car": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def get_market_job_content_car(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    signer_address: str | None = None,
    chain_id: str | None = None,
    issued_at: int | None = None,
    signature: str | None = None,
) -> Any:
    """Stream the job CID as a CAR export through the hub island daemon (#2968).

    This is a delivery-plane rescue path for the job provider when the direct
    buyer→provider bitswap leg is broken. It is not a public gateway: the
    provider signs the concrete route with a binding over the job's stored CID,
    the rental must still be active, and the response is capped by the rental
    disk quota. Content integrity is end-to-end because the provider verifies
    every CAR block hash locally before importing the DAG into its own IPFS
    daemon.
    """
    proof = {
        "signer_address": signer_address,
        "chain_id": chain_id,
        "issued_at": issued_at,
        "signature": signature,
    }
    # Fetch once for the cid before verifying — the binding must cover the
    # stored cid, not a caller-chosen one.
    job_lookup = await svc.get_market_job(job_id)
    if not job_lookup:
        return JSONResponse(status_code=404, content={"error": f"Job not found: {job_id}"})
    cid = str((job_lookup.get("payload") or {}).get("cid") or "")
    if not _CONTENT_CID_RE.fullmatch(cid):
        return JSONResponse(status_code=404, content={"error": "job has no valid content CID"})
    route = f"/v1/market/jobs/{job_id}/content-car"
    binding = {"cid": cid}
    job, gate = await _provider_delivery_gate(svc, job_id, proof, route, binding)
    if gate is not None:
        return gate
    job = cast(dict[str, Any], job)
    if str(job.get("state") or "").upper() not in {"QUEUED", "RUNNING"}:
        return JSONResponse(status_code=409, content={"error": "content rescue is only available for active rentals"})
    authoritative_quota = await _pin_size_quota_mb(svc, job)
    cap = _content_car_cap(job, authoritative_quota)
    try:
        upstream = await run_in_threadpool(_open_content_car, cid, cap)
    except JSONResponseError as e:
        return JSONResponse(status_code=e.status_code, content={"error": e.detail})
    return StreamingResponse(_stream_car_capped(upstream, cap), media_type="application/vnd.ipld.car")


@router.post("/v1/market/jobs/{job_id}/pin-error")
async def report_market_job_pin_error(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    report: dict[str, Any] | None = None,
) -> Any:
    """Record the provider's persistent delivery failure on the job (#2968).

    The report is signed by the same provider identity that may attest
    delivery and is bound to the job CID. Because that signer is the payee,
    the report is safe non-delivery evidence: the unconfirmed job becomes
    FAILED with a public error and its escrowed payment becomes
    refund_pending for the normal buyer-refund sweep.
    """
    report_data: Any = report or {}
    if not isinstance(report_data, dict):
        return JSONResponse(status_code=400, content={"error": "pin error report must be an object"})
    report = report_data
    cid = str(report.get("cid") or "")
    error_text = str(report.get("error") or "")
    if not error_text.strip():
        return JSONResponse(status_code=400, content={"error": "error is required"})
    if len(error_text) > 500:
        return JSONResponse(status_code=400, content={"error": "error must be at most 500 characters"})
    route = f"/v1/market/jobs/{job_id}/pin-error"
    binding = {"cid": cid, "error": error_text}
    job, gate = await _provider_delivery_gate(svc, job_id, report, route, binding)
    if gate is not None:
        return gate
    job = cast(dict[str, Any], job)
    if (job.get("payload") or {}).get("provider_confirmed"):
        return JSONResponse(status_code=409, content={"error": "job already has provider delivery confirmation"})
    try:
        return await svc.report_market_job_pin_error(job_id, cid, error_text)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.post("/v1/market/jobs/{job_id}/pin-confirm")
async def confirm_market_job_pin(
    job_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    confirm_data: dict[str, Any] | None = None,
) -> Any:
    """Confirm that a job's content has been pinned.

    #1922/#2973: unsigned ``size`` / ``pin_tx_hash`` updates are
    informational only and still require the market API credential. They
    never mark the job delivered: the state stays QUEUED/RUNNING-as-was and
    release still demands verified pin evidence. The provider-signed
    ``provider_confirmed`` attestation is an alternative credential: the
    autonomous sweeper does not hold the user-distributed market key, so
    the API key must not be evaluated as a hard dependency before the
    wallet-attestation gate.
    ``provider_confirmed`` is the provider's own delivery attestation, so
    it requires the job provider's wallet signature (the same canonical
    jobs-request proof the read routes accept, bound to this route) plus a
    ``binding`` object ``{"cid": ..., "size": ...}`` folded into the signed
    message and checked against the job's stored CID and the reported size
    — the attestation cannot be replayed for different content or a
    different size. ``pin_tx_hash`` remains an unverified caller claim in
    both modes; no on-chain pin-proof convention exists to check it
    against.
    """
    try:
        confirm_data = confirm_data or {}
        try:
            await require_market_api_key(request)
            api_key_error = None
        except HTTPException as e:
            api_key_error = e
        if api_key_error is not None and not confirm_data.get("provider_confirmed"):
            return JSONResponse(status_code=api_key_error.status_code, content={"detail": api_key_error.detail})
        logger.info("POST /v1/market/jobs/%s/pin-confirm called", job_id)
        # size lands verbatim in job.payload and is later summed into usage
        # analytics — reject anything that is not a non-negative int before
        # any state is touched (#1449).
        pin_size = confirm_data.get("size")
        if pin_size is not None and (isinstance(pin_size, bool) or not isinstance(pin_size, int) or pin_size < 0):
            return JSONResponse(status_code=400, content={"error": "size must be a non-negative integer"})
        gate = await _pin_confirm_attestation_gate(svc, job_id, confirm_data, pin_size)
        if gate is not None:
            return gate
        bound = await _pin_size_bound_gate(svc, job_id, confirm_data, pin_size)
        if bound is not None:
            return bound
        result = await svc.confirm_market_job_pin(
            job_id,
            size=confirm_data.get("size"),
            pin_tx_hash=confirm_data.get("pin_tx_hash"),
            provider_confirmed=bool(confirm_data.get("provider_confirmed")),
        )
        return result
    except ValueError as e:
        return JSONResponse(status_code=404, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/pin-confirm: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/jobs/{job_id}/release", dependencies=[Depends(require_market_api_key)])
async def release_market_job_payment(
    job_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    release_data: dict[str, Any] | None = None,
) -> Any:
    """Release the escrow payment for a market job.

    #1893: a job-party wallet signature, or the operator credential —
    unsigned user-key requests are refused.
    """
    try:
        release_data = release_data or {}
        logger.info("POST /v1/market/jobs/%s/release called", job_id)
        gate = await _job_party_signature_gate(
            svc, job_id, release_data, f"/v1/market/jobs/{job_id}/release", request, action="release"
        )
        if gate is not None:
            return gate
        gate = await _provider_release_window_gate(svc, job_id, release_data, request)
        if gate is not None:
            return gate
        result = await svc.release_market_job_payment(job_id, release_data=release_data)
        return result
    except EscrowReleaseInflight as e:
        # #4491: the chain admitted the leg — answer 202 with the inflight
        # payload, never a 5xx. The client retries and dedup adopts the hash.
        return JSONResponse(status_code=202, content=e.payload)
    except EscrowReleaseNotYetSealed as e:
        # PLAY-MKT-RELEASE-425-AS-500-1: the chain's 425 'lock not yet sealed'
        # is a routine timing answer, not a server fault — pass it through as
        # a retryable 425 with Retry-After instead of an unhandled 500.
        return JSONResponse(
            status_code=425,
            content={"error": e.detail, "retryable": True},
            headers={"Retry-After": e.retry_after or "5"},
        )
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/release: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/jobs/{job_id}/refund", dependencies=[Depends(require_market_api_key)])
async def refund_market_job_payment(
    job_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    refund_data: dict[str, Any] | None = None,
) -> Any:
    """Refund the escrow payment for a market job.

    #1893: a job-party wallet signature, or the operator credential —
    unsigned user-key requests are refused.
    """
    try:
        refund_data = refund_data or {}
        logger.info("POST /v1/market/jobs/%s/refund called", job_id)
        gate = await _job_party_signature_gate(
            svc, job_id, refund_data, f"/v1/market/jobs/{job_id}/refund", request, action="refund"
        )
        if gate is not None:
            return gate
        result = await svc.refund_market_job_payment(job_id, reason=refund_data.get("reason", ""), refund_data=refund_data)
        return result
    except EscrowRefundInflight as e:
        # #5110: the chain admitted the leg — answer 202 with the inflight
        # payload, never a 400. Mirror of the release twin (#4491): the
        # client retries and the dedup adopts the same in-flight hash.
        return JSONResponse(status_code=202, content=e.payload)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/refund: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/jobs/{job_id}/access")
async def get_market_job_access(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    request: Request,
    authenticated: Annotated[dict[str, Any], Depends(require_market_api_key)],
    signer_address: str | None = None,
    chain_id: str | None = None,
    issued_at: int | None = None,
    signature: str | None = None,
    x_access_key: str | None = Header(default=None),
    x_access_secret: str | None = Header(default=None),
) -> Any:
    """Return the access metadata for a market job (customer only).

    access_secret is no longer returned: it is stored as a digest, so the
    plaintext cannot be recovered here — the customer receives it once in
    the CLI output at purchase time.

    #2515: the user-tier market key is distributed, so it alone must not
    read another job's cid/ipfs_api/access_key. Operator credential, the
    job's own access credential (``X-Access-Key`` + ``X-Access-Secret``),
    or a wallet signature from the job's buyer or provider — the same
    parties ``GET /v1/market/jobs/{id}`` trusts, minus the key-holder
    shortcut this route never should have had.
    """
    try:
        logger.info("GET /v1/market/jobs/%s/access called", job_id)
        job = await svc.get_market_job(job_id)
        if not job:
            return JSONResponse(status_code=404, content={"error": f"Job not found: {job_id}"})
        metadata = {
            "cid": job.get("payload", {}).get("cid"),
            "ipfs_api": job.get("payload", {}).get("ipfs_api"),
            "public_endpoint": job.get("payload", {}).get("public_endpoint"),
            "access_key": job.get("payload", {}).get("access_key"),
            "expires_at": job.get("expires_at"),
            "size": job.get("payload", {}).get("size"),
        }
        if _is_operator(request):
            return metadata
        payload = job.get("payload") or {}
        if x_access_key or x_access_secret:
            if job.get("access_key") == x_access_key and _secret_matches(
                str(payload.get("access_secret") or ""), x_access_secret or ""
            ):
                return metadata
        signer, error_response = _signed_jobs_request(
            route=f"/v1/market/jobs/{job_id}/access",
            signer_address=signer_address,
            chain_id=chain_id,
            issued_at=issued_at,
            signature=signature,
        )
        if error_response is not None:
            return error_response
        if signer and canonical_address(signer) in _job_party_addresses(job):
            return metadata
        return JSONResponse(status_code=403, content={"error": "not authorized for this job's access metadata"})
    except Exception as e:
        logger.error("Error in GET /v1/market/jobs/%s/access: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/jobs/{job_id}/billing")
async def report_market_job_billing(
    job_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    body: dict[str, Any] | None = None,
    x_access_key: Annotated[str | None, Header()] = None,
    x_access_secret: Annotated[str | None, Header()] = None,
    x_job_id: Annotated[str | None, Header()] = None,
) -> Any:
    """Record provider-attested billing metrics for a metered job (#2365).

    Provider daemons (ollama-gate, whisper, ffmpeg, hermes) POST the usage
    they actually served here at job completion, authenticated by the same
    per-job ``X-Access-Key``/``X-Access-Secret``/``X-Job-Id`` triple the
    shop gate verifies — the secret never leaves the job's serving party.
    No market API key: the credential IS the authorization — but the
    buyer-issued access-token triple alone only proves "holder of the job
    token", and the buyer minted it. Settlement input therefore also
    requires the job provider's wallet signature over the route-bound
    ``{"metrics", "final"}`` binding, verified against
    ``job.provider_address`` (#2365 rework — a buyer-held token must never
    attest the provider's usage). A ``final`` report completes the job so
    the settlement passes release the escrow against the attested
    actuals instead of the locked estimate.
    """
    from ..services.market_service.billing import validate_billing_metrics

    body = body or {}
    try:
        logger.info("POST /v1/market/jobs/%s/billing called", job_id)
        job, gate = await _billing_access_gate(svc, job_id, x_access_key, x_access_secret, x_job_id)
        if gate is not None:
            return gate
        if job is None:  # unreachable by the gate's contract; fail closed
            return JSONResponse(status_code=404, content={"error": f"Job not found: {job_id}"})
        gate = await _billing_attestation_gate(svc, job_id, body, job)
        if gate is not None:
            return gate
        raw_metrics = body.get("metrics")
        if raw_metrics is None and "metric" in body:
            raw_metrics = {body["metric"]: body.get("value")}
        try:
            metrics = validate_billing_metrics(raw_metrics)
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
        result = await svc.record_job_billing(job_id, metrics, final=bool(body.get("final")))
        if not result.get("accepted"):
            return JSONResponse(status_code=409, content={"error": "job state changed; billing report not recorded"})
        return result
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/jobs/%s/billing: %s: %s", job_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/access/{access_key}")
async def get_market_access_token(
    access_key: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    access_secret: str | None = None,
    x_access_secret: Annotated[str | None, Header()] = None,
) -> Any:
    """Validate an access token and return the CID and retrieval metadata.

    The secret may arrive as the ``access_secret`` query parameter (legacy
    callers) or the ``X-Access-Secret`` header (shop_gate since #1613 — keeps
    the credential out of URLs and access logs). Header wins when both are
    sent so a stale query value cannot shadow the fresh credential.
    """
    secret = x_access_secret if x_access_secret is not None else access_secret
    _warn_secret_query_transport(access_key, access_secret, x_access_secret)
    if not secret:
        return JSONResponse(status_code=401, content={"error": "access_secret is required (X-Access-Secret header preferred)"})
    try:
        logger.info("GET /v1/market/access/%s called", access_key)
        result = await svc.get_market_job_access_token(access_key, secret)
        if not result:
            return JSONResponse(status_code=404, content={"error": "Invalid, expired, or unknown access token"})
        return result
    except Exception as e:
        logger.error("Error in GET /v1/market/access/%s: %s: %s", access_key, type(e).__name__, str(e))
        raise
