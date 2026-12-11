"""
AITBC Ollama shop gate (OLLAMA-PROXY-GATE-1, #841).

Ollama itself is a bare HTTP backend with no auth. This sidecar sits
between node2's nginx ``/ollama/`` location and ``127.0.0.1:11434`` and
applies the same per-job access-token gate as ffmpeg/whisper/hermes
(SHOP-ENDPOINTS-NO-PAYMENT-GATE-1, #803): a buyer call must carry
``X-Access-Key`` + ``X-Access-Secret`` + ``X-Job-Id`` for a paid job.

Only the inference routes a paid offer can legitimately use are exposed;
model-management routes (/api/pull, /api/create, /api/delete, /api/copy,
/api/push, /api/blobs) are not proxied at all and answer 404 here.
``/health`` is the unit's own probe and stays open.

OLLAMA-GATE-EDGE-TRUST-1 (#1937): ``/api/tags`` and ``/api/version`` used to
stay public — "model discovery is not paid work". Live verification on
node2 showed the nginx ``allow`` list in front of this gate can only trust
the edge proxy addresses: every public client
arrives through them, so the IP layer gives no per-client discrimination
and unauthenticated internet traffic could enumerate the shop's model
inventory. Both metadata routes now carry the same ``require_job_access``
dependency as inference — a buyer discovers models through the market
offer list, not through the ollama backend. The edge nginx allowlist still
does its remaining job (keeping non-edge direct hits off the gate); this
change removes the gate's unauthenticated metadata surface entirely.

Paid-call policy (APIGW-OLLAMA-DEPTH2-1, #1613):

- The JSON body is parsed once and validated before anything reaches
  ollama: ``model`` is required, must be in ``OLLAMA_GATE_ALLOWED_MODELS``
  when that allowlist is configured, and must equal the model the paid job
  was issued for (``job.model`` from the market access-token verify
  response) — a token for a llama3.2 job cannot buy a 70B run.
- Resource-heavy request fields are bounded: ``options`` keys that size
  VRAM/RAM/context (``num_ctx``, ``num_predict``, ``num_gpu``, ``num_batch``,
  ``num_thread``, ``num_keep``, ``repeat_last_n``) are capped by env-tunable
  ceilings, and ``keep_alive`` is capped in seconds so a caller cannot pin
  models in VRAM indefinitely (``-1``/forever is rejected).
- Concurrency is bounded: a global semaphore
  (``OLLAMA_GATE_MAX_CONCURRENT``) caps simultaneous upstream streams and a
  second call for the same job id gets an immediate 429 — one client cannot
  stack streams on one job or starve the shop's parallel slots. Callers
  waiting on the global bound time out after ``OLLAMA_GATE_QUEUE_TIMEOUT``
  seconds with 429. Both primitives are ``threading``-based so they behave
  identically under anyio/asyncio test portals.

Streaming is passed through (ollama answers NDJSON chunks), so the proxy
reads and yields the body instead of buffering it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Callable

import httpx
import uvicorn  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse, Response, StreamingResponse  # noqa: E402

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.middleware import register_request_validation_error_handler  # noqa: E402
from aitbc.shop_gate import (  # noqa: E402
    MARKET_VERIFY_URL,
    billing_signing_ready,
    report_request_billing,
    require_job_access,
    service_types_allowlist,
)

configure_logging(level="INFO", service_name="ollama-gate", to_file=True)
logger = get_logger(__name__)

OLLAMA_BACKEND = os.environ.get("OLLAMA_BACKEND_URL", "http://127.0.0.1:11434")
OLLAMA_GATE_PORT = int(os.environ.get("OLLAMA_GATE_PORT", "8271"))
OLLAMA_GATE_BIND = os.environ.get("OLLAMA_GATE_BIND_HOST", "127.0.0.1")
# A generate call can run for a long time; the backend read timeout must
# outlive the longest plausible streamed response, not a request budget.
BACKEND_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=60.0, pool=10.0)
# OLLAMA-GATE-BODY-1 (#1480): the gated proxy used to ``await request.body()``
# with no ceiling — one request could make the sidecar allocate an arbitrary
# body whole. Inference bodies (prompts + optional images) are legitimately
# large but nowhere near this; 32 MiB is generous headroom. Enforced twice:
# on Content-Length up front, and again while streaming so a missing or
# dishonest header cannot bypass it.
MAX_BODY_BYTES = int(os.environ.get("OLLAMA_GATE_MAX_BODY_BYTES", str(32 * 1024 * 1024)))

# ── Paid-call policy knobs (APIGW-OLLAMA-DEPTH2-1, #1613) ──────────────────


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# Comma-separated model allowlist. Empty (the default) allows any model the
# job binding permits — the per-job model check still applies.
_ALLOWED_MODELS = frozenset(m.strip() for m in os.environ.get("OLLAMA_GATE_ALLOWED_MODELS", "").split(",") if m.strip())

# Global bound on simultaneous gated upstream streams; the rest queue up to
# OLLAMA_GATE_QUEUE_TIMEOUT and then get a 429.
_MAX_CONCURRENT = max(1, _env_int("OLLAMA_GATE_MAX_CONCURRENT", 4))
_QUEUE_TIMEOUT = max(0.0, _env_float("OLLAMA_GATE_QUEUE_TIMEOUT", 30.0))
# Bound on tracked per-job locks — a caller cannot mint unbounded lock entries
# by rotating job ids (each entry is tiny, but the map must not grow forever).
_MAX_TRACKED_JOBS = max(1, _env_int("OLLAMA_GATE_MAX_TRACKED_JOBS", 4096))
# #4040: a slot+marker pair older than this is treated as leaked and reaped
# on the next dispatch. Must comfortably outlive the longest legitimate
# stream — the backend read timeout is 600s per gap, so 1200s leaves
# headroom for slow-drip generations while still bounding the leak.
_STALE_SLOT_SECONDS = max(60.0, _env_float("OLLAMA_GATE_SLOT_TIMEOUT", 1200.0))

# Resource ceilings for options that size VRAM/RAM/context. (env, default, min)
_MAX_NUM_CTX = max(1, _env_int("OLLAMA_GATE_MAX_NUM_CTX", 32768))
_MAX_NUM_PREDICT = max(1, _env_int("OLLAMA_GATE_MAX_NUM_PREDICT", 8192))
_MAX_NUM_GPU = max(0, _env_int("OLLAMA_GATE_MAX_NUM_GPU", 48))
_MAX_NUM_BATCH = max(1, _env_int("OLLAMA_GATE_MAX_NUM_BATCH", 256))
_MAX_NUM_THREAD = max(1, _env_int("OLLAMA_GATE_MAX_NUM_THREAD", 32))
_OPTION_CAPS: dict[str, tuple[int, int]] = {
    "num_ctx": (_MAX_NUM_CTX, 512),
    "num_predict": (_MAX_NUM_PREDICT, 1),
    "num_gpu": (_MAX_NUM_GPU, 0),
    "num_batch": (_MAX_NUM_BATCH, 1),
    "num_thread": (_MAX_NUM_THREAD, 1),
    "num_keep": (_MAX_NUM_CTX, 0),
    "repeat_last_n": (_MAX_NUM_CTX, -1),
}

# keep_alive pins a model in memory; cap the pin duration. -1 (forever) and
# durations over the cap are rejected; 0 (unload immediately) stays allowed.
_MAX_KEEP_ALIVE_SECONDS = max(0.0, _env_float("OLLAMA_GATE_MAX_KEEP_ALIVE_SECONDS", 3600.0))
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h)?$")
_DURATION_UNIT = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

# Paid inference routes — gated. Everything else ollama serves is not proxied.
_GATED_POSTS = ("/api/generate", "/api/chat", "/api/embed", "/api/embeddings")
# /api/tags + /api/version are gated too (#1937) via explicit routes below;
# only /health stays unauthenticated.

_HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding"}

_client: httpx.AsyncClient | None = None
# Concurrency primitives are threading-based on purpose: asyncio.Lock /
# Semaphore bind to the first event loop that awaits them, which breaks under
# per-test anyio portals; threading primitives are loop-agnostic and the
# check-and-add below is already atomic under the GIL.
_inflight = threading.BoundedSemaphore(_MAX_CONCURRENT)
_inflight_jobs: set[str] = set()
# job_id -> monotonic acquire time, for entries that hold a semaphore slot.
# Waiting (not yet acquired) markers are absent — they self-clean via the
# queue timeout and can never be stale inside _STALE_SLOT_SECONDS anyway.
_job_acquired: dict[str, float] = {}
_jobs_mu = threading.Lock()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    global _client
    _client = httpx.AsyncClient(base_url=OLLAMA_BACKEND, timeout=BACKEND_TIMEOUT)
    logger.info("ollama-gate up: backend=%s", OLLAMA_BACKEND)
    yield
    if _client is not None:
        await _client.aclose()


app = FastAPI(title="AITBC Ollama Gate", version="1.0.0", lifespan=_lifespan)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)


# /health probes the ollama backend with this budget — short enough that a
# wedged backend cannot stall the probe, long enough for a local hop.
_HEALTH_BACKEND_TIMEOUT = 2.0


@app.get("/health")
async def health() -> Response:
    """Real readiness, not a static green (#4044).

    Probes the ollama backend, reports free concurrency slots and whether
    this host can sign billing reports at all, and answers 503 when any of
    them is degraded — a dead ollama, an unsigned-billing gate, or a fully
    leaked slot pool must not show healthy while every paid call fails.
    """
    degraded: list[str] = []
    backend_up = False
    if _client is None:
        degraded.append("backend client not initialized")
    else:
        try:
            upstream = await _client.get("/api/version", timeout=_HEALTH_BACKEND_TIMEOUT)
            backend_up = upstream.status_code < 500
        except httpx.HTTPError:
            backend_up = False
    if not backend_up:
        degraded.append("ollama backend unreachable")
    free_slots = _inflight._value
    if free_slots <= 0:
        degraded.append("all inference slots busy")
    signing_ready = billing_signing_ready()
    if not signing_ready:
        degraded.append("billing signing not configured")
    # #4415: an empty SHOP_GATE_SERVICE_TYPES 403s every gated call — the
    # unit must not report healthy while it cannot serve a paid job.
    if not service_types_allowlist():
        degraded.append("service-type allowlist unset")
    return JSONResponse(
        status_code=503 if degraded else 200,
        content={
            "status": "healthy" if not degraded else "degraded",
            "service": "ollama-gate",
            "backend": "up" if backend_up else "down",
            "inflight_free_slots": free_slots,
            "inflight_max": _MAX_CONCURRENT,
            "billing_signing": "ready" if signing_ready else "unconfigured",
            "market_verify_url": MARKET_VERIFY_URL,
        },
    )


@app.get("/api/version")
async def api_version(job: Annotated[dict[str, Any], Depends(require_job_access)]) -> Response:
    # `job` is unused: the token proves a paid job exists; GETs carry no body
    # to bind against the job's model.
    return await _proxy_get("/api/version")


@app.get("/api/tags")
async def api_tags(job: Annotated[dict[str, Any], Depends(require_job_access)]) -> Response:
    return await _proxy_get("/api/tags")


# APIGW-OLLAMA-DEPTH2-1 (#1613): the gated GETs (/api/tags, /api/version)
# were buffered unbounded via resp.content — cap them like the gated POST path.
_PROXY_GET_MAX_BYTES = int(os.getenv("OLLAMA_GATE_PROXY_GET_MAX_BYTES", str(16 * 1024 * 1024)))


async def _proxy_get(path: str) -> Response:
    if _client is None:
        return JSONResponse(status_code=503, content={"error": "upstream unavailable"})
    upstream = await _client.send(_client.build_request("GET", path), stream=True)
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in upstream.aiter_bytes():
            total += len(chunk)
            if total > _PROXY_GET_MAX_BYTES:
                return JSONResponse(status_code=502, content={"error": "upstream response too large"})
            chunks.append(chunk)
    finally:
        await upstream.aclose()
    return Response(
        content=b"".join(chunks),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )


def _keep_alive_seconds(value: Any) -> float | None:
    """Seconds for an ollama keep_alive value, or None when out of bounds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        match = _DURATION_RE.fullmatch(value.strip())
        if match is None:
            return None
        seconds = float(match.group(1)) * _DURATION_UNIT[match.group(2) or "s"]
    else:
        return None
    # Chained comparison is False for NaN — json.loads admits the literal,
    # and "x < 0 or x > max" is False for NaN too (#2915).
    if not (0.0 <= seconds <= _MAX_KEEP_ALIVE_SECONDS):
        return None
    return seconds


def _validate_options(options: Any) -> tuple[int, str] | None:
    """Bound resource-heavy ``options`` keys; other keys pass through."""
    if not isinstance(options, dict):
        return 400, "options must be an object"
    for key, value in options.items():
        cap = _OPTION_CAPS.get(str(key))
        if cap is None:
            continue
        limit, minimum = cap
        if isinstance(value, bool) or not isinstance(value, int):
            return 400, f"option {key} must be an integer"
        if value < minimum or value > limit:
            return 400, f"option {key} out of bounds"
    return None


def _validate_paid_body(payload: Any, job: dict[str, Any]) -> tuple[int, str] | None:
    """Return ``(status, error)`` when the gated request body violates policy."""
    if not isinstance(payload, dict):
        return 400, "request body must be a JSON object"
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip() or len(model) > 256:
        return 400, "model is required"
    if _ALLOWED_MODELS and model not in _ALLOWED_MODELS:
        return 403, "model is not available on this shop"
    # Job<->model binding: the access token was issued for one paid model;
    # body.model must be exactly that model. #4042: fail closed when the
    # verified job names no model — the market resolves it from the offer's
    # SoftwareService row, so a missing value means the offer could not be
    # resolved and there is nothing honest to bind against. Previously such
    # jobs skipped the check entirely and ran ANY model ollama holds at the
    # offer's price.
    job_model = job.get("model")
    if not isinstance(job_model, str) or not job_model:
        return 403, "paid job does not name a model"
    if model != job_model:
        return 403, "model does not match the paid job"
    options = payload.get("options")
    if options is not None:
        error = _validate_options(options)
        if error is not None:
            return error
    if "keep_alive" in payload and _keep_alive_seconds(payload["keep_alive"]) is None:
        return 400, "keep_alive out of bounds"
    return None


# Routes whose output length num_predict bounds. Embed calls have no
# generation budget to derive — their usage is prompt-side.
_OUTPUT_BOUND_PATHS = ("/api/generate", "/api/chat")


def _gate_paid_request(payload: Any, job: dict[str, Any], path: str) -> tuple[tuple[int, str] | None, bytes | None]:
    """Paid-call policy gate: body validation + output bound (#4043).

    Returns ``(error, None)`` on refusal or ``(None, body)`` where ``body``
    is the re-serialized request when the output bound rewrote it, else
    None (forward the original bytes).
    """
    error = _validate_paid_body(payload, job)
    if error is not None:
        return error, None
    bound_error, mutated = _apply_paid_output_bound(payload, job, path)
    if bound_error is not None:
        return bound_error, None
    return None, json.dumps(payload).encode() if mutated else None


def _paid_token_budget(job: dict[str, Any]) -> int | None:
    """Output tokens the locked escrow buys at the offer's unit price.

    The verify response carries ``escrow_amount`` and ``unit_price`` from
    the offer's SoftwareService row — the same numbers settlement clamps
    the charge to. ``None`` when either is missing/unparseable (unpriced
    job): the call then keeps the static ``_MAX_NUM_PREDICT`` ceiling.
    """
    try:
        escrow = Decimal(str(job.get("escrow_amount")))
        price = Decimal(str(job.get("unit_price")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not escrow.is_finite() or not price.is_finite() or escrow <= 0 or price <= 0:
        return None
    return int(escrow / price * 1000)


def _apply_paid_output_bound(payload: Any, job: dict[str, Any], path: str) -> tuple[tuple[int, str] | None, bool]:
    """Tie ``options.num_predict`` to what the paid lock buys (#4043).

    Returns ``((status, error), False)`` on refusal, ``(None, mutated)``
    otherwise. The budget is ``escrow_amount / unit_price`` thousand-token
    units — exactly what settlement can charge — so output beyond it was
    always free. Injects the cap when the caller sent none and clamps a
    larger request down to it; embed routes are untouched.
    """
    if path not in _OUTPUT_BOUND_PATHS or not isinstance(payload, dict):
        return None, False
    budget = _paid_token_budget(job)
    if budget is None:
        return None, False
    if budget < 1:
        return (402, "paid escrow does not cover token generation"), False
    cap = min(budget, _MAX_NUM_PREDICT)
    options = payload.get("options")
    if options is None:
        options = {}
        payload["options"] = options
    elif not isinstance(options, dict):
        # _validate_options already rejected non-dict options upstream.
        return None, False
    requested = options.get("num_predict")
    if requested is None:
        options["num_predict"] = cap
        return None, True
    if isinstance(requested, int) and not isinstance(requested, bool) and requested > cap:
        options["num_predict"] = cap
        return None, True
    return None, False


async def _read_bounded_body(request: Request) -> bytes:
    """Request body under MAX_BODY_BYTES, or 413 — header check plus stream cap."""
    length = request.headers.get("content-length")
    if length is not None:
        try:
            declared = int(length)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content-length") from None
        if declared < 0:
            raise HTTPException(status_code=400, detail="invalid content-length")
        if declared > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request body too large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _proxy_gated(request: Request, path: str, job: dict[str, Any], release: Callable[[], None]) -> Response:
    """Stream a gated POST to the ollama backend and stream the answer back.

    ``release`` frees the concurrency slot + per-job marker. It runs when the
    response stream finishes (or the client disconnects), NOT when this
    coroutine returns — a StreamingResponse body is consumed after the
    handler returns, so releasing here would let bounds lapse mid-generation
    (#1613).
    """
    if _client is None:
        release()
        return JSONResponse(status_code=503, content={"error": "upstream unavailable"})
    body = await _read_bounded_body(request)
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        release()
        return JSONResponse(status_code=400, content={"error": "request body must be valid JSON"})
    policy_error, forwarded = _gate_paid_request(payload, job, path)
    if policy_error is not None:
        status_code, message = policy_error
        logger.info("ollama-gate policy reject on %s: %s", path, message)
        release()
        return JSONResponse(status_code=status_code, content={"error": message})
    if forwarded is not None:
        body = forwarded
    try:
        upstream = await _client.send(
            _client.build_request("POST", path, content=body, headers={"content-type": "application/json"}),
            stream=True,
        )
    except httpx.ConnectError:
        # #4044: backend connect failures are a bad gateway, not a gate bug —
        # the old path let them escape as a bare 500 "internal gate error".
        release()
        return _error(502, "ollama backend unreachable")
    except httpx.TimeoutException:
        release()
        return _error(504, "ollama backend timed out")
    headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP}

    # #2365/#4041: every *served* call must end with a billing report — the
    # market CASes the job to COMPLETED on a final report, which is what
    # kills the access token. The tracker closes the four audit leak paths:
    # embed routes bill on ``prompt_eval_count``; usage is tracked per
    # complete NDJSON line instead of only from a bounded tail, so a final
    # object larger than the tail still bills; a stream closed early bills
    # an estimate of what was delivered; and the report result is checked
    # so an unsigned/failed report logs at error level instead of vanishing.
    tracker = _StreamBilling()

    async def _stream():
        # #4040: release() sits in an outer finally that does nothing else.
        # A client disconnect cancels this generator inside the inner
        # finally's awaits — before this fix release() was the last
        # statement of that same finally, so a cancel during aclose() or
        # the billing POST leaked the semaphore slot and the per-job
        # marker until restart (four leaks = universal 429).
        try:
            try:
                async for chunk in upstream.aiter_bytes():
                    tracker.feed(chunk)
                    yield chunk
            finally:
                await upstream.aclose()
                tracker.finish()
                metrics = tracker.metrics(path=path, payload=payload)
                if metrics is not None:
                    await _report_billing_shielded(request, job, metrics)
        finally:
            release()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        headers=headers,
        media_type=upstream.headers.get("content-type"),
    )


_EMBED_PATHS = ("/api/embed", "/api/embeddings")
# Bounded tail kept for the regex usage fallback; a single NDJSON line
# longer than _BILLING_LINE_BYTES is not accumulated for parsing.
_BILLING_TAIL_BYTES = 256 * 1024
_BILLING_LINE_BYTES = 1024 * 1024
# ~4 chars per token is the standard heuristic; used only for abort
# estimates — completed calls always bill ollama's own counters.
_CHARS_PER_TOKEN = 4
_USAGE_COUNT_RE = re.compile(r'"(eval_count|prompt_eval_count)"\s*:\s*(\d+)')
# Salvage response text from a truncated NDJSON line (client abort leaves
# the last chunk half-written): the estimate only needs the character count.
_RESPONSE_TEXT_RE = re.compile(rb'"(?:response|content)"\s*:\s*"((?:[^"\\]|\\.)*)')


def _usage_counts(data: Any) -> tuple[int | None, int | None]:
    """``(eval_count, prompt_eval_count)`` from one parsed ollama object."""
    if not isinstance(data, dict):
        return None, None

    def _count(key: str) -> int | None:
        value = data.get(key)
        if isinstance(value, bool):
            return None
        if isinstance(value, int) and value >= 0:
            return value
        if isinstance(value, float) and value >= 0:
            return int(value)
        return None

    return _count("eval_count"), _count("prompt_eval_count")


def _usage_counts_from_text(text: str) -> tuple[int | None, int | None]:
    """Last ``eval_count``/``prompt_eval_count`` integers in raw NDJSON text.

    Fallback for a final object too large to parse (single-document
    ``stream=false`` replies, giant embed vectors): ollama serializes the
    usage counters at the end of the final object, so the last regex match
    in the bounded tail is the attested figure even when the JSON itself
    is truncated away.
    """
    eval_count = prompt_count = None
    for match in _USAGE_COUNT_RE.finditer(text):
        value = int(match.group(2))
        if match.group(1) == "eval_count":
            eval_count = value
        else:
            prompt_count = value
    return eval_count, prompt_count


def _embed_prompt_chars(payload: Any) -> int:
    """Rough prompt size for an embed request — the abort-time billing
    estimate when ollama never reported ``prompt_eval_count``."""
    if not isinstance(payload, dict):
        return 0
    total = 0
    inputs = payload.get("input")
    if isinstance(inputs, str):
        total += len(inputs)
    elif isinstance(inputs, list):
        for item in inputs:
            if isinstance(item, str):
                total += len(item)
    prompt = payload.get("prompt")
    if isinstance(prompt, str):
        total += len(prompt)
    return total


def _billing_metrics(
    *,
    path: str,
    payload: Any,
    eval_count: int | None,
    prompt_eval_count: int | None,
    response_chars: int,
    delivered_bytes: int,
) -> dict[str, int] | None:
    """Best-effort billing metrics for a finished upstream stream (#4041).

    Returns None only when the call never served anything — an upstream
    error with an empty body leaves the job usable for a retry. Every
    other outcome reports *something* so the market CASes the job to
    COMPLETED and the access token dies with it:

    - real ``eval_count`` (generate/chat) wins — and #4045: the raw
      ``prompt_eval_count`` rides along so the market can price prompt
      tokens too (per_1k_tokens covers every token ollama processed);
    - embed routes bill ``prompt_eval_count`` under ``eval_count`` only —
      no ``prompt_eval_count`` key, so the market's sum cannot double-bill;
    - a stream closed early bills an estimate of the delivered work
      (response text for generate/chat, request input for embed);
    - anything else served bills a single token — economically nil but it
      closes the job instead of leaving an unbilled live token.
    """
    if eval_count is not None:
        metrics = {"eval_count": eval_count}
        if prompt_eval_count is not None:
            metrics["prompt_eval_count"] = prompt_eval_count
        return metrics
    served = delivered_bytes > 0 or response_chars > 0
    if not served:
        return None
    if path in _EMBED_PATHS:
        if prompt_eval_count is not None:
            return {"eval_count": prompt_eval_count}
        estimate = (_embed_prompt_chars(payload) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN
        return {"eval_count": max(1, estimate)}
    if prompt_eval_count is not None:
        # Non-embed route that still reported only prompt tokens.
        return {"eval_count": prompt_eval_count}
    if response_chars > 0:
        return {"eval_count": max(1, (response_chars + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)}
    return {"eval_count": 1}


class _StreamBilling:
    """Incremental usage tracker for one proxied ollama stream (#4041).

    Fed every upstream chunk; ``finish()`` flushes the trailing partial
    line and backfills usage counters from the bounded tail; ``metrics()``
    reduces the observations to the report the market settlement reads.
    """

    def __init__(self) -> None:
        self.tail = bytearray()
        self.line_buf = bytearray()
        self.eval_count: int | None = None
        self.prompt_eval_count: int | None = None
        self.response_chars = 0
        self.delivered_bytes = 0

    def feed(self, chunk: bytes) -> None:
        self.delivered_bytes += len(chunk)
        self.tail.extend(chunk)
        if len(self.tail) > _BILLING_TAIL_BYTES:
            del self.tail[:-_BILLING_TAIL_BYTES]
        self.line_buf.extend(chunk)
        while True:
            nl = self.line_buf.find(b"\n")
            if nl < 0:
                break
            self._feed_line(bytes(self.line_buf[:nl]))
            del self.line_buf[: nl + 1]
        if len(self.line_buf) > _BILLING_LINE_BYTES:
            # One giant line (stream=false document): stop buffering it;
            # the tail regex still extracts the usage fields.
            self.line_buf.clear()

    def finish(self) -> None:
        # The stream's last line may lack a trailing newline.
        self._feed_line(bytes(self.line_buf))
        self.line_buf.clear()
        # Fill any usage figure the line parser missed — an oversized
        # final object still leaves eval_count/prompt_eval_count inside
        # the bounded tail (ollama writes them at the object's end).
        ev, pr = _usage_counts_from_text(bytes(self.tail).decode("utf-8", errors="replace"))
        if ev is not None and self.eval_count is None:
            self.eval_count = ev
        if pr is not None and self.prompt_eval_count is None:
            self.prompt_eval_count = pr

    def metrics(self, *, path: str, payload: Any) -> dict[str, int] | None:
        return _billing_metrics(
            path=path,
            payload=payload,
            eval_count=self.eval_count,
            prompt_eval_count=self.prompt_eval_count,
            response_chars=self.response_chars,
            delivered_bytes=self.delivered_bytes,
        )

    def _feed_line(self, line: bytes) -> None:
        if not line or len(line) > _BILLING_LINE_BYTES:
            return
        try:
            self._note_object(json.loads(line))
            return
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
            pass
        # Truncated final line (client went away mid-chunk): the JSON will
        # not parse but the response text it carried was still delivered —
        # count it toward the abort estimate.
        for match in _RESPONSE_TEXT_RE.finditer(line):
            self.response_chars += len(match.group(1))

    def _note_object(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        ev, pr = _usage_counts(data)
        if ev is not None:
            self.eval_count = ev
        if pr is not None:
            self.prompt_eval_count = pr
        # generate answers ``response``; chat answers ``message.content``.
        value = data.get("response")
        if isinstance(value, str):
            self.response_chars += len(value)
        message = data.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                self.response_chars += len(content)


# Strong refs for billing reports detached by cancellation (#4040) —
# asyncio only weakly references tasks, so an untracked create_task can be
# garbage-collected mid-flight.
_BILLING_TASKS: set[asyncio.Task[None]] = set()


async def _report_billing_shielded(request: Request, job: dict[str, Any], metrics: dict[str, int]) -> None:
    """Await the billing report unless the stream is being cancelled.

    On cancellation the report continues as a tracked detached task — the
    provider still attests the served work, and teardown never waits on
    the market round-trip. The market only needs the POST to land
    eventually; it does not need to complete before the slot frees.
    """
    task = asyncio.ensure_future(_report_billing(request, job, metrics))
    _BILLING_TASKS.add(task)
    task.add_done_callback(_BILLING_TASKS.discard)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        pass


async def _report_billing(request: Request, job: dict[str, Any], metrics: dict[str, int]) -> None:
    """Attest ``metrics`` for the job; log loudly when it cannot land.

    Settlement prices the escrow from this attestation; the provider
    wallet signs it (``provider_address`` comes from the verified job
    record, never request headers). A missed report degrades to
    full-lock settlement and leaves the job usable and unbilled, so a
    False return or a raise is an error, not a warning (#4041). Never
    raises — billing must not break the stream's teardown.
    """
    try:
        reported = await report_request_billing(
            request,
            metrics,
            provider_address=job.get("provider_address"),
        )
    # billing is best-effort
    except Exception as e:  # noqa: BLE001
        reported = False
        logger.error("ollama-gate billing report raised for job %s: %s", job.get("job_id"), e)
    if not reported:
        logger.error(
            "ollama-gate billing report NOT accepted for job %s (metrics=%s) — "
            "job stays live and unbilled until the sweeper refunds",
            job.get("job_id"),
            metrics,
        )


def _eval_count_from_tail(tail: bytes) -> int | None:
    """Extract ``eval_count`` from the last JSON object in an ollama reply tail.

    Ollama answers NDJSON chunks (``stream=true``) or one JSON object
    (``stream=false``); the billing field lives in the final object. Try the
    last few non-empty lines first, then the whole tail as a single JSON
    document. Returns None when nothing parseable carries the field — an
    aborted stream simply reports no billing.
    """
    if not tail:
        return None
    text = tail.decode("utf-8", errors="replace")
    candidates = [line.strip() for line in text.splitlines() if line.strip()][-3:]
    candidates.append(text.strip())
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            value = data.get("eval_count")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
            if isinstance(value, float) and value >= 0:
                return int(value)
    return None


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": message})


def _reap_stale_slots_locked() -> None:
    """Evict slot+marker pairs older than ``_STALE_SLOT_SECONDS`` (#4040).

    Caller must hold ``_jobs_mu``. A leaked pair — a teardown cancelled
    before ``release()`` — would otherwise hold a semaphore slot and a job
    marker until restart; four leaks and every paid call answers 429. The
    semaphore release is guarded: if the evicted stream's own ``release()``
    runs later it hits the bound and is refused, which is the correct
    accounting.
    """
    now = time.monotonic()
    stale = [job_id for job_id, ts in _job_acquired.items() if now - ts > _STALE_SLOT_SECONDS]
    for job_id in stale:
        _job_acquired.pop(job_id, None)
        _inflight_jobs.discard(job_id)
        try:
            _inflight.release()
        except ValueError:
            pass
        logger.warning("ollama-gate reaped stale in-flight slot for job %s", job_id)


async def _dispatch_gated(request: Request, path: str, job: dict[str, Any]) -> Response:
    """Bound concurrency: one in-flight call per job, capped globally."""
    job_id = str(job.get("job_id") or request.headers.get("X-Job-Id") or "")
    # Per-job serialization by rejection: a second call for the same paid job
    # gets an immediate 429 instead of queueing behind a possibly 10-minute
    # generate. Check-and-add is atomic — no await between them.
    with _jobs_mu:
        _reap_stale_slots_locked()
        if job_id in _inflight_jobs:
            return _error(429, "job already has a call in flight")
        if len(_inflight_jobs) >= _MAX_TRACKED_JOBS:
            logger.warning("ollama-gate tracked-job bound reached; rejecting %s", job_id)
            return _error(429, "too many tracked jobs")
        _inflight_jobs.add(job_id)

    try:
        # The semaphore wait runs in a worker thread so the event loop is not
        # blocked; bounded so callers get a 429 instead of hanging behind a
        # long generate.
        acquired = await asyncio.to_thread(_inflight.acquire, True, _QUEUE_TIMEOUT)
    except BaseException:
        with _jobs_mu:
            _inflight_jobs.discard(job_id)
        raise
    if not acquired:
        with _jobs_mu:
            _inflight_jobs.discard(job_id)
        return _error(429, "gate queue timeout")

    with _jobs_mu:
        _job_acquired[job_id] = time.monotonic()

    released = False

    def _release() -> None:
        """Free the semaphore + job marker exactly once (#1613)."""
        nonlocal released
        if released:
            return
        released = True
        try:
            _inflight.release()  # threading.BoundedSemaphore.release is sync
        except ValueError:
            # The reaper already returned this slot (#4040) — the late
            # release is the duplicate and the bound refuses it, which is
            # the correct accounting.
            pass
        with _jobs_mu:
            _job_acquired.pop(job_id, None)
            _inflight_jobs.discard(job_id)

    try:
        # The slot is held until the response stream ends — see
        # _proxy_gated's docstring. On success _stream()'s finally calls
        # _release(); here we only release when _proxy_gated raises
        # before returning a response (early-error paths inside
        # _proxy_gated release themselves).
        return await _proxy_gated(request, path, job, _release)
    except BaseException:
        _release()
        raise


def _gated_handler(path: str):
    async def _handler(request: Request, job: Annotated[dict[str, Any], Depends(require_job_access)]) -> Response:
        return await _dispatch_gated(request, path, job)

    return _handler


for _path in _GATED_POSTS:
    # One route object per path so the OpenAPI surface names them; all share
    # the same handler and the same dependency (injected as `job` so the
    # handler can bind body.model to the paid job's model).
    app.add_api_route(_path, _gated_handler(_path), methods=["POST"])


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled error on %s: %s: %s", request.url.path, type(exc).__name__, exc)
    return JSONResponse(status_code=500, content={"error": "internal gate error"})


if __name__ == "__main__":
    uvicorn.run(app, host=OLLAMA_GATE_BIND, port=OLLAMA_GATE_PORT, log_level="info", log_config=None)
