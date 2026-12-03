"""#3908 pins — exchange body cap must bound the stream, not the buffer.

``_dispatch`` used to ``await request.body()`` before checking the size, so
a chunked upload paid its full size in memory before the 413. The cap now
runs while streaming, with the declared Content-Length as a fast pre-check.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from apps.exchange.simple_exchange import main as exchange_main


def _request(chunks: list[bytes], headers: dict[str, str] | None = None) -> Mock:

    async def _stream():
        for chunk in chunks:
            yield chunk

    request = Mock()
    request.headers = headers or {}
    request.stream = _stream
    return request


@pytest.mark.asyncio
async def test_read_body_capped_returns_none_over_limit() -> None:
    request = _request([b"x" * 60, b"y" * 60])
    assert await exchange_main._read_body_capped(request, 100) is None


@pytest.mark.asyncio
async def test_read_body_capped_joins_under_limit() -> None:
    request = _request([b"x" * 40, b"y" * 40])
    assert await exchange_main._read_body_capped(request, 100) == b"x" * 40 + b"y" * 40


@pytest.mark.asyncio
async def test_dispatch_chunked_over_cap_gets_413() -> None:
    """No Content-Length (chunked) — the stream cap still fires, and the
    whole stream is consumed so the 413 reaches the client instead of a
    reset connection (test_oversized_body_is_413)."""
    consumed = []

    async def _tracking_stream():
        for _i in range(3):
            chunk = b"x" * (exchange_main.MAX_BODY_BYTES // 2 + 1)
            consumed.append(len(chunk))
            yield chunk

    request = Mock()
    request.headers = {}
    request.stream = _tracking_stream
    response = await exchange_main._dispatch(request, "POST")
    assert response.status_code == 413
    assert sum(consumed) == 3 * (exchange_main.MAX_BODY_BYTES // 2 + 1)
