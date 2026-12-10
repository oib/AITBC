"""Pin for #4526 respin: cancellation during a TLS handshake must not leak fds.

Reproduces the production CLOSE_WAIT fingerprint: an httpx request cancelled
mid-TLS-handshake orphans the TCP socket (httpcore#1128 — the ``except
Exception`` cleanup guard in ``AnyIOStream.start_tls`` cannot catch
CancelledError). The orphaned fd is never closed — not by the pool, not by
``aclose()`` — and rots into CLOSE_WAIT once the server gives up on it.

The mutation check is intrinsic: unapplying the workaround must turn the
pin red again.
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time

import httpx
import pytest

from aitbc.network import httpcore_tls_cancel_patch as patch_mod

pytestmark = pytest.mark.skipif(not os.path.exists("/proc/self/fd"), reason="linux-only fd accounting")


def _socket_fd_count() -> int:
    n = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith("socket:"):
                n += 1
        except OSError:
            pass
    return n


class _HandshakeStallServer:
    """Accepts TCP and never answers the TLS handshake — cancellation is
    guaranteed to land inside the handshake window, no timing races."""

    def __init__(self) -> None:
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(64)
        self.port = self._srv.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return

            def hold(c: socket.socket) -> None:
                try:
                    c.settimeout(8)
                    try:
                        c.recv(4096)  # swallow the ClientHello, never answer
                    except socket.timeout:
                        pass
                    time.sleep(1.0)  # then close: orphaned fds go CLOSE_WAIT
                finally:
                    try:
                        c.close()
                    except OSError:
                        pass

            threading.Thread(target=hold, args=(conn,), daemon=True).start()

    def close(self) -> None:
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass


async def _cancel_burst(port: int, n: int = 12) -> None:
    client = httpx.AsyncClient(verify=False, timeout=httpx.Timeout(5.0))
    try:
        for _ in range(n):
            task = asyncio.ensure_future(client.get(f"https://127.0.0.1:{port}/rpc/head"))
            await asyncio.sleep(0.05)  # handshake never completes — cancel always lands inside it
            task.cancel()
            try:
                await task
            # the burst deliberately cancels; outcome is irrelevant, only fd accounting matters
            except BaseException:  # noqa: BLE001,S110
                pass
        await asyncio.sleep(1.6)  # let the server close its side; orphans would surface
    finally:
        await client.aclose()
        await asyncio.sleep(0.2)


@pytest.mark.asyncio
async def test_cancelled_tls_handshake_does_not_leak_fds() -> None:
    patch_mod.apply()
    server = _HandshakeStallServer()
    try:
        baseline = _socket_fd_count()
        await _cancel_burst(server.port)
        leaked = _socket_fd_count() - baseline
        assert leaked <= 1, f"cancelled TLS handshakes leaked {leaked} socket fds"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_mutation_unpatched_httpcore_leaks() -> None:
    """Mutation control: with upstream (unpatched) httpcore the same burst
    MUST leak — proving the pin above actually exercises the defect."""
    patch_mod.unapply()
    try:
        server = _HandshakeStallServer()
        try:
            baseline = _socket_fd_count()
            await _cancel_burst(server.port)
            leaked = _socket_fd_count() - baseline
            assert leaked >= 4, (
                f"unpatched httpcore leaked only {leaked} fds — the pin cannot distinguish fixed from broken and is worthless"
            )
        finally:
            server.close()
    finally:
        patch_mod.apply()
