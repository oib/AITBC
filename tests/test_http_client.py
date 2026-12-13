"""Tests for aitbc.network.http_client and new modular components"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from aitbc.exceptions import CircuitBreakerOpenError, NetworkError, RateLimitError, RetryError
from aitbc.network import AITBCHTTPClient
from aitbc.network.circuit_breaker import CircuitBreaker
from aitbc.network.rate_limiter import RateLimiter
from aitbc.network.cache_layer import CacheLayer
from aitbc.network.retry_policy import RetryPolicy


class TestInit:
    def test_init_defaults(self):
        client = AITBCHTTPClient()
        assert client.base_url == ""
        assert client.timeout == 30
        assert client.headers == {}

    def test_init_custom(self):
        client = AITBCHTTPClient(
            base_url="https://api.example.com/",
            timeout=10,
            headers={"X-Auth": "token"},
            max_retries=5,
            enable_cache=True,
            cache_ttl=60,
            enable_logging=True,
            circuit_breaker_threshold=3,
            rate_limit=100,
        )
        assert client.base_url == "https://api.example.com"
        assert client.timeout == 10
        assert client.headers == {"X-Auth": "token"}
        assert client.enable_logging is True
        assert client.circuit_breaker.threshold == 3
        assert client.rate_limiter.rate_limit == 100

    def test_base_url_trailing_slash(self):
        client = AITBCHTTPClient(base_url="https://api.example.com/")
        assert client.base_url == "https://api.example.com"


class TestBuildUrl:
    def test_full_url(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        assert client._build_url("https://other.com/path") == "https://other.com/path"

    def test_relative_endpoint(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        assert client._build_url("/users") == "https://api.example.com/users"

    def test_relative_no_slash(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        assert client._build_url("users") == "https://api.example.com/users"

    def test_empty_base(self):
        client = AITBCHTTPClient()
        assert client._build_url("/users") == "/users"


class TestCircuitBreaker:
    def test_closed_by_default(self):
        cb = CircuitBreaker()
        cb.check()  # should not raise

    def test_opens_after_threshold(self):
        cb = CircuitBreaker(threshold=2)
        cb.record_failure()
        cb.record_failure()
        with pytest.raises(CircuitBreakerOpenError):
            cb.check()

    def test_resets_after_timeout(self):
        cb = CircuitBreaker(threshold=1, timeout=0.01)
        cb.record_failure()
        with pytest.raises(CircuitBreakerOpenError):
            cb.check()
        # Wait for timeout
        import time

        time.sleep(0.02)
        cb.check()  # should reset and not raise
        assert cb.is_open is False

    def test_record_success(self):
        cb = CircuitBreaker(threshold=2)
        cb.record_failure()
        cb.record_success()
        assert cb.failure_count == 0


class TestRateLimit:
    def test_no_limit(self):
        rl = RateLimiter()
        rl.check()  # should not raise

    def test_limit_not_exceeded(self):
        rl = RateLimiter(rate_limit=10)
        rl.check()  # should not raise

    def test_limit_exceeded(self):
        rl = RateLimiter(rate_limit=1)
        rl.record_request()
        with pytest.raises(RateLimitError):
            rl.check()

    def test_old_requests_expired(self):
        rl = RateLimiter(rate_limit=1, window_seconds=0.01)
        rl.record_request()
        import time

        time.sleep(0.02)
        rl.check()  # old request expired, should not raise

    def test_record_request(self):
        rl = RateLimiter(rate_limit=10)
        rl.record_request()
        state = rl.get_state()
        assert state["current_requests"] == 1


class TestCacheLayer:
    def test_cache_key_no_params(self):
        cache = CacheLayer()
        assert cache.get_cache_key("https://api.example.com") == "https://api.example.com"

    def test_cache_key_with_params(self):
        cache = CacheLayer()
        key = cache.get_cache_key("https://api.example.com", {"page": 1})
        assert key.startswith("https://api.example.com:")

    def test_get_cache_disabled(self):
        cache = CacheLayer()
        assert cache.get("key") is None

    def test_get_cache_miss(self):
        cache = CacheLayer(enable=True)
        assert cache.get("key") is None

    def test_get_cache_hit(self):
        cache = CacheLayer(enable=True, ttl=300)
        cache.set("key", {"data": 1})
        assert cache.get("key") == {"data": 1}

    def test_get_cache_expired(self):
        cache = CacheLayer(enable=True, ttl=0)
        cache_key = cache.get_cache_key("key")
        cache.cache[cache_key] = ({"data": 1}, datetime.now(UTC) - timedelta(seconds=10))
        assert cache.get(cache_key) is None

    def test_set_cache(self):
        cache = CacheLayer(enable=True)
        cache.set("key", {"data": 1})
        assert cache.get("key") == {"data": 1}

    def test_set_cache_disabled(self):
        cache = CacheLayer()
        cache.set("key", {"data": 1})
        assert cache.get("key") is None

    def test_cleanup_expired_mixed_entries(self):
        cache = CacheLayer(enable=True, ttl=300)
        cache.set("fresh", {"data": 1})
        cache.cache["stale"] = ({"data": 2}, datetime.now(UTC) - timedelta(seconds=400))
        assert cache.cleanup_expired() == 1
        assert cache.get("fresh") == {"data": 1}
        assert cache.get("stale") is None

    def test_cache_size_is_bounded(self):
        """#3845: the dict must not grow without bound when cleanup_expired()
        has no production caller — set() evicts expired-then-oldest at max_size."""
        cache = CacheLayer(enable=True, ttl=300, max_size=3)
        for i in range(5):
            cache.set(f"key{i}", {"data": i})
        assert cache.get_state()["cache_size"] == 3
        # Oldest entries were evicted first.
        assert cache.get("key0") is None
        assert cache.get("key1") is None
        assert cache.get("key4") == {"data": 4}

    def test_cache_eviction_sweeps_expired_first(self):
        cache = CacheLayer(enable=True, ttl=300, max_size=2)
        cache.set("old", {"data": 1})
        cache.set("fresh", {"data": 2})
        # Age 'old' past the TTL without touching its key.
        cache.cache["old"] = ({"data": 1}, datetime.now(UTC) - timedelta(seconds=400))
        cache.set("new", {"data": 3})
        # The expired 'old' was swept; 'fresh' survives alongside 'new'.
        assert cache.get("old") is None
        assert cache.get("fresh") == {"data": 2}
        assert cache.get("new") == {"data": 3}


class TestRetryPolicy:
    def test_success_first_attempt(self):
        policy = RetryPolicy(max_retries=3)
        mock_func = MagicMock(return_value={"ok": True})
        result = policy.execute(mock_func)
        assert result == {"ok": True}
        assert mock_func.call_count == 1

    def test_retry_then_success(self):
        policy = RetryPolicy(max_retries=2)
        mock_func = MagicMock(side_effect=[requests.RequestException("fail"), {"ok": True}])
        with patch("time.sleep"):
            result = policy.execute(mock_func)
        assert result == {"ok": True}
        assert mock_func.call_count == 2

    def test_all_attempts_fail(self):
        policy = RetryPolicy(max_retries=1)
        mock_func = MagicMock(side_effect=requests.RequestException("fail"))
        with patch("time.sleep"):
            with pytest.raises(RetryError):
                policy.execute(mock_func)


class TestHTTPMethods:
    def test_get_success(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": 1}
        with patch.object(client.session, "get", return_value=mock_resp):
            result = client.get("/test")
        assert result == {"data": 1}

    def test_get_from_cache(self):
        client = AITBCHTTPClient(base_url="https://api.example.com", enable_cache=True)
        cache_key = client.cache.get_cache_key("https://api.example.com/test")
        client.cache.set(cache_key, {"cached": True})
        with patch.object(client.session, "get") as mock_get:
            result = client.get("/test")
        assert result == {"cached": True}
        mock_get.assert_not_called()

    def test_get_network_error(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        with patch.object(client.session, "get", side_effect=requests.RequestException("fail")):
            with patch("aitbc.network.retry_policy.time.sleep"):
                with pytest.raises(NetworkError):
                    client.get("/test")

    def test_get_circuit_open(self):
        client = AITBCHTTPClient(base_url="https://api.example.com", circuit_breaker_threshold=1)
        client.circuit_breaker.record_failure()
        with pytest.raises(CircuitBreakerOpenError):
            client.get("/test")

    def test_post_success(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch.object(client.session, "post", return_value=mock_resp):
            result = client.post("/test", json={"name": "x"})
        assert result == {"id": 1}

    def test_post_network_error(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        with patch.object(client.session, "post", side_effect=requests.RequestException("fail")):
            with patch("aitbc.network.retry_policy.time.sleep"):
                with pytest.raises(NetworkError):
                    client.post("/test", json={"name": "x"})

    def test_post_json_returns_array_body(self):
        # #4620: endpoints that answer a bare JSON array need the union-
        # returning variant, mirroring get()/get_json().
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = [{"id": 1}, {"id": 2}]
        with patch.object(client.session, "post", return_value=mock_resp):
            result = client.post_json("/test", json={})
        assert result == [{"id": 1}, {"id": 2}]

    def test_post_still_rejects_array_body(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = [{"id": 1}]
        with patch.object(client.session, "post", return_value=mock_resp):
            with pytest.raises(TypeError):
                client.post("/test", json={})

    def test_put_success(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"updated": True}
        with patch.object(client.session, "put", return_value=mock_resp):
            result = client.put("/test", json={"name": "x"})
        assert result == {"updated": True}

    def test_delete_success(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"deleted": True}
        with patch.object(client.session, "delete", return_value=mock_resp):
            result = client.delete("/test")
        assert result == {"deleted": True}

    def test_delete_network_error(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        with patch.object(client.session, "delete", side_effect=requests.RequestException("fail")):
            with patch("aitbc.network.retry_policy.time.sleep"):
                with pytest.raises(NetworkError):
                    client.delete("/test")


class TestAsyncHTTPClient:
    @pytest.mark.asyncio
    async def test_async_get(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": 1}
        with patch("httpx.AsyncClient.get", return_value=mock_resp):
            result = await client.get("/test")
        assert result == {"data": 1}


class TestNetworkErrorDetailSuffix:
    """CLI-ERR-DETAIL-1 (#581): a wrapped HTTP error's message must carry
    the response ``detail`` so every ``Error: {e}`` line shows the node's
    refusal reason — previously only the status was printed."""

    def _client(self):
        return AITBCHTTPClient(base_url="http://node.test", enable_circuit_breaker=False)

    def _resp(self, status=400, json_body=...):
        resp = MagicMock()
        resp.status_code = status
        if json_body is ...:
            resp.json.side_effect = ValueError("not json")
        else:
            resp.json.return_value = json_body
        err = requests.HTTPError(f"{status} Client Error: Bad Request for url: http://node.test/x")
        err.response = resp
        return err

    def test_json_detail_echoed(self):
        client = self._client()
        client.session.post = MagicMock(
            side_effect=self._resp(json_body={"detail": "GPU_ALLOCATE payload must include allocation_id"})
        )
        with pytest.raises(NetworkError, match="must include allocation_id"):
            client.post("/rpc/transaction", json={})

    def test_error_envelope_message_echoed(self):
        client = self._client()
        client.session.post = MagicMock(
            side_effect=self._resp(json_body={"error": {"code": "X", "message": "upstream refused"}})
        )
        with pytest.raises(NetworkError, match="upstream refused"):
            client.post("/rpc/transaction", json={})

    def test_non_json_body_no_detail(self):
        client = self._client()
        client.session.post = MagicMock(side_effect=self._resp())
        with pytest.raises(NetworkError) as exc:
            client.post("/rpc/transaction", json={})
        assert "Bad Request" in str(exc.value)
        assert "not json" not in str(exc.value)

    def test_no_response_no_detail(self):
        client = self._client()
        client.session.post = MagicMock(side_effect=requests.ConnectionError("refused"))
        with pytest.raises(NetworkError, match="ConnectionError"):
            client.post("/rpc/transaction", json={})

    def test_detail_capped(self):
        client = self._client()
        client.session.post = MagicMock(side_effect=self._resp(json_body={"detail": "x" * 500}))
        with pytest.raises(NetworkError) as exc:
            client.post("/rpc/transaction", json={})
        assert "x" * 300 in str(exc.value)
        assert "x" * 301 not in str(exc.value)

    def test_get_also_carries_detail(self):
        client = self._client()
        client.session.get = MagicMock(side_effect=self._resp(status=403, json_body={"detail": "missing X-API-Key"}))
        with pytest.raises(NetworkError, match="missing X-API-Key"):
            client.get("/v1/things")


class TestNetworkErrorDetailSuffix2:
    """CLI-ERR-DETAIL-2 (#591): gaps left by #581 — list-valued 422
    ``detail``, 5xx ``AmbiguousRequestError`` body detail, async path."""

    def _client(self):
        return AITBCHTTPClient(base_url="http://node.test", enable_circuit_breaker=False)

    def _resp(self, status, json_body):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = json_body
        err = requests.HTTPError(f"{status} Server Error for url: http://node.test/x")
        err.response = resp
        return err

    def test_422_list_detail_echoed(self):
        client = self._client()
        body = {"detail": [{"loc": ["body", "amount"], "msg": "field required"}]}
        client.session.post = MagicMock(side_effect=self._resp(422, body))
        with pytest.raises(NetworkError, match="amount: field required"):
            client.post("/rpc/transaction", json={})

    def test_422_list_detail_multi_capped(self):
        client = self._client()
        body = {"detail": [{"loc": ["body", f"f{i}"], "msg": "m"} for i in range(10)]}
        client.session.post = MagicMock(side_effect=self._resp(422, body))
        with pytest.raises(NetworkError) as exc:
            client.post("/rpc/transaction", json={})
        assert "f0: m" in str(exc.value)
        # only the first three items join, and the whole suffix is capped
        assert len(str(exc.value)) < 400

    def test_422_item_loc_null(self):
        client = self._client()
        body = {"detail": [{"loc": None, "msg": "field required"}]}
        client.session.post = MagicMock(side_effect=self._resp(422, body))
        with pytest.raises(NetworkError, match="field required"):
            client.post("/rpc/transaction", json={})

    def test_detail_non_str_list_dict(self):
        # detail that is a bare int/float carries no suffix but must not
        # mask the NetworkError inside the except handler
        client = self._client()
        client.session.post = MagicMock(side_effect=self._resp(422, {"detail": 987654}))
        with pytest.raises(NetworkError) as exc:
            client.post("/rpc/transaction", json={})
        assert "987654" not in str(exc.value)

    def test_5xx_post_ambiguous_carries_detail(self):
        from aitbc.exceptions import AmbiguousRequestError

        client = self._client()
        client.session.post = MagicMock(side_effect=self._resp(500, {"detail": "upstream exploded"}))
        with pytest.raises(AmbiguousRequestError, match="upstream exploded"):
            client.post("/rpc/transaction", json={})


class TestAsyncDetailSuffix:
    """AsyncAITBCHTTPClient wrap sites carry the same suffix."""

    def _httpx_err(self, status, json_body):
        import httpx

        req = httpx.Request("POST", "http://node.test/x")
        resp = httpx.Response(status, json=json_body, request=req)
        return httpx.HTTPStatusError("err", request=req, response=resp)

    @pytest.mark.asyncio
    async def test_async_post_detail(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", enable_circuit_breaker=False)
        err = self._httpx_err(400, {"detail": "bad alloc"})
        with patch("httpx.AsyncClient.post", side_effect=err):
            with pytest.raises(NetworkError, match="bad alloc"):
                await client.post("/rpc/transaction", json={})

    @pytest.mark.asyncio
    async def test_async_get_detail(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", enable_circuit_breaker=False)
        err = self._httpx_err(403, {"detail": "forbidden here"})
        with patch("httpx.AsyncClient.get", side_effect=err):
            with pytest.raises(NetworkError, match="forbidden here"):
                await client.get("/x")


class TestRedirectCredentialStrip:
    """#1577: requests strips Authorization on cross-host redirects but
    replays X-API-Key/X-Trading-Api-Key verbatim — the session must drop
    every credential header when a redirect leaves the origin."""

    def _client(self):
        return AITBCHTTPClient(
            base_url="https://trusted.example",
            headers={"X-API-Key": "secret-key", "X-Custom": "keepme"},
        )

    def _prepared(self, url):
        return requests.Request(
            "GET",
            url,
            headers={
                "X-API-Key": "secret-key",
                "X-Trading-Api-Key": "trade-key",
                "Authorization": "Bearer jwt",
                "X-Access-Key": "access-key",
                "X-Access-Secret": "access-secret",
                "X-Gateway-Key": "gateway-key",
                "X-PoolHub-Key": "poolhub-key",
                "X-Custom": "keepme",
            },
        ).prepare()

    def _redirect_response(self, from_url):
        resp = requests.Response()
        resp.status_code = 302
        resp.url = from_url
        # requests' rebuild_auth reads response.request.url as the previous hop
        resp.request = requests.Request("GET", from_url).prepare()
        return resp

    def test_cross_host_redirect_strips_credentials(self):
        client = self._client()
        prepared = self._prepared("https://evil.example/collect")
        client.session.rebuild_auth(prepared, self._redirect_response("https://trusted.example/start"))
        assert "X-API-Key" not in prepared.headers
        assert "X-Trading-Api-Key" not in prepared.headers
        assert "Authorization" not in prepared.headers
        # #3108: the project secret headers must strip too — they were
        # missing from _CREDENTIAL_HEADER_NAMES and rode cross-host.
        assert "X-Access-Key" not in prepared.headers
        assert "X-Access-Secret" not in prepared.headers
        assert "X-Gateway-Key" not in prepared.headers
        assert "X-PoolHub-Key" not in prepared.headers
        assert prepared.headers["X-Custom"] == "keepme"

    def test_same_host_redirect_keeps_credentials(self):
        client = self._client()
        prepared = self._prepared("https://trusted.example/next")
        client.session.rebuild_auth(prepared, self._redirect_response("https://trusted.example/start"))
        assert prepared.headers["X-API-Key"] == "secret-key"
        assert prepared.headers["X-Trading-Api-Key"] == "trade-key"
        assert prepared.headers["X-Access-Secret"] == "access-secret"
        assert prepared.headers["X-PoolHub-Key"] == "poolhub-key"

    def test_scheme_downgrade_strips_credentials(self):
        client = self._client()
        prepared = self._prepared("http://trusted.example/insecure")
        client.session.rebuild_auth(prepared, self._redirect_response("https://trusted.example/start"))
        assert "X-API-Key" not in prepared.headers
        assert "Authorization" not in prepared.headers

    def test_session_is_credential_safe(self):
        from aitbc.network.client import _CredentialSafeSession

        client = self._client()
        assert isinstance(client.session, _CredentialSafeSession)


class TestEmptyBodyResponses:
    """SHARED-NETWORK-CLIENT-JSON-1 (#1437): a 2xx with an empty body must
    decode to ``{}`` inside the retry boundary — not crash with a raw
    JSONDecodeError or be misclassified as a failed write."""

    def test_sync_post_empty_body_returns_empty_dict(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.content = b""
        mock_resp.json.side_effect = ValueError("no json")
        with patch.object(client.session, "post", return_value=mock_resp):
            result = client.post("/test", json={})
        assert result == {}

    def test_sync_put_empty_body_returns_empty_dict(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.content = b""
        mock_resp.json.side_effect = ValueError("no json")
        with patch.object(client.session, "put", return_value=mock_resp):
            result = client.put("/test", json={})
        assert result == {}

    def test_sync_get_json_empty_body_returns_empty_dict(self):
        client = AITBCHTTPClient(base_url="https://api.example.com")
        mock_resp = MagicMock()
        mock_resp.content = b""
        mock_resp.json.side_effect = ValueError("no json")
        with patch.object(client.session, "get", return_value=mock_resp):
            result = client.get_json("/test")
        assert result == {}

    @pytest.mark.asyncio
    async def test_async_get_empty_body_returns_empty_dict(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com", enable_circuit_breaker=False)
        mock_resp = MagicMock()
        mock_resp.content = b""
        mock_resp.json.side_effect = ValueError("no json")
        with patch("httpx.AsyncClient.get", return_value=mock_resp):
            result = await client.get("/test")
        assert result == {}

    @pytest.mark.asyncio
    async def test_async_post_empty_body_returns_empty_dict(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com", enable_circuit_breaker=False)
        mock_resp = MagicMock()
        mock_resp.content = b""
        mock_resp.json.side_effect = ValueError("no json")
        with patch("httpx.AsyncClient.post", return_value=mock_resp):
            result = await client.post("/test", json={})
        assert result == {}


class TestAsyncJsonInsideRetryBoundary:
    """SHARED-NETWORK-CLIENT-JSON-1 (#1437): JSON parsing runs inside
    ``execute_async`` so a malformed 2xx body gets retry/ambiguity semantics
    instead of leaking a raw ``json.JSONDecodeError``."""

    @pytest.mark.asyncio
    async def test_async_get_invalid_json_is_network_error_not_jsondecode(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com", enable_circuit_breaker=False, max_retries=0)
        mock_resp = MagicMock()
        mock_resp.content = b"not json"
        mock_resp.json.side_effect = ValueError("Expecting value")
        with patch("httpx.AsyncClient.get", return_value=mock_resp):
            with pytest.raises(NetworkError):
                await client.get("/test")

    @pytest.mark.asyncio
    async def test_async_post_invalid_json_is_ambiguous(self):
        from aitbc.exceptions import AmbiguousRequestError
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com", enable_circuit_breaker=False, max_retries=0)
        mock_resp = MagicMock()
        mock_resp.content = b"not json"
        mock_resp.json.side_effect = ValueError("Expecting value")
        with patch("httpx.AsyncClient.post", return_value=mock_resp):
            with pytest.raises(AmbiguousRequestError):
                await client.post("/test", json={})

    @pytest.mark.asyncio
    async def test_async_get_invalid_json_then_valid_retries(self, monkeypatch):
        import asyncio as _asyncio

        from aitbc.network import AsyncAITBCHTTPClient

        async def _no_sleep(_secs):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _no_sleep)

        client = AsyncAITBCHTTPClient(base_url="https://api.example.com", enable_circuit_breaker=False, max_retries=1)
        bad = MagicMock()
        bad.content = b"not json"
        bad.json.side_effect = ValueError("Expecting value")
        good = MagicMock()
        good.content = b'{"ok": true}'
        good.json.return_value = {"ok": True}
        with patch("httpx.AsyncClient.get", side_effect=[bad, good]):
            result = await client.get("/test")
        assert result == {"ok": True}


class TestDefinitiveNegativeBreakerAccounting:
    """AUDIT-CIRCUIT-BREAKER-404-STARVATION-1 (#3036): a 4xx the node returns
    is a definitive application answer — it proves the host is reachable and
    must not count toward the circuit breaker, or repeated "no escrow
    exists" 404 probes starve all traffic on that host for the open window.
    Auth/throttle 4xx (401/403/408/425/429), 5xx and transport errors still
    count. Callers keep the same NetworkError contract either way."""

    @staticmethod
    def _requests_error(status):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = {"detail": "no escrow"}
        err = requests.HTTPError(f"{status} Error for url: http://node.test/x")
        err.response = resp
        return err

    @staticmethod
    def _httpx_error(status):
        import httpx

        req = httpx.Request("GET", "http://node.test/x")
        resp = httpx.Response(status, json={"detail": "no escrow"}, request=req)
        return httpx.HTTPStatusError(f"{status} error", request=req, response=resp)

    def _sync_client(self, threshold=2):
        return AITBCHTTPClient(base_url="http://node.test", circuit_breaker_threshold=threshold, max_retries=0)

    def test_sync_repeated_404s_never_open_breaker(self):
        client = self._sync_client()
        for _ in range(6):
            with patch.object(client.session, "get", side_effect=self._requests_error(404)):
                with pytest.raises(NetworkError):
                    client.get("/rpc/escrow/job-1")
        assert client.circuit_breaker.is_open is False
        assert client.circuit_breaker.failure_count == 0

    def test_sync_404_preserves_caller_error_contract(self):
        """The caller still sees NetworkError wrapping the HTTP status error —
        payments_helpers._find_http_status_error walks this chain for 404."""
        client = self._sync_client()
        err = self._requests_error(404)
        with patch.object(client.session, "get", side_effect=err):
            with pytest.raises(NetworkError) as exc:
                client.get("/rpc/escrow/job-1")
        assert exc.value.__cause__ is err
        assert exc.value.__cause__.response.status_code == 404

    def test_sync_404_does_not_reset_or_grow_failure_count(self):
        """Mixed sequence: 404 is neutral — it neither forgives the accrued
        5xx failure nor adds one, so two real failures still open."""
        client = self._sync_client()
        with patch.object(client.session, "get", side_effect=self._requests_error(500)):
            with pytest.raises(NetworkError):
                client.get("/x")
        assert client.circuit_breaker.failure_count == 1
        with patch.object(client.session, "get", side_effect=self._requests_error(404)):
            with pytest.raises(NetworkError):
                client.get("/rpc/escrow/job-1")
        assert client.circuit_breaker.failure_count == 1
        assert client.circuit_breaker.is_open is False
        with patch.object(client.session, "get", side_effect=self._requests_error(500)):
            with pytest.raises(NetworkError):
                client.get("/x")
        assert client.circuit_breaker.is_open is True

    def test_sync_5xx_still_opens_breaker(self):
        client = self._sync_client()
        for _ in range(2):
            with patch.object(client.session, "get", side_effect=self._requests_error(500)):
                with pytest.raises(NetworkError):
                    client.get("/x")
        assert client.circuit_breaker.is_open is True

    def test_sync_auth_and_throttle_4xx_still_count(self):
        for status in (401, 403, 408, 425, 429):
            client = self._sync_client()
            for _ in range(2):
                with patch.object(client.session, "get", side_effect=self._requests_error(status)):
                    with pytest.raises(NetworkError):
                        client.get("/x")
            assert client.circuit_breaker.is_open is True, f"status {status} must still count"

    def test_sync_transport_error_still_counts(self):
        client = self._sync_client()
        for _ in range(2):
            with patch.object(client.session, "get", side_effect=requests.ConnectionError("refused")):
                with pytest.raises(NetworkError):
                    client.get("/x")
        assert client.circuit_breaker.is_open is True

    @pytest.mark.asyncio
    async def test_async_repeated_404s_never_open_breaker(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", circuit_breaker_threshold=2, max_retries=0)
        for _ in range(6):
            with patch("httpx.AsyncClient.get", side_effect=self._httpx_error(404)):
                with pytest.raises(NetworkError):
                    await client.get("/rpc/escrow/job-1")
        assert client.circuit_breaker.is_open is False
        assert client.circuit_breaker.failure_count == 0

    @pytest.mark.asyncio
    async def test_async_404_preserves_caller_error_contract(self):
        """payments_helpers._lookup_escrow_record recovers the 404 by walking
        the cause chain for httpx.HTTPStatusError — that must keep working."""
        import httpx

        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", max_retries=0)
        err = self._httpx_error(404)
        with patch("httpx.AsyncClient.get", side_effect=err):
            with pytest.raises(NetworkError) as exc:
                await client.get("/rpc/escrow/job-1")
        assert exc.value.__cause__ is err
        assert isinstance(exc.value.__cause__, httpx.HTTPStatusError)
        assert exc.value.__cause__.response.status_code == 404

    @pytest.mark.asyncio
    async def test_async_5xx_still_opens_breaker(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", circuit_breaker_threshold=2, max_retries=0)
        for _ in range(2):
            with patch("httpx.AsyncClient.get", side_effect=self._httpx_error(500)):
                with pytest.raises(NetworkError):
                    await client.get("/x")
        assert client.circuit_breaker.is_open is True

    @pytest.mark.asyncio
    async def test_async_auth_4xx_still_counts(self):
        from aitbc.network import AsyncAITBCHTTPClient

        client = AsyncAITBCHTTPClient(base_url="http://node.test", circuit_breaker_threshold=2, max_retries=0)
        for _ in range(2):
            with patch("httpx.AsyncClient.get", side_effect=self._httpx_error(401)):
                with pytest.raises(NetworkError):
                    await client.get("/x")
        assert client.circuit_breaker.is_open is True
