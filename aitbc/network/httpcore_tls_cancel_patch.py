"""Workaround for the upstream httpcore TLS-cancellation socket leak.

encode/httpcore#1128 (unfixed on master as of httpcore 1.0.9):
``AnyIOStream.start_tls`` guards its handshake-failure cleanup with
``except Exception`` — but ``asyncio.CancelledError`` is a BaseException,
so external task cancellation during the TLS handshake skips the
``aclose()`` entirely. The half-wrapped TCP socket is never closed, never
owned by the pool and never registered with the event loop: it rots in
the process until the server idle-closes it, after which the fd sits in
CLOSE_WAIT forever.

Ordinary httpx connect timeouts are not the defect trigger: the local
``fail_after(connect_timeout)`` scope converts its own cancellation into
``TimeoutError`` at the scope boundary, so upstream ``except Exception``
cleans that path up. The leak requires cancellation imposed from outside
the request task while the handshake is in flight. The chain node has
recurring cancellation-capable consumers of these peer HTTPS probes:
ASGI request handlers can be cancelled when their downstream client goes
away while they await SharedHttpClient peer/chain probes, and consensus
background tasks that scan mesh peers over HTTPS are explicitly cancellable
(for example unavailability fetch-sampler eviction around
``locate_voted_block``). Lifecycle shutdown is another cancellation source,
but is not the recurrence claim. This matches the production CLOSE_WAIT
fingerprint of the chain node (#4526): post-restart corpses carrying only
handshake-sized traffic to fleet ``https:443`` peers.

The patch replaces ``AnyIOStream.start_tls`` with the same body except
that the cleanup catches ``BaseException`` and force-closes the transport
stream (``anyio.aclose_forcefully`` shields the close against the very
cancellation that triggered it). Drop this module once a fixed httpcore
release is pinned.
"""

from __future__ import annotations

import ssl

import anyio
import anyio.streams.tls
import httpcore._backends.anyio as _anyio_backend
from httpcore._exceptions import (
    ConnectError,
    ConnectTimeout,
    map_exceptions,
)
from httpcore._backends.base import AsyncNetworkStream

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)

_applied = False
_original_start_tls = None

_PATCHED_MARK = "_aitbc_cancel_close_patched"


async def _start_tls_cancel_safe(
    self: _anyio_backend.AnyIOStream,
    ssl_context: ssl.SSLContext,
    server_hostname: str | None = None,
    timeout: float | None = None,
) -> AsyncNetworkStream:
    """``AnyIOStream.start_tls`` with cancellation-proof cleanup.

    Body mirrors httpcore 1.0.9 except the failure path catches
    BaseException (so CancelledError cannot slip past) and uses
    ``anyio.aclose_forcefully`` — a plain ``await self.aclose()`` would
    re-raise the pending cancellation before closing anything.
    """
    exc_map = {
        TimeoutError: ConnectTimeout,
        anyio.BrokenResourceError: ConnectError,
        anyio.EndOfStream: ConnectError,
        ssl.SSLError: ConnectError,
    }
    with map_exceptions(exc_map):
        try:
            with anyio.fail_after(timeout):
                ssl_stream = await anyio.streams.tls.TLSStream.wrap(
                    self._stream,
                    ssl_context=ssl_context,
                    hostname=server_hostname,
                    standard_compatible=False,
                    server_side=False,
                )
        except BaseException as exc:
            await anyio.aclose_forcefully(self._stream)
            raise exc
    return _anyio_backend.AnyIOStream(ssl_stream)


def apply() -> bool:
    """Install the patch (idempotent). Returns True when newly applied."""
    global _applied, _original_start_tls
    if _applied or getattr(_anyio_backend.AnyIOStream.start_tls, _PATCHED_MARK, False):
        _applied = True
        return False
    _original_start_tls = _anyio_backend.AnyIOStream.start_tls
    import httpcore

    if tuple(int(p) for p in httpcore.__version__.split(".")[:2]) != (1, 0):
        # The patch body mirrors 1.0.x verbatim; on any other major/minor,
        # fail loudly so the pin is re-validated instead of silently
        # stacking onto possibly-fixed upstream code.
        raise RuntimeError(f"httpcore {httpcore.__version__}: TLS-cancel patch validated against 1.0.x only")
    setattr(_start_tls_cancel_safe, _PATCHED_MARK, True)
    _anyio_backend.AnyIOStream.start_tls = _start_tls_cancel_safe  # type: ignore[method-assign]
    _applied = True
    logger.info("httpcore TLS-cancellation socket-leak workaround applied (httpcore#1128)")
    return True


def unapply() -> None:
    """Restore upstream behaviour — test support only."""
    global _applied
    if _original_start_tls is not None:
        _anyio_backend.AnyIOStream.start_tls = _original_start_tls  # type: ignore[method-assign]
    _applied = False
