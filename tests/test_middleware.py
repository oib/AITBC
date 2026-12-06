"""
Tests for AITBC middleware modules
"""

from unittest.mock import patch

import pytest
from fastapi import HTTPException

from aitbc.middleware.error_handler import ErrorHandlerMiddleware
from aitbc.middleware.performance import PerformanceLoggingMiddleware
from aitbc.middleware.request_id import RequestIDMiddleware


def _scope(path: str = "/test", method: str = "GET", headers: list | None = None) -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "client": ("127.0.0.1", 50000),
        "query_string": b"",
        "state": {},
    }


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


async def _run(middleware, scope: dict) -> list[dict]:
    """Drive the pure-ASGI middleware and return the sent messages."""
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await middleware(scope, receive, send)
    return sent


def _response_start(sent: list[dict]) -> dict:
    return next(m for m in sent if m["type"] == "http.response.start")


def _header(message: dict, name: bytes) -> bytes | None:
    for key, value in message.get("headers", []):
        if key.lower() == name:
            return value
    return None


class TestPerformanceLoggingMiddleware:
    """Tests for PerformanceLoggingMiddleware"""

    @pytest.mark.asyncio
    async def test_call_adds_performance_header(self):
        """The middleware adds an X-Process-Time header to the response."""
        middleware = PerformanceLoggingMiddleware(_ok_app)

        sent = await _run(middleware, _scope())

        start = _response_start(sent)
        process_time = _header(start, b"x-process-time")
        assert process_time is not None
        assert float(process_time) >= 0

    @pytest.mark.asyncio
    async def test_call_logs_performance_metrics(self):
        """A fast 2xx logs at debug, not info/warning."""
        middleware = PerformanceLoggingMiddleware(_ok_app)

        with patch("aitbc.middleware.performance.logger") as mock_logger:
            await _run(middleware, _scope(path="/api/test", method="POST"))
            mock_logger.debug.assert_called_once()
            mock_logger.info.assert_not_called()
            mock_logger.warning.assert_not_called()
            assert "Request performance" in mock_logger.debug.call_args[0][0]

    @pytest.mark.asyncio
    async def test_call_measures_time_correctly(self):
        """The measured duration is a sane positive float."""
        middleware = PerformanceLoggingMiddleware(_ok_app)

        sent = await _run(middleware, _scope())

        process_time = float(_header(_response_start(sent), b"x-process-time"))
        assert 0 <= process_time < 1.0  # Should complete in under 1 second


class TestRequestIDMiddleware:
    """Tests for RequestIDMiddleware"""

    @pytest.mark.asyncio
    async def test_call_generates_request_id_when_missing(self):
        """A request without X-Request-ID gets a generated one."""
        scope = _scope()
        middleware = RequestIDMiddleware(_ok_app)

        sent = await _run(middleware, scope)

        request_id = _header(_response_start(sent), b"x-request-id")
        assert request_id is not None
        assert len(request_id) > 0
        assert scope["state"]["request_id"].encode() == request_id

    @pytest.mark.asyncio
    async def test_call_uses_existing_request_id_from_header(self):
        """A safe inbound X-Request-ID is echoed back."""
        existing_id = "test-request-id-123"
        scope = _scope(method="POST", path="/api/test", headers=[(b"x-request-id", existing_id.encode())])
        middleware = RequestIDMiddleware(_ok_app)

        sent = await _run(middleware, scope)

        assert _header(_response_start(sent), b"x-request-id") == existing_id.encode()
        assert scope["state"]["request_id"] == existing_id

    @pytest.mark.asyncio
    async def test_call_logs_request_info(self):
        """Incoming logs info; a 2xx completion logs debug."""
        middleware = RequestIDMiddleware(_ok_app)

        with patch("aitbc.middleware.request_id.logger") as mock_logger:
            await _run(middleware, _scope())
            # Start is info, completion is debug for a 2xx on a non-quiet path. It used to
            # be info for both, which is where the `>= 2` came from.
            assert mock_logger.info.call_count == 1
            assert mock_logger.debug.call_count == 1


class _RaisingApp:
    """ASGI app that raises instead of responding."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def __call__(self, scope, receive, send):
        raise self.exc


class TestErrorHandlerMiddleware:
    """Tests for ErrorHandlerMiddleware"""

    @pytest.mark.asyncio
    async def test_call_passes_through_normal_response(self):
        """A normal response streams through untouched."""
        middleware = ErrorHandlerMiddleware(_ok_app)

        sent = await _run(middleware, _scope())

        assert _response_start(sent)["status"] == 200
        assert any(m["type"] == "http.response.body" for m in sent)

    @pytest.mark.asyncio
    async def test_call_handles_http_exception(self):
        """An HTTPException becomes a JSON error response with its status."""
        middleware = ErrorHandlerMiddleware(_RaisingApp(HTTPException(status_code=404, detail="Not found")))

        sent = await _run(middleware, _scope(path="/api/error"))

        start = _response_start(sent)
        assert start["status"] == 404
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert b"error" in body
        assert b"Not found" in body

    @pytest.mark.asyncio
    async def test_call_handles_generic_exception(self):
        """An unexpected exception becomes a 500 JSON error response."""
        middleware = ErrorHandlerMiddleware(_RaisingApp(ValueError("Something went wrong")))

        sent = await _run(middleware, _scope(path="/api/crash", method="POST"))

        assert _response_start(sent)["status"] == 500
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert b"internal_error" in body

    @pytest.mark.asyncio
    async def test_call_logs_http_exception(self):
        """HTTPExceptions log at warning."""
        middleware = ErrorHandlerMiddleware(_RaisingApp(HTTPException(status_code=400, detail="Bad request")))

        with patch("aitbc.middleware.error_handler.logger") as mock_logger:
            await _run(middleware, _scope())
            mock_logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_call_logs_generic_exception(self):
        """Unexpected exceptions log at error."""
        middleware = ErrorHandlerMiddleware(_RaisingApp(RuntimeError("Runtime error")))

        with patch("aitbc.middleware.error_handler.logger") as mock_logger:
            await _run(middleware, _scope())
            mock_logger.error.assert_called_once()
