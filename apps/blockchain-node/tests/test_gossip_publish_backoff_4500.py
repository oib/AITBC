"""#4500: the publish path participates in the shared dial backoff.

Before this row, ``publish()`` → ``_ensure_connection_unsafe()`` redialed a
fresh TCP+ws+auth handshake on EVERY publish once the connection was dead —
at consensus-round cadence, with zero backoff. During any hub degradation
the redial storm was self-sustaining (and tripped the server-side
challenge-mint limiter, turning it into an auth-failure feedback loop).

Pins:
- a failed dial engages a jittered cooloff and grows the shared width
- inside the cooloff both direct dials AND publishes fail fast without
  any new dial attempt (``websockets.connect`` is not even called)
- a gate refusal does not grow the backoff further
- the width caps at 30s
- an expired cooloff admits exactly one probe
- a successful dial clears the cooloff and resets the width
"""

from __future__ import annotations

import asyncio
import time

import pytest
import websockets
from aitbc_chain.gossip.backends.websocket import WebsocketGossipBackend

TOPIC = "blocks.bc-2"


def _backend() -> WebsocketGossipBackend:
    backend = WebsocketGossipBackend("ws://127.0.0.1:1/rpc/gossip/ws")
    backend._running = True
    return backend


def _fail_connect(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    async def _boom(*a, **k):
        calls.append("dial")
        raise OSError("simulated unreachable peer")

    monkeypatch.setattr(websockets, "connect", _boom)


@pytest.mark.asyncio
async def test_failed_dial_engages_cooloff_and_grows_width(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    calls: list[str] = []
    _fail_connect(monkeypatch, calls)
    backend._reconnect_backoff[TOPIC] = 4.0

    with pytest.raises(RuntimeError):
        await backend._ensure_connection_unsafe(TOPIC)

    assert calls == ["dial"]
    # width doubled (cap 30) and cooloff sits within the jitter bounds ±25%
    assert backend._reconnect_backoff[TOPIC] == 8.0
    remaining = backend._connect_cooloff_until[TOPIC] - time.monotonic()
    assert 4.0 * 0.7 < remaining <= 4.0 * 1.25


@pytest.mark.asyncio
async def test_dial_inside_cooloff_fails_fast_without_dialing(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    calls: list[str] = []
    _fail_connect(monkeypatch, calls)
    backend._connect_cooloff_until[TOPIC] = time.monotonic() + 5.0
    backend._reconnect_backoff[TOPIC] = 2.0

    with pytest.raises(RuntimeError, match="backoff"):
        await backend._ensure_connection_unsafe(TOPIC)

    # no dial attempted, and the refusal itself must not grow the width
    assert calls == []
    assert backend._reconnect_backoff[TOPIC] == 2.0


@pytest.mark.asyncio
async def test_publish_fails_fast_inside_cooloff(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    calls: list[str] = []
    _fail_connect(monkeypatch, calls)
    backend._connect_cooloff_until[TOPIC] = time.monotonic() + 5.0

    with pytest.raises(RuntimeError, match="backoff"):
        await backend.publish(TOPIC, {"height": 1})

    assert calls == []


@pytest.mark.asyncio
async def test_width_caps_at_30s(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    calls: list[str] = []
    _fail_connect(monkeypatch, calls)
    backend._reconnect_backoff[TOPIC] = 30.0

    with pytest.raises(RuntimeError):
        await backend._ensure_connection_unsafe(TOPIC)

    assert backend._reconnect_backoff[TOPIC] == 30.0


@pytest.mark.asyncio
async def test_expired_cooloff_admits_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    calls: list[str] = []
    _fail_connect(monkeypatch, calls)
    backend._connect_cooloff_until[TOPIC] = time.monotonic() - 0.01  # already expired

    with pytest.raises(RuntimeError):
        await backend._ensure_connection_unsafe(TOPIC)

    assert calls == ["dial"]


@pytest.mark.asyncio
async def test_success_clears_cooloff_and_resets_width(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()

    class _FakeWs:
        async def send(self, data: str) -> None:
            return None

        async def close(self) -> None:
            return None

    async def _fake_connect(*a, **k):
        return _FakeWs()

    async def _noop_auth(*a, **k):
        return None

    async def _never_reader(*a, **k):
        await asyncio.sleep(3600)

    monkeypatch.setattr(websockets, "connect", _fake_connect)
    monkeypatch.setattr(backend, "_authenticate", _noop_auth)
    monkeypatch.setattr(backend, "_send_peer_auth", _noop_auth)
    monkeypatch.setattr(backend, "_reader", _never_reader)
    backend._connect_cooloff_until[TOPIC] = time.monotonic() - 0.01
    backend._reconnect_backoff[TOPIC] = 16.0

    await backend._ensure_connection_unsafe(TOPIC)

    assert backend._reconnect_backoff[TOPIC] == 0.5
    assert TOPIC not in backend._connect_cooloff_until
    for task in list(backend._readers.values()):
        task.cancel()


@pytest.mark.asyncio
async def test_reconnect_sleeps_out_shared_cooloff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The subscriber loop derives its sleep from the cooloff, not the raw width."""
    backend = _backend()
    backend._ref_counts[TOPIC] = 1
    backend._queues[TOPIC] = asyncio.Queue()
    backend._connect_cooloff_until[TOPIC] = time.monotonic() + 0.15

    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _spy_sleep(s: float):
        delays.append(s)
        await real_sleep(min(s, 0.05))

    monkeypatch.setattr(asyncio, "sleep", _spy_sleep)

    async def _ensure_noop(topic: str) -> None:
        return None

    monkeypatch.setattr(backend, "_ensure_connection", _ensure_noop)
    await backend._reconnect(TOPIC)

    assert delays, "reconnect must sleep before dialing"
    assert 0.05 <= delays[0] <= 0.2  # cooloff-derived (~0.15), not the 0.5 default
