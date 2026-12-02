"""MEM-APIGW-RESP-1 (#3900): streamed upstream bodies + bounded limiter keys.

The proxy used to accumulate the whole upstream body under the 64MB cap and
hand ``Response(content=body)`` to the client — ~2x cap transient per
in-flight request. The body now streams through ``_iter_bounded_body`` with
the cap and deadline enforced mid-stream; a declared over-cap Content-Length
still earns a real 502 before any byte reaches the client. The slowapi
post-auth limiter moved to a /64-normalized key on bounded storage so authed
IP rotation can neither fragment buckets nor grow the key set without bound.
"""

import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import api_gateway.main as gateway


@pytest.fixture(autouse=True)
def _no_auth(monkeypatch):
    monkeypatch.setattr(gateway, "REQUIRE_AUTH", False)


@pytest.fixture(autouse=True)
def _restore_breaker():
    snapshot = {k: dict(v) for k, v in gateway.circuit_breaker_state.items()}
    yield
    gateway.circuit_breaker_state.clear()
    gateway.circuit_breaker_state.update(snapshot)


@pytest.fixture
def client():
    with TestClient(gateway.app) as test_client:
        yield test_client


class _ChunkStream(httpx.AsyncByteStream):
    """Async upstream body with NO content-length — the chunked/drip-fed case."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def _streamed(chunks: list[bytes], status: int = 200) -> httpx.Response:
    stream = _ChunkStream(chunks)
    response = httpx.Response(status, stream=stream, headers={"content-type": "application/json"})
    response._test_stream = stream  # type: ignore[attr-defined]
    return response


class _SpyClient:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url, **kwargs)

    async def send(self, request, stream=False):
        self.calls += 1
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self):
        pass


# ── Streaming body ──────────────────────────────────────────────────────────


def test_proxied_body_still_arrives_intact(client, monkeypatch):
    fake = _SpyClient(httpx.Response(200, content=b'{"hello":"world"}', headers={"content-type": "application/json"}))
    monkeypatch.setattr(client.app.state, "http_client", fake)
    resp = client.get("/v1/coordinator/jobs")
    assert resp.status_code == 200
    assert resp.json() == {"hello": "world"}


def test_chunked_body_streams_without_content_length(client, monkeypatch):
    """A streamed upstream body (no content-length) reaches the client whole."""
    upstream = _streamed([b'{"a":', b"1}"])
    fake = _SpyClient(upstream)
    monkeypatch.setattr(client.app.state, "http_client", fake)
    resp = client.get("/v1/coordinator/jobs")
    assert resp.status_code == 200
    assert resp.content == b'{"a":1}'
    # content-length was never declared upstream; starlette must not invent one
    # that disagrees with the streamed bytes.
    assert upstream._test_stream.closed is True


def test_declared_oversize_is_502_and_upstream_closed(client, monkeypatch):
    """Content-Length over the cap is rejected before streaming — real 502."""
    monkeypatch.setattr(gateway, "MAX_RESPONSE_BYTES", 8)
    upstream = httpx.Response(200, content=b"x" * 100, headers={"content-type": "text/plain"})
    closed = []
    orig_aclose = upstream.aclose

    async def _spy_aclose():
        closed.append(True)
        await orig_aclose()

    upstream.aclose = _spy_aclose  # type: ignore[method-assign]
    fake = _SpyClient(upstream)
    monkeypatch.setattr(client.app.state, "http_client", fake)
    resp = client.get("/v1/coordinator/jobs")
    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_response_too_large"
    assert closed == [True]


def test_undeclared_oversize_aborts_mid_stream_and_is_metered(client, monkeypatch):
    """No content-length + body over cap: headers already sent, so the stream
    aborts — but the failure still counts against the breaker."""
    monkeypatch.setattr(gateway, "MAX_RESPONSE_BYTES", 8)
    failures = []
    real_record_failure = gateway.record_failure

    def _spy(service):
        failures.append(service)
        return real_record_failure(service)

    monkeypatch.setattr(gateway, "record_failure", _spy)
    upstream = _streamed([b"x" * 4, b"y" * 4, b"z" * 4])
    fake = _SpyClient(upstream)
    monkeypatch.setattr(client.app.state, "http_client", fake)
    with pytest.raises(gateway._ResponseTooLarge):
        client.get("/v1/coordinator/jobs")
    assert upstream._test_stream.closed is True
    assert failures == ["coordinator"]


# ── _iter_bounded_body unit pins ────────────────────────────────────────────


class _FakeStreamedResponse:
    """Minimal stand-in: aiter_bytes yields lazily, aclose records."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.consumed = 0
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_iter_bounded_body_is_lazy_and_closes_on_early_exit():
    """Chunks are pulled one at a time — the whole body is never held."""
    fake = _FakeStreamedResponse([b"a" * 10, b"b" * 10, b"c" * 10])
    stream = gateway._iter_bounded_body(fake, None)  # type: ignore[arg-type]
    first = await stream.__anext__()
    assert first == b"a" * 10
    assert fake.consumed == 1  # the remaining chunks were never pulled
    await stream.aclose()
    assert fake.closed is True


@pytest.mark.asyncio
async def test_iter_bounded_body_enforces_cap_mid_stream(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_RESPONSE_BYTES", 15)
    fake = _FakeStreamedResponse([b"x" * 10, b"y" * 10])
    stream = gateway._iter_bounded_body(fake, None)  # type: ignore[arg-type]
    assert await stream.__anext__() == b"x" * 10
    with pytest.raises(gateway._ResponseTooLarge):
        await stream.__anext__()
    assert fake.closed is True


@pytest.mark.asyncio
async def test_iter_bounded_body_enforces_deadline_mid_stream():
    fake = _FakeStreamedResponse([b"x" * 10])
    stream = gateway._iter_bounded_body(fake, time.monotonic() - 1)  # type: ignore[arg-type]
    with pytest.raises(TimeoutError):
        await stream.__anext__()
    assert fake.closed is True


# ── Limiter: bounded storage + /64-normalized key ───────────────────────────


@pytest.mark.skipif(not gateway.SLOWAPI_AVAILABLE, reason="slowapi not installed")
def test_post_auth_key_collapses_ipv6_to_slash64():
    key = gateway._post_auth_bucket_key
    same_prefix_a = SimpleNamespace(client=SimpleNamespace(host="2001:db8:abcd::1"))
    same_prefix_b = SimpleNamespace(client=SimpleNamespace(host="2001:db8:abcd::ffff"))
    other_prefix = SimpleNamespace(client=SimpleNamespace(host="2001:db8:abce::1"))
    v4 = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"))
    v4_mapped = SimpleNamespace(client=SimpleNamespace(host="::ffff:203.0.113.7"))
    assert key(same_prefix_a) == key(same_prefix_b)
    assert key(same_prefix_a) != key(other_prefix)
    assert key(v4) == "203.0.113.7"
    assert key(v4_mapped) == key(v4)


@pytest.mark.skipif(not gateway.SLOWAPI_AVAILABLE, reason="slowapi not installed")
def test_limiter_uses_bounded_storage_and_normalized_key():
    assert isinstance(gateway.limiter._storage, gateway._BoundedMemoryStorage)  # type: ignore[union-attr]
    assert gateway.limiter._key_func is gateway._post_auth_bucket_key  # type: ignore[union-attr]


@pytest.mark.skipif(not gateway.SLOWAPI_AVAILABLE, reason="slowapi not installed")
def test_bounded_storage_caps_key_count():
    storage = gateway._BoundedMemoryStorage("aitbc-bounded-memory://")
    cap = storage._MAX_KEYS
    for i in range(cap + 10):
        storage.incr(f"key-{i}", 3600)
    assert len(storage.storage) <= cap
    # oldest keys were evicted — the newest survived
    assert storage.get(f"key-{cap + 9}") == 1
    assert storage.get("key-0") == 0
