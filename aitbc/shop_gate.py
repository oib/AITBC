"""Per-job buyer access-token gate for shop endpoints (SHOP-ENDPOINTS-NO-PAYMENT-GATE-1, #803).

Ruling 6A: a paid shop call carries the per-job access token the market
service issued when the escrow locked — ``X-Access-Key`` +
``X-Access-Secret``, bound strictly to the job via ``X-Job-Id`` (ruling
8222). The gate verifies the token against the market service's existing
job-access endpoint (``GET /v1/market/access/{key}?access_secret=``), which
already enforces hashed-secret match and rejects jobs outside
``QUEUED``/``RUNNING`` (including completed/released and other terminal
states) plus expired unfinished jobs.

Wire as a FastAPI dependency on paid routes::

    @app.post("/process", dependencies=[Depends(require_job_access)])

Public routes (health, capabilities, models) stay ungated. The market URL
comes from ``MARKET_VERIFY_URL`` (default http://127.0.0.1:8102).

APIGW-OLLAMA-DEPTH2-1 (#1613): the verifier used to build a fresh
``httpx.AsyncClient`` per call (no connection pooling) and send
``access_secret`` as a URL query parameter, where it lands in market access
logs. Verification now rides one shared pooled client for the process
lifetime and carries the secret in the ``X-Access-Secret`` header — the
market endpoint accepts it there (query param still works for older
callers). The client is created lazily on first use so importing this
module never binds it to an event loop.

AUDIT-VAR-LIB-SHOP-GATE-NO-SERVICE-OR-PROVIDER-BINDING-1 (#4384): a
market-verified token used to buy work on ANY gated unit — a cheap job's
token spent ollama/whisper/ffmpeg/hermes compute (residual of #1597 item
6). The gate now also binds the verified job to this unit:

- ``service_type`` (the offer's type, resolved market-side from the
  priced ``SoftwareService`` row — never the caller-writable job column)
  must be in ``SHOP_GATE_SERVICE_TYPES``, the comma-separated allowlist
  each unit declares for what it serves (e.g. ``whisper`` on the whisper
  unit, ``ollama,cloud_ollama`` on ollama-gate). Unset or empty refuses
  every gated call — fail closed, same rule as the model binding.
- ``provider_address`` must name a wallet this host signs for — the same
  ``_provider_signing_key`` lookup billing uses — so a token minted for
  another provider's offer cannot spend this unit's compute unbilled.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import HTTPException, Request, status

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

_MARKET_VERIFY_DEFAULT = "http://127.0.0.1:8102"
MARKET_VERIFY_URL = os.environ.get("MARKET_VERIFY_URL", _MARKET_VERIFY_DEFAULT)
if "MARKET_VERIFY_URL" not in os.environ:
    # #2318: the implicit default assumes a market service on this host.
    # Shop nodes (whisper/ffmpeg/ollama-gate/hermes-agent) have none — every
    # gated call then fails 503 on connection-refused. This is a warning, not
    # an error: the market service itself legitimately uses the default.
    # Fix per host by setting MARKET_VERIFY_URL in the service env file
    # (e.g. /etc/aitbc/whisper.env) to the market endpoint.
    logger.warning(
        "MARKET_VERIFY_URL is unset; paid-job access-token verification uses the "
        "implicit default %s, which is only correct on hosts running the market "
        "service. On shop nodes set MARKET_VERIFY_URL in the service env file "
        "(e.g. /etc/aitbc/<service>.env) to the market endpoint or every gated "
        "call fails 503.",
        _MARKET_VERIFY_DEFAULT,
    )
VERIFY_TIMEOUT = float(os.environ.get("MARKET_VERIFY_TIMEOUT", "10"))
# #4384: service_type values this unit serves — comma-separated, e.g.
# SHOP_GATE_SERVICE_TYPES=whisper or ollama,cloud_ollama. Empty/unset
# refuses every gated call: a unit that cannot name what it serves cannot
# prove a job token belongs to it.
SHOP_GATE_SERVICE_TYPES = frozenset(t.strip() for t in os.environ.get("SHOP_GATE_SERVICE_TYPES", "").split(",") if t.strip())
if not SHOP_GATE_SERVICE_TYPES:
    # #4415: an empty allowlist used to fail only per-request (every gated
    # call 403s) while the unit started and reported healthy — exactly how
    # node2's whisper/ffmpeg refused all paid work unnoticed. Fail loud at
    # startup; /health and /ready surface the same state per unit.
    logger.error(
        "SHOP_GATE_SERVICE_TYPES is empty or unset — every gated call on this "
        "unit will refuse paid jobs with 403 and health/readiness will report "
        "not-ready. Set it in the unit's env file "
        "(e.g. SHOP_GATE_SERVICE_TYPES=whisper, or ollama,cloud_ollama on "
        "ollama-gate)."
    )


def service_types_allowlist() -> frozenset[str]:
    """Service types this unit may serve paid jobs for (#4384/#4415).

    Read at call time so unit health probes reflect the configured value;
    the underlying set is fixed at process start from the environment.
    """
    return SHOP_GATE_SERVICE_TYPES


# Billing reports are settlement input, not paid-work gating — a shorter
# budget than the verify call so a slow market cannot stall job completion.
BILLING_TIMEOUT = float(os.environ.get("MARKET_BILLING_TIMEOUT", "5"))

# Access keys are token_urlsafe output — a single safe path segment only.
# Anything else (notably "../jobs/<id>" traversal against the verify URL)
# is refused before any market call (SHOPGATE-ACCESS-KEY-PATH-TRAVERSAL-1).
_ACCESS_KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")

_client: httpx.AsyncClient | None = None


def _verify_client() -> httpx.AsyncClient:
    """Shared pooled httpx.AsyncClient for market verify calls."""
    global _client
    if _client is None:
        import httpx

        _client = httpx.AsyncClient(timeout=VERIFY_TIMEOUT)
    return _client


async def _verify(access_key: str, access_secret: str) -> dict[str, Any] | None:
    """Return the job dict when the token validates, else None."""
    import httpx

    try:
        resp = await _verify_client().get(
            f"{MARKET_VERIFY_URL}/v1/market/access/{quote(access_key, safe='')}",
            headers={"X-Access-Secret": access_secret},
            timeout=VERIFY_TIMEOUT,
        )
    except httpx.HTTPError:
        # The gate is paid work; a dead verifier must not silently pass.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="access-token verification unavailable",
        ) from None
    except UnicodeEncodeError:
        # httpx encodes header values as ASCII, so a non-ASCII secret raises
        # here before any request is sent. That is a bad credential, not a
        # server fault — require_job_access rejects it earlier with 401; this
        # keeps a direct caller from turning it into a 500 (#3091).
        return None
    if resp.status_code != 200:
        if 400 <= resp.status_code < 500:
            # The verifier rejected the credential — the gate reports it as
            # an auth failure. Anything else non-200 (5xx, redirects) is a
            # verifier-side fault and must surface as 503, never 401 (#3091):
            # a verifier outage masquerading as "invalid access token" makes
            # clients retry with fresh credentials and hides the real fault.
            return None
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="access-token verification unavailable",
        )
    try:
        data: Any = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        # A 200 that is not the verifier's job dict violates its contract —
        # a verifier fault, not a credential rejection.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="access-token verification unavailable",
        )
    return data


def _wallet_dir() -> Path:
    """Provider wallet directory — same resolution the IPFS pinning sweeper uses."""
    return Path(os.environ.get("AITBC_WALLET_DIR") or os.environ.get("WALLET_DIR") or "/var/lib/aitbc/wallets")


def _chain_id() -> str:
    return (os.environ.get("AITBC_CHAIN_ID") or os.environ.get("CHAIN_ID") or "").strip()


def _provider_signing_key(provider_address: str) -> str | None:
    """This host's private key for ``provider_address``, or None.

    Same lookup ``apps/miner/ipfs_pinning_sweeper._provider_key`` uses for
    pin-confirm: the provider wallet JSON under the wallet dir is readable
    by the service user, and the address match proves which key signs.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    try:
        target = canonical_address(provider_address)
    except (TypeError, ValueError):
        return None
    try:
        for path in sorted(_wallet_dir().glob("*.json")):
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            try:
                if canonical_address(str(data.get("address") or "")) != target:
                    continue
            except (TypeError, ValueError):
                continue
            key = data.get("private_key")
            if key:
                return str(key)
    except OSError:
        pass
    return None


def billing_signing_ready() -> bool:
    """True when this host can sign provider billing reports at all (#4044).

    Coarse gate-health signal: a chain id is configured and the wallet dir
    holds at least one parseable wallet carrying ``address`` +
    ``private_key``. Per-job readiness still depends on the offer's
    ``provider_address`` matching one of those wallets — this only proves
    the signing path is not dead on arrival.
    """
    if not _chain_id():
        return False
    try:
        for path in _wallet_dir().glob("*.json"):
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("address") and data.get("private_key"):
                return True
    except OSError:
        pass
    return False


def _billing_signature(provider_address: str, job_id: str, metrics: dict[str, Any], final: bool) -> dict[str, Any] | None:
    """Provider wallet signature binding this exact billing report (#2365).

    The market verifies the recovered signer against ``job.provider_address``
    — the access-token triple only proves the buyer-issued job credential,
    which the payer also holds. The signed message binds the route, the
    metrics and the final flag verbatim, so a captured signature cannot be
    replayed for different usage or a different endpoint.
    """
    from aitbc.crypto.crypto import sign_transaction_data
    from aitbc.market.job_request_signature import jobs_request_message

    key = _provider_signing_key(provider_address)
    chain_id = _chain_id()
    if not key or not chain_id:
        # Error, not warning (#4041): an unsigned report means served work
        # goes unbilled and the job's escrow falls back to full-lock —
        # that is an operator-actionable misconfiguration, not noise.
        logger.error(
            "Cannot sign billing report for job %s as %s: provider wallet key or chain id unavailable",
            job_id,
            provider_address,
        )
        return None
    route = f"/v1/market/jobs/{quote(job_id, safe='')}/billing"
    binding = {"metrics": metrics, "final": final}
    issued_at = int(time.time())
    message = jobs_request_message(provider_address, chain_id, issued_at, route, binding=binding)
    return {
        "signer_address": provider_address,
        "chain_id": chain_id,
        "issued_at": issued_at,
        "signature": sign_transaction_data(message, key),
    }


async def report_job_billing(
    *,
    job_id: str,
    access_key: str,
    access_secret: str,
    provider_address: str | None,
    metrics: dict[str, Any],
    final: bool = True,
) -> bool:
    """POST provider-attested billing metrics for a paid job (#2365).

    Called by shop daemons once the job's usage is known. The report is
    authorized by the job provider's wallet signature over the metrics —
    ``provider_address`` comes from the market's access-token verify
    response, never from request headers — so the buyer-held access token
    cannot attest the provider's usage. The market service stores the
    metrics and, on ``final``, settles the escrow against them — the
    buyer-side auto-release cannot name a partial amount (#1912 relay
    rule), so this report is the only path to metered billing. Never
    raises: a failed report must not fail paid work already delivered; the
    job then falls back to full-lock settlement.
    """

    if not job_id or not access_key or not access_secret or not metrics or not provider_address:
        return False
    signed = _billing_signature(provider_address, job_id, metrics, final)
    if signed is None:
        return False
    try:
        resp = await _verify_client().post(
            f"{MARKET_VERIFY_URL}/v1/market/jobs/{quote(job_id, safe='')}/billing",
            headers={
                "X-Access-Key": access_key,
                "X-Access-Secret": access_secret,
                "X-Job-Id": job_id,
            },
            json={"metrics": metrics, "final": final, **signed},
            timeout=BILLING_TIMEOUT,
        )
    # billing is best-effort; paid work already happened
    except Exception as e:  # noqa: BLE001
        logger.warning("billing report for job %s failed: %s", job_id, e)
        return False
    if resp.status_code >= 400:
        logger.warning("billing report for job %s refused: %s %s", job_id, resp.status_code, resp.text[:200])
        return False
    return True


async def report_request_billing(
    request: Request,
    metrics: dict[str, Any],
    *,
    provider_address: str | None = None,
    final: bool = True,
) -> bool:
    """``report_job_billing`` with the credential triple read off the request.

    The paid route's ``require_job_access`` dependency has already proven
    the triple valid for this job; the daemon replays the same headers on
    the billing POST so the market service binds the report to the serving
    party's job credential. ``provider_address`` must come from that
    verified job record — it selects which provider wallet signs the
    attestation.
    """
    try:
        return await report_job_billing(
            job_id=request.headers.get("X-Job-Id", ""),
            access_key=request.headers.get("X-Access-Key", ""),
            access_secret=request.headers.get("X-Access-Secret", ""),
            provider_address=provider_address,
            metrics=metrics,
            final=final,
        )
    # billing is best-effort; paid work already happened
    except Exception as e:  # noqa: BLE001
        logger.warning("billing report request failed: %s", e)
        return False


async def require_job_access(request: Request) -> dict[str, Any]:
    """FastAPI dependency: 401/403 unless the request carries a valid paid-job token.

    Strict job-id binding (ruling 8222): ``X-Job-Id`` is required and must
    equal the job the token was issued for — a valid token for job A does
    not buy work on job B.
    """
    access_key = request.headers.get("X-Access-Key")
    access_secret = request.headers.get("X-Access-Secret")
    job_id = request.headers.get("X-Job-Id")
    if not access_key or not access_secret:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="access token required")
    if not _ACCESS_KEY_RE.fullmatch(access_key) or not access_secret.isascii():
        # The key must be a single safe path segment and the secret must be
        # ASCII — both ride as header values, and a non-ASCII header raises
        # UnicodeEncodeError in httpx (a 500) instead of a clean rejection
        # (#3091). X-Access-Key is already ASCII-only via the regex.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid access token")
    if not job_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="X-Job-Id required")
    job = await _verify(access_key, access_secret)
    if job is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid access token")
    if job.get("job_id") != job_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="access token not issued for this job",
        )
    # #4384: bind the token to THIS unit — service allowlist + provider
    # wallet — so a cheap job's token cannot buy this unit's work.
    service_type = job.get("service_type")
    if not service_type or service_type not in SHOP_GATE_SERVICE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="access token is not for a service this unit serves",
        )
    provider_address = job.get("provider_address")
    if not provider_address or _provider_signing_key(str(provider_address)) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="access token is not for a provider this host signs for",
        )
    return job
