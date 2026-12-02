"""Upstream proxy retry + bounded-read machinery — exec'd into ``main.py`` (#1860).

This file is NOT an importable module: ``api_gateway/main.py`` reads it and
``exec``s it in its own globals at the position this code used to occupy.
That keeps every global lookup — including the constants tests monkeypatch
on ``api_gateway.main`` (``UPSTREAM_DEADLINE_SECONDS``,
``MAX_RESPONSE_BYTES``) and the env-derived tables ``importlib.reload``
re-reads — resolving exactly as before the split. The guard makes an
accidental direct import fail loudly instead of double-defining the names.
"""

# ruff: noqa: F821
# (names resolve in api_gateway.main's globals at exec time)

if __name__ == "api_gateway.proxy_upstream":
    raise ImportError("proxy_upstream.py is exec'd by api_gateway.main, not imported")

import asyncio
import re
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import httpx
from starlette.datastructures import Headers

if TYPE_CHECKING:
    # Names that live in api_gateway.main's namespace at exec time; imported
    # here only so ruff/mypy resolve them. _upstream_headers is defined by
    # proxy_route.py, exec'd immediately after this file.
    from .main import MAX_RESPONSE_BYTES, SERVICES, UPSTREAM_DEADLINE_SECONDS, _V2_SERVICE_URLS, logger
    from .proxy_route import _upstream_headers


# Errors raised before the request left this process — TCP connect refused,
# connect timeout, pool timeout. Retrying is safe for every method because
# nothing reached upstream.
_UNSENT_REQUEST_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


# APIGW-RETRY-1 (#1667): a client Idempotency-Key alone used to enable
# ambiguous-write retries on EVERY proxied route, but most upstreams do not
# deduplicate the key — a post-send retry could double-apply the write. The
# no-confirm retry path is now an allowlist of (service, upstream-path)
# pairs verified to honor Idempotency-Key dedup. Entries match the UPSTREAM
# path (after the v1 rewrite / v2 verbatim forwarding), not the public
# spelling, so both /v1/... and /api/v2/... routes resolve identically.
# Verified against:
#   coordinator-api contexts/payments/operations.py begin_operation callers
#     (POST /v1/jobs, /v1/jobs/{id}/accept, /v1/payments{,/release,/refund},
#      /v1/escrow/{relay,release,refund}),
#   trading exchange_compat.create_exchange_payment (POST /v1/exchange/create-payment),
#   exchange simple_exchange handlers (_idempotency_key + OperationLedger:
#     POST /api/orders, /api/orders/{id}/cancel, /v1/market/offers[/book]).
# Routes NOT listed — e.g. coordinator job cancel/reject, exchange node
# register/payout, market service writes — get AmbiguousUpstreamError on a
# post-send failure even when the caller sent a key.
_IDEMPOTENT_DEDUP_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("coordinator", re.compile(r"v1/jobs/?$")),
    ("coordinator", re.compile(r"v1/jobs/[^/]+/accept/?$")),
    ("coordinator", re.compile(r"v1/payments/?$")),
    ("coordinator", re.compile(r"v1/payments/[^/]+/(?:release|refund)/?$")),
    ("coordinator", re.compile(r"v1/escrow/(?:relay|release|refund)/?$")),
    ("trading", re.compile(r"v1/exchange/create-payment/?$")),
    ("exchange", re.compile(r"api/orders/?$")),
    ("exchange", re.compile(r"api/orders/[^/]+/cancel/?$")),
    ("exchange", re.compile(r"v1/market/offers/?$")),
    ("exchange", re.compile(r"v1/market/offers/[^/]+/book/?$")),
)


def _upstream_path(service_name: str, target_url: str) -> str:
    """The path portion of ``target_url`` relative to the service's base URL."""
    base = _V2_SERVICE_URLS.get(service_name) or str(SERVICES[service_name]["base_url"])
    if target_url.startswith(base):
        return target_url[len(base) :].lstrip("/")
    return target_url


def _write_retry_is_deduped(service_name: str, upstream_path: str, headers: Headers) -> bool:
    """True when this write may retry ambiguous outcomes: Idempotency-Key
    present AND the upstream route verifiably deduplicates it (#1667)."""
    if "idempotency-key" not in {k.lower() for k in headers.keys()}:
        return False
    path = upstream_path.lstrip("/")
    return any(svc == service_name and pattern.fullmatch(path) for svc, pattern in _IDEMPOTENT_DEDUP_ROUTES)


class AmbiguousUpstreamError(Exception):
    """The upstream may have accepted the request before its response was lost.

    Raised instead of replaying a non-idempotent write; the caller must
    reconcile state (or retry with an Idempotency-Key) rather than risk a
    duplicate side effect.
    """


class _ResponseTooLarge(Exception):
    """Upstream response exceeded GATEWAY_MAX_RESPONSE_BYTES while streaming."""


async def _iter_bounded_body(response: httpx.Response, deadline: float | None) -> AsyncIterator[bytes]:
    """Yield the upstream body under MAX_RESPONSE_BYTES, then close the response.

    MEM-APIGW-RESP-1 (#3900): the gateway streams the body to the client
    instead of accumulating it whole — peak memory per in-flight request
    drops from ~2x the cap (chunk list + ``b"".join``) to one chunk. The
    byte cap and the shared upstream deadline are still enforced, but
    mid-stream: headers are already on the wire, so an overrun or a
    blown deadline can only abort the client connection, never answer 502.
    Responses that DECLARE an over-cap Content-Length are rejected with a
    real 502 inside ``proxy_with_retry`` before this iterator is handed out.
    """
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("upstream deadline elapsed while streaming the response body")
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise _ResponseTooLarge(f"upstream response exceeded {MAX_RESPONSE_BYTES} bytes")
            yield chunk
    finally:
        # However the stream ends — exhausted, over-cap, deadline, or client
        # disconnect cancelling the iterator — the upstream connection is
        # released here rather than leaking until GC (APIGW-OLLAMA-DEPTH2-1).
        await response.aclose()


async def _reject_declared_oversize(response: httpx.Response) -> None:
    """Close + raise _ResponseTooLarge when Content-Length declares over the cap.

    MEM-APIGW-RESP-1: the last point where a real 502 is still possible —
    before any byte reaches the client. Undeclared (chunked) bodies return
    here and are capped mid-stream by ``_iter_bounded_body`` instead.
    """
    declared = response.headers.get("content-length")
    if declared is None:
        return
    try:
        declared_len = int(declared)
    except ValueError:
        return
    if declared_len > MAX_RESPONSE_BYTES:
        await response.aclose()
        raise _ResponseTooLarge(f"upstream response exceeded {MAX_RESPONSE_BYTES} bytes (declared {declared_len})")


async def _send_under_deadline(client: httpx.AsyncClient, request: httpx.Request, deadline: float | None) -> httpx.Response:
    """One proxied attempt: send under the shared deadline; return the OPEN stream.

    ``deadline`` is a ``time.monotonic()`` timestamp shared across all retry
    attempts (APIGW-RETRY-1, #1667) — ``None`` disables the deadline entirely.
    Only the send (through response headers) runs under it; the body streams
    afterwards under ``_iter_bounded_body``, which re-checks the same deadline
    per chunk. The body is deliberately NOT read here: buffering it inside the
    retry loop is what made every in-flight request hold up to the cap twice
    over (MEM-APIGW-RESP-1, #3900).
    """
    if deadline is None:
        return await client.send(request, stream=True)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("upstream deadline exhausted across retries")
    async with asyncio.timeout(remaining):
        return await client.send(request, stream=True)


async def proxy_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    retry_ambiguous: bool = False,
    headers: dict[str, str] | None = None,
    params: httpx.QueryParams | str | None = None,
    content: bytes | None = None,
) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
    """Proxy request with retry logic for transient failures.

    Returns ``(status_code, safe_headers, body_stream)`` — ``body_stream`` is
    the ``_iter_bounded_body`` async iterator over the still-open upstream
    response: chunks are yielded under ``MAX_RESPONSE_BYTES`` and the response
    is closed when the stream ends, so the gateway never buffers an unbounded
    upstream response (APIGW-OLLAMA-DEPTH2-1, #1613; MEM-APIGW-RESP-1, #3900).

    Pre-send failures are retried for every method. Post-send failures —
    send/read timeouts, mid-stream network errors — are ambiguous: the
    upstream may have committed the request before the response was lost, so
    they are retried only for safe methods or writes whose Idempotency-Key the
    upstream deduplicates. Non-idempotent writes get AmbiguousUpstreamError.
    Note the retry window now ends at response headers: a transport failure
    while the body streams to the client aborts the stream instead of
    replaying — replaying after bytes reached the client would duplicate
    them.

    ``UPSTREAM_DEADLINE_SECONDS`` is a TOTAL deadline across all attempts
    (APIGW-RETRY-1, #1667), not a per-attempt budget — three retries used to
    multiply the worst-case upstream wait by the retry count. It also bounds
    the streamed body: ``_iter_bounded_body`` re-checks it per chunk.
    """
    max_retries = 3
    retry_delay = 0.5
    deadline = time.monotonic() + UPSTREAM_DEADLINE_SECONDS if UPSTREAM_DEADLINE_SECONDS > 0 else None
    for attempt in range(max_retries):
        # stream=True: httpx returns after response headers; the body stays on
        # the wire for _iter_bounded_body to pull under the cap. Send-level
        # errors still classify exactly as before (nothing reached upstream).
        request = client.build_request(method, url, headers=headers, params=params, content=content)
        response: httpx.Response | None = None
        try:
            response = await _send_under_deadline(client, request, deadline)
        except _UNSENT_REQUEST_ERRORS:
            if attempt < max_retries - 1:
                logger.warning("Upstream unreachable before send on attempt %s/%s, retrying...", attempt + 1, max_retries)
                await asyncio.sleep(retry_delay * (attempt + 1))
                continue
            raise
        except httpx.TransportError as exc:
            if not retry_ambiguous:
                raise AmbiguousUpstreamError(url) from exc
            if attempt < max_retries - 1:
                logger.warning("Post-send failure on attempt %s/%s, retrying...", attempt + 1, max_retries)
                await asyncio.sleep(retry_delay * (attempt + 1))
                continue
            raise
        if response is None:
            raise httpx.RequestError("Max retries exceeded")
        await _reject_declared_oversize(response)
        return response.status_code, _upstream_headers(response), _iter_bounded_body(response, deadline)
    raise httpx.RequestError("Max retries exceeded")
