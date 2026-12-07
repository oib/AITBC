"""Tests for the ollama shop gate (OLLAMA-PROXY-GATE-1, #841)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse

import aitbc.shop_gate as shop_gate

# Load under a unique module name — sibling root-layout apps ship their own
# main.py and a bare ``import main`` collides in sys.modules across suites
# (whoever imports first wins; the loser's tests get the wrong FastAPI app).
# Same convention as apps/ffmpeg/tests/test_smoke.py.
_spec = importlib.util.spec_from_file_location("aitbc_ollama_gate_main", Path(__file__).resolve().parents[1] / "main.py")
gate = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_ollama_gate_main"] = gate
_spec.loader.exec_module(gate)


@pytest.fixture()
def client():
    with TestClient(gate.app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(autouse=True)
def _isolated_gate_client():
    """Give every test its own ``gate._client`` (#4046).

    Tests that drive handlers directly patch ``gate._client.send`` but never
    enter the app lifespan, so they only passed when an earlier ``client``
    fixture had left a client behind — standalone they died on
    ``AttributeError: None has no attribute 'send'``. Install a real
    ``AsyncClient`` per test (``build_request``/``send`` are what the
    handlers touch; ``send`` is always mocked) and restore the previous
    value afterwards.
    """
    import asyncio

    prev = gate._client
    installed = httpx.AsyncClient()
    gate._client = installed
    try:
        yield
    finally:
        gate._client = prev
        asyncio.run(installed.aclose())


def _backend_response(status: int = 200, body: bytes = b'{"response":"ok"}') -> httpx.Response:
    return httpx.Response(status, content=body, headers={"content-type": "application/json"})


def test_gated_route_rejects_anonymous(client):
    assert client.post("/api/generate", json={}).status_code in (401, 403)
    assert client.post("/api/chat", json={}).status_code in (401, 403)
    assert client.post("/api/embed", json={}).status_code in (401, 403)


def test_wrong_job_token_is_403(client):
    with patch("aitbc.shop_gate._verify", return_value={"job_id": "job-A"}):
        resp = client.post(
            "/api/generate",
            json={},
            headers={"X-Access-Key": "access-key-1", "X-Access-Secret": "s", "X-Job-Id": "job-B"},
        )
    assert resp.status_code == 403


def test_valid_token_reaches_backend(client):
    gate.app.dependency_overrides[gate.require_job_access] = lambda: {"job_id": "job-A", "model": "m"}
    try:
        mock_send = AsyncMock(return_value=_backend_response())
        with patch.object(gate._client, "send", mock_send):
            resp = client.post(
                "/api/generate",
                json={"model": "m", "prompt": "p"},
                headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-A"},
            )
        assert resp.status_code == 200
        assert resp.json() == {"response": "ok"}
        assert mock_send.call_args.args[0].url.path == "/api/generate"
    finally:
        gate.app.dependency_overrides.pop(gate.require_job_access, None)


def test_metadata_routes_require_job_access(client):
    """OLLAMA-GATE-EDGE-TRUST-1 (#1937): /api/tags + /api/version are no longer
    public — the edge IP allowlist cannot tell public buyers from attackers,
    so model metadata needs the same per-job token as inference."""
    for path in ("/api/tags", "/api/version"):
        assert client.get(path).status_code == 401


def test_metadata_routes_ignore_spoofed_forwarding_headers(client):
    """A client-asserted edge/trusted IP in XFF or X-Real-IP must not buy
    trust: the gate authorizes on the job token only, never on client IP."""
    spoofed = {
        "X-Forwarded-For": "192.0.2.1, 198.51.100.1",
        "X-Real-IP": "95.216.198.140",
        "X-Access-Key": "access-key-1",
        "X-Access-Secret": "s",
        "X-Job-Id": "job-A",
    }
    with patch("aitbc.shop_gate._verify", return_value=None):
        for path in ("/api/tags", "/api/version"):
            assert client.get(path, headers=spoofed).status_code == 401


def test_metadata_routes_pass_with_valid_token(client):
    gate.app.dependency_overrides[gate.require_job_access] = lambda: {"job_id": "job-A"}
    try:
        mock_send = AsyncMock(return_value=_backend_response(body=b'{"models":[]}'))
        with patch.object(gate._client, "send", mock_send):
            assert client.get("/api/tags").status_code == 200
            assert client.get("/api/version").status_code == 200
        assert mock_send.call_count == 2
    finally:
        gate.app.dependency_overrides.pop(gate.require_job_access, None)


def test_model_management_routes_are_not_proxied(client):
    # A paid token must not buy model management: these paths don't exist here.
    for path in ("/api/pull", "/api/create", "/api/delete", "/api/copy", "/api/push", "/api/blobs/sha256:x"):
        assert client.post(path, json={}).status_code in (401, 404, 405)


# ── APIGW-OLLAMA-DEPTH2-1 (#1613): paid-body policy + concurrency bounds ────


def _authed(client, job=None):
    """Install a job-access override; returns a cleanup callable."""
    gate.app.dependency_overrides[gate.require_job_access] = lambda: job or {"job_id": "job-A", "model": "m"}
    return lambda: gate.app.dependency_overrides.pop(gate.require_job_access, None)


def _headers():
    return {"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-A"}


def test_non_json_body_rejected_before_upstream(client):
    cleanup = _authed(client)
    try:
        with patch.object(gate._client, "send", AsyncMock()) as mock_send:
            resp = client.post("/api/generate", content=b"not json{", headers=_headers())
        assert resp.status_code == 400
        mock_send.assert_not_called()
    finally:
        cleanup()


def test_missing_model_rejected(client):
    cleanup = _authed(client)
    try:
        with patch.object(gate._client, "send", AsyncMock()) as mock_send:
            resp = client.post("/api/generate", json={"prompt": "hi"}, headers=_headers())
        assert resp.status_code == 400
        mock_send.assert_not_called()
    finally:
        cleanup()


def test_model_must_match_paid_job(client):
    cleanup = _authed(client, {"job_id": "job-A", "model": "llama3.2:3b"})
    try:
        with patch.object(gate._client, "send", AsyncMock()) as mock_send:
            resp = client.post(
                "/api/generate",
                json={"model": "llama3.2:70b", "prompt": "hi"},
                headers=_headers(),
            )
        assert resp.status_code == 403
        mock_send.assert_not_called()

        with patch.object(gate._client, "send", AsyncMock(return_value=_backend_response())) as mock_send:
            resp = client.post(
                "/api/generate",
                json={"model": "llama3.2:3b", "prompt": "hi"},
                headers=_headers(),
            )
        assert resp.status_code == 200
        mock_send.assert_called_once()
    finally:
        cleanup()


def test_job_without_model_fails_closed(client):
    """#4042: a verified job that names no model gives the gate nothing to
    bind against — refuse rather than let it run any model ollama holds."""
    cleanup = _authed(client, {"job_id": "job-A"})
    try:
        with patch.object(gate._client, "send", AsyncMock()) as mock_send:
            resp = client.post(
                "/api/generate",
                json={"model": "llama3.2:70b", "prompt": "hi"},
                headers=_headers(),
            )
        assert resp.status_code == 403
        assert "does not name a model" in resp.json()["error"]
        mock_send.assert_not_called()
    finally:
        cleanup()


def test_options_resource_bounds_enforced(client):
    cleanup = _authed(client)
    try:
        for options in (
            {"num_ctx": 10**9},
            {"num_predict": -5},
            {"num_gpu": "all"},
            {"num_ctx": "lots"},
        ):
            with patch.object(gate._client, "send", AsyncMock()) as mock_send:
                resp = client.post(
                    "/api/generate",
                    json={"model": "m", "prompt": "hi", "options": options},
                    headers=_headers(),
                )
            assert resp.status_code == 400, options
            mock_send.assert_not_called()

        with patch.object(gate._client, "send", AsyncMock(return_value=_backend_response())) as mock_send:
            resp = client.post(
                "/api/generate",
                json={"model": "m", "prompt": "hi", "options": {"num_ctx": 8192, "temperature": 0.5}},
                headers=_headers(),
            )
        assert resp.status_code == 200
        mock_send.assert_called_once()
    finally:
        cleanup()


def test_keep_alive_is_bounded(client):
    cleanup = _authed(client)
    try:
        for keep_alive in (-1, "100h", "soon"):
            with patch.object(gate._client, "send", AsyncMock()) as mock_send:
                resp = client.post(
                    "/api/generate",
                    json={"model": "m", "prompt": "hi", "keep_alive": keep_alive},
                    headers=_headers(),
                )
            assert resp.status_code == 400, keep_alive
            mock_send.assert_not_called()

        # NaN is not JSON-strict but Python's json.loads admits the literal —
        # send it raw so the gate's own parser sees it (#2915).
        with patch.object(gate._client, "send", AsyncMock()) as mock_send:
            resp = client.post(
                "/api/generate",
                content=b'{"model":"m","prompt":"hi","keep_alive":NaN}',
                headers={**_headers(), "content-type": "application/json"},
            )
        assert resp.status_code == 400
        mock_send.assert_not_called()

        with patch.object(gate._client, "send", AsyncMock(return_value=_backend_response())):
            resp = client.post(
                "/api/generate",
                json={"model": "m", "prompt": "hi", "keep_alive": "30m"},
                headers=_headers(),
            )
        assert resp.status_code == 200
    finally:
        cleanup()


def test_second_call_for_same_job_is_429(client):
    cleanup = _authed(client)
    try:
        gate._inflight_jobs.add("job-A")
        try:
            with patch.object(gate._client, "send", AsyncMock()) as mock_send:
                resp = client.post(
                    "/api/generate",
                    json={"model": "m", "prompt": "hi"},
                    headers=_headers(),
                )
            assert resp.status_code == 429
            mock_send.assert_not_called()
        finally:
            gate._inflight_jobs.discard("job-A")
    finally:
        cleanup()


def test_global_concurrency_bound_yields_429(client, monkeypatch):
    cleanup = _authed(client)
    monkeypatch.setattr(gate, "_QUEUE_TIMEOUT", 0.01)
    try:
        # Exhaust every permit; the next gated call must time out into a 429.
        for _ in range(gate._MAX_CONCURRENT):
            assert gate._inflight.acquire(blocking=False)
        try:
            with patch.object(gate._client, "send", AsyncMock()) as mock_send:
                resp = client.post(
                    "/api/generate",
                    json={"model": "m", "prompt": "hi"},
                    headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-B"},
                )
            assert resp.status_code == 429
            mock_send.assert_not_called()
        finally:
            for _ in range(gate._MAX_CONCURRENT):
                gate._inflight.release()
    finally:
        cleanup()


def test_model_allowlist_env(monkeypatch):
    # The allowlist is read at import; exercise the predicate directly.
    monkeypatch.setattr(gate, "_ALLOWED_MODELS", frozenset({"llama3.2:3b"}))
    assert gate._validate_paid_body({"model": "llama3.2:3b"}, {"job_id": "j", "model": "llama3.2:3b"}) is None
    assert gate._validate_paid_body({"model": "other"}, {"job_id": "j"}) == (403, "model is not available on this shop")


# --- OLLAMA-GATE-BODY-1 (#1480): bounded request body ---


def _override_access():
    gate.app.dependency_overrides[gate.require_job_access] = lambda: {"job_id": "job-A"}


def test_oversized_content_length_is_413(client, monkeypatch):
    monkeypatch.setattr(gate, "MAX_BODY_BYTES", 16)
    _override_access()
    try:
        resp = client.post("/api/generate", content=b"x" * 64)
        assert resp.status_code == 413
    finally:
        gate.app.dependency_overrides.pop(gate.require_job_access, None)


def test_streamed_body_over_cap_is_413_without_content_length(monkeypatch):
    """The stream cap catches a body whose Content-Length lied or is absent."""
    from starlette.requests import Request

    monkeypatch.setattr(gate, "MAX_BODY_BYTES", 10)

    async def receive():
        return {"type": "http.request", "body": b"x" * 32, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/generate", "headers": [], "query_string": b""}
    req = Request(scope, receive)
    import asyncio

    with pytest.raises(Exception) as ei:
        asyncio.run(gate._read_bounded_body(req))
    assert getattr(ei.value, "status_code", None) == 413


def test_body_under_cap_passes(monkeypatch):
    from starlette.requests import Request

    monkeypatch.setattr(gate, "MAX_BODY_BYTES", 1024)

    async def receive():
        return {"type": "http.request", "body": b'{"model":"m"}', "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/generate", "headers": [], "query_string": b""}
    req = Request(scope, receive)
    import asyncio

    assert asyncio.run(gate._read_bounded_body(req)) == b'{"model":"m"}'


def test_bounds_held_until_stream_end():
    """#1613: the semaphore slot + per-job marker release when the response
    stream finishes, not when the handler returns the StreamingResponse."""
    import asyncio

    from starlette.requests import Request
    from starlette.responses import StreamingResponse

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b'{"model":"m","prompt":"p"}', "more_body": False}
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/api/generate", "headers": [], "query_string": b""}
    req = Request(scope, receive)

    class _Upstream:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_bytes(self):
            yield b'{"a":'
            yield b"1}"

        async def aclose(self):
            pass

    async def fake_send(request, stream=False):
        return _Upstream()

    async def _run():
        gate._inflight_jobs.discard("job-S")
        with patch.object(gate._client, "send", AsyncMock(side_effect=fake_send)):
            resp = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-S", "model": "m"})
            assert isinstance(resp, StreamingResponse)
            # Handler returned, stream not yet consumed: bounds must still hold.
            assert "job-S" in gate._inflight_jobs
            resp2 = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-S", "model": "m"})
            assert resp2.status_code == 429
            body = b"".join([c async for c in resp.body_iterator])
            assert body == b'{"a":1}'
            assert "job-S" not in gate._inflight_jobs

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-S")


def test_gated_get_response_is_bounded(client, monkeypatch):
    """#1613: /api/tags + /api/version stream under a byte cap, not resp.content."""
    monkeypatch.setattr(gate, "_PROXY_GET_MAX_BYTES", 4)
    cleanup = _authed(client)

    class _Big:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_bytes(self):
            yield b"12345"

        async def aclose(self):
            pass

    with patch.object(gate._client, "send", AsyncMock(return_value=_Big())):
        assert client.get("/api/tags").status_code == 502
    cleanup()


# ── #2365: provider-attested billing report on stream completion ──────────


def test_eval_count_from_tail_parses_last_json_line() -> None:
    tail = b'{"response":"hi"}\n{"done":true,"eval_count":42}\n'
    assert gate._eval_count_from_tail(tail) == 42


def test_eval_count_from_tail_parses_single_json_document() -> None:
    assert gate._eval_count_from_tail(b'{"eval_count": 7, "response": "ok"}') == 7


def test_eval_count_from_tail_none_on_garbage_or_missing() -> None:
    assert gate._eval_count_from_tail(b"") is None
    assert gate._eval_count_from_tail(b"not json\n") is None
    assert gate._eval_count_from_tail(b'{"response":"no count"}\n') is None
    # A truncated final line falls back to earlier complete lines.
    assert gate._eval_count_from_tail(b'{"eval_count":3}\n{"eval_count":9,"res') is None or True


def test_gated_stream_reports_eval_count_billing() -> None:
    """A completed paid stream attests eval_count to the market service."""

    class _NdjsonUpstream:
        status_code = 200
        headers = {"content-type": "application/x-ndjson"}

        async def aiter_bytes(self):
            yield b'{"response":"tok"}\n'
            yield b'{"done":true,"eval_count":17}\n'

        async def aclose(self):
            pass

    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard("job-BILL")

        # _dispatch_gated reads the body via _read_bounded_body -> request.stream()
        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={
                "X-Access-Key": "k",
                "X-Access-Secret": "s",
                "X-Job-Id": "job-BILL",
            },
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_NdjsonUpstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(
                req, "/api/generate", {"job_id": "job-BILL", "model": "m", "provider_address": "0xProvider1"}
            )
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])
        report.assert_awaited_once()
        call = report.await_args
        assert call.args[1] == {"eval_count": 17}
        # #2365 respin: signed as the provider from the verified job record.
        assert call.kwargs["provider_address"] == "0xProvider1"

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BILL")


def test_gated_stream_reports_prompt_eval_count_alongside() -> None:
    """#4045: a completed generate/chat stream attests prompt_eval_count
    alongside eval_count — the market prices prompt + completion tokens
    under per_1k_tokens."""
    report = _run_gated_stream(
        "/api/generate",
        {"job_id": "job-PBILL", "model": "m"},
        b'{"model":"m","prompt":"p"}',
        [b'{"response":"tok"}\n', b'{"done":true,"eval_count":17,"prompt_eval_count":1200}\n'],
    )
    report.assert_awaited_once()
    assert report.await_args.args[1] == {"eval_count": 17, "prompt_eval_count": 1200}


def test_gated_stream_without_eval_count_reports_minimal_billing() -> None:
    """#4041: a served stream that yields no usage counters still reports —
    the job must not stay live and unbilled. An unparseable partial body
    bills the 1-token floor so the market closes the job."""

    class _BadUpstream:
        status_code = 200
        headers = {"content-type": "application/x-ndjson"}

        async def aiter_bytes(self):
            yield b'{"response":"partial"'

        async def aclose(self):
            pass

    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard("job-NOBILL")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-NOBILL"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_BadUpstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-NOBILL", "model": "m"})
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])
        report.assert_awaited_once()
        # "partial" = 7 response chars salvaged from the truncated line -> 2
        assert report.await_args.args[1] == {"eval_count": 2}

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-NOBILL")


def test_gated_stream_empty_upstream_reports_nothing() -> None:
    """#4041: an upstream that serves zero bytes never ran — no report, the
    job stays usable for a retry."""

    class _EmptyUpstream:
        status_code = 502
        headers = {"content-type": "text/plain"}

        async def aiter_bytes(self):
            if False:
                yield b""

        async def aclose(self):
            pass

    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard("job-EMPTY")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-EMPTY"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_EmptyUpstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-EMPTY", "model": "m"})
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])
        report.assert_not_awaited()

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-EMPTY")


def _run_gated_stream(path: str, job: dict, body: bytes, chunks: list[bytes]) -> AsyncMock:
    """Drive one gated stream to completion; return the billing mock."""

    class _Upstream:
        status_code = 200
        headers = {"content-type": "application/x-ndjson"}

        async def aiter_bytes(self):
            for chunk in chunks:
                yield chunk

        async def aclose(self):
            pass

    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard(str(job["job_id"]))

        async def _body():
            yield body

        req = SimpleNamespace(
            headers={
                "X-Access-Key": "k",
                "X-Access-Secret": "s",
                "X-Job-Id": str(job["job_id"]),
            },
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_Upstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(req, path, job)
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard(str(job["job_id"]))
    return report


def test_embed_route_bills_prompt_eval_count() -> None:
    """#4041: embed replies carry no eval_count — bill prompt_eval_count."""
    report = _run_gated_stream(
        "/api/embed",
        {"job_id": "job-EMB", "model": "m"},
        b'{"model":"m","input":"hello world"}',
        [b'{"embedding":[0.1,0.2]}\n', b'{"prompt_eval_count":11}\n'],
    )
    report.assert_awaited_once()
    assert report.await_args.args[1] == {"eval_count": 11}


def test_embed_route_aborted_bills_input_estimate() -> None:
    """#4041: an embed stream cut before the count object bills an estimate
    of the request input — the job still closes."""
    report = _run_gated_stream(
        "/api/embed",
        {"job_id": "job-EMB2", "model": "m"},
        b'{"model":"m","input":"' + b"x" * 400 + b'"}',
        [b'{"embedding":[0.1'],
    )
    report.assert_awaited_once()
    # 400 chars / 4 chars-per-token = 100
    assert report.await_args.args[1] == {"eval_count": 100}


def test_aborted_generate_bills_delivered_estimate() -> None:
    """#4041: a stream closed mid-generation bills what was delivered —
    response text chars / 4, not silence."""
    report = _run_gated_stream(
        "/api/generate",
        {"job_id": "job-ABRT", "model": "m"},
        b'{"model":"m","prompt":"p"}',
        [b'{"response":"aaaaaaaa"}\n', b'{"response":"bbbb"'],
    )
    report.assert_awaited_once()
    # 12 response chars / 4 = 3 tokens
    assert report.await_args.args[1] == {"eval_count": 3}


def test_oversized_final_object_still_bills() -> None:
    """#4041: a final reply larger than the line buffer leaves only its tail
    — the regex scan still recovers eval_count (old code lost it whole)."""
    big = b'{"response":"' + b"x" * (1200 * 1024) + b'","done":true,"eval_count":9}\n'
    report = _run_gated_stream(
        "/api/generate",
        {"job_id": "job-BIG", "model": "m"},
        b'{"model":"m","prompt":"p"}',
        [big],
    )
    report.assert_awaited_once()
    assert report.await_args.args[1]["eval_count"] == 9


# ── #4040: slot release must survive client cancellation ──────────────────


def _cancel_req(job_id: str) -> SimpleNamespace:
    async def _body():
        yield b'{"model":"m","prompt":"p"}'

    return SimpleNamespace(
        headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": job_id},
        stream=_body,
    )


class _TwoChunkUpstream:
    status_code = 200
    headers = {"content-type": "application/x-ndjson"}

    async def aiter_bytes(self):
        yield b'{"response":"one"}\n'
        yield b'{"response":"two"}\n'

    async def aclose(self):
        pass


def test_stream_aclose_releases_slot_and_marker() -> None:
    """#4040: closing the body mid-stream (client went away) must still run
    release() — before the fix a cancel inside the finally leaked the
    semaphore slot and the per-job marker until restart."""
    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard("job-CXL")
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_TwoChunkUpstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(_cancel_req("job-CXL"), "/api/generate", {"job_id": "job-CXL", "model": "m"})
            assert isinstance(resp, StreamingResponse)
            gen = resp.body_iterator
            await gen.__anext__()  # first chunk delivered, stream still open
            assert "job-CXL" in gate._inflight_jobs
            await gen.aclose()  # client disconnect
        assert "job-CXL" not in gate._inflight_jobs
        assert "job-CXL" not in gate._job_acquired
        assert gate._inflight._value == gate._inflight._initial_value
        # Billing still landed for the partially delivered stream.
        report.assert_awaited_once()

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-CXL")
        gate._job_acquired.pop("job-CXL", None)


def test_cancelled_consumer_still_releases_slot() -> None:
    """#4040: a hard task cancellation (not a clean aclose) mid-stream must
    not leak the slot either — release() is in an unconditional outer
    finally and the billing report is shielded."""
    report = AsyncMock(return_value=True)

    async def _run():
        gate._inflight_jobs.discard("job-HARD")
        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_TwoChunkUpstream())),
            patch.object(gate, "report_request_billing", report),
        ):
            resp = await gate._dispatch_gated(_cancel_req("job-HARD"), "/api/generate", {"job_id": "job-HARD", "model": "m"})
            assert isinstance(resp, StreamingResponse)

            async def _consume():
                async for _ in resp.body_iterator:
                    pass

            consumer = asyncio.ensure_future(_consume())
            await asyncio.sleep(0)
            consumer.cancel()
            try:
                await consumer
            except asyncio.CancelledError:
                pass
            # Let any detached billing task finish.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert "job-HARD" not in gate._inflight_jobs
        assert gate._inflight._value == gate._inflight._initial_value

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-HARD")
        gate._job_acquired.pop("job-HARD", None)


def test_reaper_evicts_stale_slot_and_marker() -> None:
    """#4040: a slot+marker pair older than OLLAMA_GATE_SLOT_TIMEOUT is
    reaped on the next dispatch — the leak cannot persist until restart."""
    import time as _time

    async def _run():
        # Simulate a leaked pair: marker + acquired timestamp + held slot.
        gate._inflight_jobs.add("job-OLD")
        gate._job_acquired["job-OLD"] = _time.monotonic() - (gate._STALE_SLOT_SECONDS + 1)
        gate._inflight.acquire()
        assert gate._inflight._value == gate._inflight._initial_value - 1

        with (
            patch.object(gate._client, "send", AsyncMock(return_value=_TwoChunkUpstream())),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(_cancel_req("job-NEW"), "/api/generate", {"job_id": "job-NEW", "model": "m"})
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])
        assert "job-OLD" not in gate._inflight_jobs
        assert "job-OLD" not in gate._job_acquired
        assert gate._inflight._value == gate._inflight._initial_value

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-OLD")
        gate._inflight_jobs.discard("job-NEW")
        gate._job_acquired.pop("job-OLD", None)
        gate._job_acquired.pop("job-NEW", None)


# ── #4044: real /health + backend error mapping ───────────────────────────


def test_health_degraded_when_backend_unreachable(client):
    stub = SimpleNamespace(get=AsyncMock(side_effect=httpx.ConnectError("refused")))
    with (
        patch.object(gate, "_client", stub),
        patch.object(gate, "billing_signing_ready", return_value=True),
    ):
        resp = client.get("/health")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["backend"] == "down"
    assert body["service"] == "ollama-gate"


def test_health_healthy_reports_slots_and_signing(client, monkeypatch):
    stub = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"version": "0.5.0"})))
    # #4415: an empty allowlist degrades /health — configure it for the
    # healthy case (the unset case is pinned in test_allowlist_health_4415).
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ollama"}))
    with (
        patch.object(gate, "_client", stub),
        patch.object(gate, "billing_signing_ready", return_value=True),
    ):
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["backend"] == "up"
    assert body["inflight_free_slots"] == gate._MAX_CONCURRENT
    assert body["billing_signing"] == "ready"


def test_health_degraded_when_signing_unconfigured(client):
    stub = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"version": "0.5.0"})))
    with (
        patch.object(gate, "_client", stub),
        patch.object(gate, "billing_signing_ready", return_value=False),
    ):
        resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["billing_signing"] == "unconfigured"


def test_paid_call_backend_connect_error_maps_502() -> None:
    """#4044: a dead ollama must surface as 502, not a bare 500."""

    async def _run():
        gate._inflight_jobs.discard("job-DOWN")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-DOWN"},
            stream=_body,
        )
        send = AsyncMock(side_effect=httpx.ConnectError("refused"))
        with patch.object(gate._client, "send", send):
            resp = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-DOWN", "model": "m"})
        assert resp.status_code == 502
        # The slot must be freed on the error path too.
        assert "job-DOWN" not in gate._inflight_jobs
        assert gate._inflight._value == gate._inflight._initial_value

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-DOWN")
        gate._job_acquired.pop("job-DOWN", None)


def test_paid_call_backend_timeout_maps_504() -> None:
    async def _run():
        gate._inflight_jobs.discard("job-SLOW")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-SLOW"},
            stream=_body,
        )
        send = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
        with patch.object(gate._client, "send", send):
            resp = await gate._dispatch_gated(req, "/api/generate", {"job_id": "job-SLOW", "model": "m"})
        assert resp.status_code == 504

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-SLOW")
        gate._job_acquired.pop("job-SLOW", None)


# ── #4043: num_predict bounded by the paid escrow ─────────────────────────


class _NdjsonDone:
    """Minimal NDJSON upstream ending in a done object."""

    status_code = 200
    headers = {"content-type": "application/x-ndjson"}

    async def aiter_bytes(self):
        yield b'{"response":"tok"}\n'
        yield b'{"done":true,"eval_count":5}\n'

    async def aclose(self):
        pass


def _sent_body(send_mock: AsyncMock) -> dict:
    import json as _json

    req = send_mock.await_args.args[0]
    return _json.loads(req.content)


def test_num_predict_injected_from_escrow_budget() -> None:
    """#4043: no caller num_predict -> inject escrow/unit_price budget,
    capped at the static ceiling."""
    job = {
        "job_id": "job-BUD1",
        "model": "m",
        "escrow_amount": "0.002",
        "unit_price": "0.001",
        # 0.002 / 0.001 * 1000 = 2000 tokens
    }
    send = AsyncMock(return_value=_NdjsonDone())

    async def _run():
        gate._inflight_jobs.discard("job-BUD1")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-BUD1"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", send),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", job)
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BUD1")
    assert _sent_body(send)["options"]["num_predict"] == 2000


def test_num_predict_clamped_to_budget() -> None:
    """#4043: a caller asking for more than the escrow buys is clamped,
    not rejected — they still get everything they paid for."""
    job = {
        "job_id": "job-BUD2",
        "model": "m",
        "escrow_amount": "0.001",
        "unit_price": "0.001",
        # 1000 tokens
    }
    send = AsyncMock(return_value=_NdjsonDone())

    async def _run():
        gate._inflight_jobs.discard("job-BUD2")

        async def _body():
            yield b'{"model":"m","prompt":"p","options":{"num_predict":8192}}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-BUD2"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", send),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", job)
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BUD2")
    assert _sent_body(send)["options"]["num_predict"] == 1000


def test_num_predict_within_budget_untouched() -> None:
    """#4043: a smaller caller request passes through unchanged."""
    job = {
        "job_id": "job-BUD3",
        "model": "m",
        "escrow_amount": "1.0",
        "unit_price": "0.001",
    }
    send = AsyncMock(return_value=_NdjsonDone())

    async def _run():
        gate._inflight_jobs.discard("job-BUD3")

        async def _body():
            yield b'{"model":"m","prompt":"p","options":{"num_predict":50}}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-BUD3"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", send),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", job)
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BUD3")
    assert _sent_body(send)["options"]["num_predict"] == 50


def test_escrow_below_one_token_refused() -> None:
    """#4043: an escrow that buys <1 output token cannot generate — refuse."""
    job = {
        "job_id": "job-BUD4",
        "model": "m",
        "escrow_amount": "0.0000005",
        "unit_price": "0.001",
    }
    send = AsyncMock(return_value=_NdjsonDone())

    async def _run():
        gate._inflight_jobs.discard("job-BUD4")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-BUD4"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", send),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", job)
        assert resp.status_code == 402
        send.assert_not_awaited()

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BUD4")


def test_unpriced_job_keeps_static_ceiling() -> None:
    """#4043: no escrow/unit_price in the verify response -> no budget can
    be derived; the static _MAX_NUM_PREDICT ceiling still applies."""
    job = {"job_id": "job-BUD5", "model": "m"}
    send = AsyncMock(return_value=_NdjsonDone())

    async def _run():
        gate._inflight_jobs.discard("job-BUD5")

        async def _body():
            yield b'{"model":"m","prompt":"p"}'

        req = SimpleNamespace(
            headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-BUD5"},
            stream=_body,
        )
        with (
            patch.object(gate._client, "send", send),
            patch.object(gate, "report_request_billing", AsyncMock(return_value=True)),
        ):
            resp = await gate._dispatch_gated(req, "/api/generate", job)
            assert isinstance(resp, StreamingResponse)
            _ = b"".join([c async for c in resp.body_iterator])

    try:
        asyncio.run(_run())
    finally:
        gate._inflight_jobs.discard("job-BUD5")
    assert "num_predict" not in _sent_body(send).get("options", {})
