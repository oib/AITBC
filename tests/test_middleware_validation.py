"""Tests for request validation middleware.

Rewritten in V23-71 tranche 3. Every test here previously exercised an interface that
v0.22's CORE-13 removed: a `max_response_size` constructor argument, a response-body size
cap, and a request cap that trusted the `Content-Length` header. CORE-13 replaced all of
that with a read of the actual body stream, precisely because a chunked request or a
spoofed `Content-Length` walked through the header check untouched.

So the file asserted the bypass it was meant to guard against, for ten days, in a middleware
that fronts every service. Nothing said so because `tests/test_middleware_validation.py`
sits at `tests/` root, which no `testpaths` entry collects.

The tests below cover the contract that exists: the body is read and capped as it arrives,
the header is not consulted at all, and the limit holds whatever the header claims.

#4282: rewritten again against the pure-ASGI ``__call__(scope, receive, send)`` —
``e80fa7a473`` removed ``dispatch`` when the middleware left
``BaseHTTPMiddleware``. The body contract is unchanged: the middleware buffers the
request body and replays it to the app through ``receive``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from aitbc.middleware.validation import RequestValidationMiddleware


def _scope(path: str = "/test", headers: list[tuple[bytes, bytes]] | None = None) -> dict:
    return {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": headers or [],
        "client": ("127.0.0.1", 1234),
        "query_string": b"",
        "state": {},
    }


def _receive(chunks: list[bytes]):
    """An ASGI ``receive`` yielding ``chunks`` as ``http.request`` messages."""
    state = {"i": 0}

    async def receive() -> dict[str, Any]:
        if state["i"] < len(chunks):
            body = chunks[state["i"]]
            state["i"] += 1
            return {"type": "http.request", "body": body, "more_body": state["i"] < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


async def _collect_send() -> tuple[list[dict], Any]:
    messages: list[dict] = []

    async def send(message: dict) -> None:
        messages.append(message)

    return messages, send


def _response_start(messages: list[dict]) -> dict:
    return next(m for m in messages if m["type"] == "http.response.start")


class TestRequestValidationMiddleware:
    """Tests for RequestValidationMiddleware"""

    def test_initialization(self):
        """Default request cap is 10MB."""
        middleware = RequestValidationMiddleware(AsyncMock())

        assert middleware.max_request_size == 10 * 1024 * 1024

    def test_initialization_custom_size(self):
        """The cap is settable."""
        middleware = RequestValidationMiddleware(AsyncMock(), max_request_size=5 * 1024 * 1024)

        assert middleware.max_request_size == 5 * 1024 * 1024

    @pytest.mark.asyncio
    async def test_call_body_within_limit(self):
        """A body under the cap reaches the app, replayed through ``receive``."""
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(), _receive([b"x" * 512]), send)

        app.assert_called_once()
        # The stream is consumed here, so the buffered body is replayed to the
        # app through the receive callable it was handed.
        replay_receive = app.call_args[0][1]
        replayed = await replay_receive()
        assert replayed["body"] == b"x" * 512

    @pytest.mark.asyncio
    async def test_call_empty_body(self):
        """No body at all is fine."""
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(), _receive([]), send)

        app.assert_called_once()
        replay_receive = app.call_args[0][1]
        replayed = await replay_receive()
        assert replayed["body"] == b""

    @pytest.mark.asyncio
    @patch("aitbc.middleware.validation.logger")
    async def test_call_body_over_limit(self, mock_logger):
        """A body over the cap is refused with 413 and never reaches the app."""
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(), _receive([b"x" * 2048]), send)

        app.assert_not_called()
        assert _response_start(messages)["status"] == 413
        mock_logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_call_body_exactly_at_limit(self):
        """The cap is inclusive: exactly max_request_size bytes is allowed."""
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(), _receive([b"x" * 1024]), send)

        app.assert_called_once()

    @pytest.mark.asyncio
    async def test_call_ignores_lying_content_length(self):
        """A `Content-Length` that understates the body does not get the body through.

        This is CORE-13. The previous middleware read the header, believed it, and let
        anything with a small enough number in it past.
        """
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(headers=[(b"content-length", b"10")]), _receive([b"x" * 4096]), send)

        app.assert_not_called()
        assert _response_start(messages)["status"] == 413

    @pytest.mark.asyncio
    async def test_call_caps_chunked_body_with_no_content_length(self):
        """A chunked upload with no `Content-Length` is capped as it arrives.

        The limit trips partway through rather than after the whole body is buffered, so an
        unbounded stream cannot exhaust memory first.
        """
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(), _receive([b"x" * 256] * 100), send)

        app.assert_not_called()
        assert _response_start(messages)["status"] == 413

    @pytest.mark.asyncio
    async def test_call_does_not_read_content_length_header(self):
        """An unparseable `Content-Length` is simply not consulted."""
        app = AsyncMock()
        middleware = RequestValidationMiddleware(app, max_request_size=1024)
        messages, send = await _collect_send()

        await middleware(_scope(headers=[(b"content-length", b"invalid")]), _receive([b"small"]), send)

        app.assert_called_once()
