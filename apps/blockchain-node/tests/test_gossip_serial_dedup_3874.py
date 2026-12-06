"""Pins for #3874 (MEM-GOSSIP-SERIAL-1): gossip serialization/digest dedup.

The gossip fan-out hands the SAME message object to every peer backend and
every subscriber queue. These tests prove the derived artifacts — the
websocket wire payload, the RPC ``send_json`` text and the deterministic
message id — are computed once per message object and reused, instead of
being re-serialized / re-digested per consumer.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from aitbc_chain.gossip import _internal
from aitbc_chain.gossip._internal import (
    _cached_message_id,
    _cached_send_json_text,
    _cached_wire_payload,
    _message_id,
)
from aitbc_chain.gossip.backends.websocket import WebsocketGossipBackend

TOPIC = "status.testnet"


class _CountingJson:
    """json shim installed over ``_internal.json`` counting dumps() calls.

    ``_message_id`` and the payload caches both serialize through this
    module attribute, so a single counter covers every derivation site.
    """

    dumps_calls = 0

    @staticmethod
    def dumps(*args: Any, **kwargs: Any) -> str:
        _CountingJson.dumps_calls += 1
        return json.dumps(*args, **kwargs)

    @staticmethod
    def loads(*args: Any, **kwargs: Any) -> Any:
        return json.loads(*args, **kwargs)


@pytest.fixture
def counting_json(monkeypatch: pytest.MonkeyPatch) -> type[_CountingJson]:
    _CountingJson.dumps_calls = 0
    monkeypatch.setattr(_internal, "json", _CountingJson)
    return _CountingJson


class _RecordingWS:
    """Minimal websocket stand-in: records raw payload strings, then resolves
    the in-flight publish ack directly.

    The real peer's ack arrives as a separate inbound frame whose echo would
    run ``_is_echo`` → its own ``_message_id`` digest; bypassing it here keeps
    the dumps counter scoped to the publish path this file pins.
    """

    def __init__(self, backend: WebsocketGossipBackend, topic: str):
        self._backend = backend
        self._topic = topic
        self.payloads: list[str] = []

    async def send(self, payload: str) -> None:
        self.payloads.append(payload)
        async with self._backend._ack_lock:
            for msg_id, (ack_event, _attempt) in list(self._backend._ack_events.items()):
                if msg_id.startswith(f"{self._topic}:"):
                    # asyncio.Event.set() is synchronous
                    ack_event.set()  # ratchet: unawaited-async

    async def close(self, close_timeout: float | None = None) -> None:
        return None


def _backend(peer: str) -> tuple[WebsocketGossipBackend, _RecordingWS]:
    backend = WebsocketGossipBackend("ws://127.0.0.1:9/rpc/gossip/ws", peer_name=peer)
    backend._running = True
    ws = _RecordingWS(backend, TOPIC)

    async def fake_ensure(topic: str) -> None:
        backend._websockets[topic] = ws

    backend._ensure_connection_unsafe = fake_ensure  # type: ignore[method-assign]
    return backend, ws


@pytest.mark.asyncio
async def test_wire_payload_serialized_once_across_peer_backends(counting_json) -> None:
    """Two peer backends publishing the same message object share ONE
    ``json.dumps(message, default=str)`` — the bytes on the wire are
    identical to the pre-#3874 per-peer serialization."""
    message = {"type": "status", "seq": 7, "note": "x" * 5000}
    peer1, ws1 = _backend("peer-a")
    peer2, ws2 = _backend("peer-b")

    await peer1._publish_with_ack(TOPIC, message, retry=False)
    first_dumps = counting_json.dumps_calls
    await peer2._publish_with_ack(TOPIC, message, retry=False)

    expected = json.dumps(message, default=str)
    assert ws1.payloads == [expected]
    assert ws2.payloads == [expected]
    # peer1 paid for: 1 canonical digest inside _message_id (message has no
    # id/hash) + 1 wire dumps — both memoized. peer2 added ZERO dumps: the
    # message id and the payload bytes were reused across peer backends.
    assert counting_json.dumps_calls == first_dumps


@pytest.mark.asyncio
async def test_message_id_not_recomputed_for_record_sent() -> None:
    """``_record_sent`` receives the id computed in ``_publish_with_ack`` —
    the publish path must not digest the payload a second time."""
    message = {"type": "status", "seq": 9, "blob": "y" * 4000}
    backend, ws = _backend("peer-c")

    real_compute = backend._compute_message_id
    compute_calls: list[str] = []

    def counting_compute(topic: str, msg: Any) -> str:
        compute_calls.append(topic)
        return real_compute(topic, msg)

    backend._compute_message_id = counting_compute  # type: ignore[method-assign]
    await backend._publish_with_ack(TOPIC, message, retry=False)

    # Pre-#3874 this path called _compute_message_id twice (msg_id +
    # _record_sent). Now the publish path uses _cached_message_id and
    # _record_sent takes the id as an argument: zero calls.
    assert compute_calls == []
    msg_id = _message_id(TOPIC, message)
    assert msg_id in backend._sent_message_ids
    assert ws.payloads == [json.dumps(message, default=str)]


@pytest.mark.asyncio
async def test_retry_attempt_reuses_cached_artifacts(counting_json) -> None:
    """A timed-out first attempt + retry must not re-digest or re-serialize:
    both go through the same per-object cache."""
    message = {"type": "status", "seq": 11, "blob": "z" * 3000}
    backend, ws = _backend("peer-d")
    # First send never acks (no ack registered -> wait_for times out only if
    # ack_timeout tiny); simulate by making the first send drop the ack.
    sends = {"n": 0}
    real_send = ws.send

    async def flaky_send(payload: str) -> None:
        sends["n"] += 1
        if sends["n"] == 1:
            ws.payloads.append(payload)
            return  # ack never arrives -> TimeoutError -> retry once
        await real_send(payload)

    ws.send = flaky_send  # type: ignore[method-assign]
    backend._ack_timeout = 0.05

    await backend._publish_with_ack(TOPIC, message, retry=True)

    assert len(ws.payloads) == 2
    assert ws.payloads[0] == ws.payloads[1] == json.dumps(message, default=str)
    # id digest (1) + wire dumps (1); the retry added nothing.
    assert counting_json.dumps_calls == 2


def test_cached_message_id_matches_uncached() -> None:
    message = {"type": "tx", "hash": "0xabc", "v": 1}
    first = _cached_message_id(TOPIC, message)
    second = _cached_message_id(TOPIC, message)
    assert first == second == _message_id(TOPIC, message)
    # A distinct object with equal content gets its own entry but the same id.
    twin = dict(message)
    assert _cached_message_id(TOPIC, twin) == first


def test_cached_send_json_text_matches_starlette_send_json() -> None:
    """The shared RPC text must be byte-identical to what
    ``starlette.WebSocket.send_json`` would have produced per subscriber."""
    message = {"type": "block", "ts": 1.5, "unicode": "héllo", "items": [1, 2]}
    expected = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    assert _cached_send_json_text(message) == expected
    assert _cached_send_json_text(message) is _cached_send_json_text(message)


def test_cached_wire_payload_matches_legacy_dumps() -> None:
    message = {"type": "mempool", "txs": [{"h": "0x1"}, {"h": "0x2"}]}
    expected = json.dumps(message, default=str)
    assert _cached_wire_payload(message) == expected
    assert _cached_wire_payload(message) is _cached_wire_payload(message)
