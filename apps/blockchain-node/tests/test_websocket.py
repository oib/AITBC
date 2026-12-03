from __future__ import annotations

import asyncio
import json
import time
from contextlib import ExitStack
from types import SimpleNamespace

from aitbc_chain.app import create_app
from aitbc_chain.config import settings
from aitbc_chain.gossip import gossip_broker
from aitbc_chain.rpc import websocket as websocket_module
from aitbc.security import RateLimiter
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocket, WebSocketDisconnect


@pytest.fixture(autouse=True)
def _gossip_test_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable auth and raise rate limits for the functional websocket tests."""
    monkeypatch.setattr(settings, "gossip_auth_enabled", False)
    monkeypatch.setattr(settings, "gossip_max_messages_per_minute", 1_000_000)
    monkeypatch.setattr(settings, "gossip_max_concurrent_connections_per_ip", 100)
    monkeypatch.setattr(
        websocket_module,
        "_gossip_msg_rate",
        RateLimiter(rate=1_000_000, per=60),
    )


def _publish(topic: str, message: dict) -> None:
    """Publish directly to the in-memory backend from the app's event loop.

    This wakes websocket subscribers without depending on cross-loop-safe
    asyncio primitives in the broker's global dedup/priority path.
    """
    loop = getattr(gossip_broker, "_app_loop", None)
    if loop is None:
        loop = asyncio.get_event_loop()

    async def _do_publish():
        backend = gossip_broker._backend
        if backend is None:
            raise RuntimeError("Gossip broker has no backend")
        await backend.publish(topic, message)

    fut = asyncio.run_coroutine_threadsafe(_do_publish(), loop)
    fut.result(timeout=5.0)


def test_gossip_websocket_public_topic_stream() -> None:
    """The /rpc/gossip/ws endpoint supports arbitrary public topics."""
    topic = "transactions"
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/rpc/gossip/ws?topic={topic}") as websocket:
            payload = {
                "tx_hash": "0x" + "b" * 64,
                "sender": "alice",
                "recipient": "carol",
                "payload": {"amount": 2},
                "nonce": 7,
                "fee": 1,
                "type": "TRANSFER",
            }
            _publish(topic, payload)
            message = websocket.receive_json()
            assert message == payload


def test_gossip_websocket_multiple_subscribers_receive_all_payloads() -> None:
    topic = "transactions"
    with TestClient(create_app()) as client, ExitStack() as stack:
        sockets = [stack.enter_context(client.websocket_connect(f"/rpc/gossip/ws?topic={topic}")) for _ in range(3)]

        payloads = [
            {
                "tx_hash": "0x" + "b" * 64,
                "sender": "alice",
                "recipient": f"user-{i}",
                "payload": {"amount": i},
                "nonce": i,
                "fee": 1,
                "type": "TRANSFER",
            }
            for i in range(5)
        ]

        for payload in payloads:
            _publish(topic, payload)

        for socket in sockets:
            received = [socket.receive_json() for _ in payloads]
            assert received == payloads

        final_payload = {
            "tx_hash": "0x" + "f" * 64,
            "sender": "alice",
            "recipient": "zoe",
            "payload": {"amount": 99},
            "nonce": 99,
            "fee": 1,
            "type": "TRANSFER",
        }
        _publish(topic, final_payload)

        for socket in sockets:
            assert socket.receive_json() == final_payload


def test_gossip_websocket_high_volume_load() -> None:
    message_count = 40
    subscriber_count = 4
    topic = "transactions"

    with TestClient(create_app()) as client, ExitStack() as stack:
        sockets = [
            stack.enter_context(client.websocket_connect(f"/rpc/gossip/ws?topic={topic}")) for _ in range(subscriber_count)
        ]

        payloads = []
        for i in range(message_count):
            payload = {
                "tx_hash": "0x" + f"{i + 100:064x}",
                "sender": "alice",
                "recipient": f"user-{i}",
                "payload": {"amount": i},
                "nonce": i,
                "fee": 1,
                "type": "TRANSFER",
            }
            payloads.append(payload)
            _publish(topic, payload)

        for socket in sockets:
            received = [socket.receive_json() for _ in payloads]
            assert received == payloads


def test_gossip_websocket_topic_isolation() -> None:
    """Subscribers to one gossip topic must not receive messages from another."""
    topic_a = "transactions"
    topic_b = "status.ait-mainnet"
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/rpc/gossip/ws?topic={topic_a}") as ws_a:
            with client.websocket_connect(f"/rpc/gossip/ws?topic={topic_b}") as ws_b:
                _publish(topic_a, {"msg": "for a"})
                assert ws_a.receive_json() == {"msg": "for a"}
                _publish(topic_b, {"msg": "for b"})
                assert ws_b.receive_json() == {"msg": "for b"}


def test_gossip_websocket_missing_topic_rejects() -> None:
    """The endpoint requires a topic query parameter."""
    with TestClient(create_app()) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/rpc/gossip/ws"):
                pass


def test_gossip_websocket_publish_failure_keeps_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broker publish failure drops the message but must not close the conn.

    Regression for the 2026-09-27 partition test: an ACL-denied blocks.*
    publish tore down the whole socket and churned the attestation
    transport. The fix catches the publish error only — the socket stays
    open and ``gossip_broker_publish_failed_total`` counts the drop.
    """
    from unittest.mock import AsyncMock

    from aitbc_chain.metrics import metrics_registry

    metrics_registry.reset()
    monkeypatch.setattr(gossip_broker, "publish", AsyncMock(side_effect=RuntimeError("NOPERM")))

    topic = "transactions"
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/rpc/gossip/ws?topic={topic}") as websocket:
            # This publish hits the patched (failing) broker and is dropped.
            websocket.send_json({"tx_hash": "0x" + "a" * 64, "type": "TRANSFER"})

            # The receive path must still work — the socket is alive when a
            # backend message arrives and is delivered.
            payload = {"tx_hash": "0x" + "c" * 64, "type": "TRANSFER"}
            _publish(topic, payload)
            assert websocket.receive_json() == payload

    assert "gossip_broker_publish_failed_total 1.0" in metrics_registry.render_prometheus()


def test_gossip_websocket_unauthorized_publish_still_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auth failures still close: the publish-failure catch must not widen.

    A non-validator publish to a restricted topic without completing the
    challenge/response gets the error frame and a 1008 close.
    """
    monkeypatch.setattr(settings, "gossip_auth_enabled", True)
    monkeypatch.setattr(
        settings,
        "validator_set",
        '[{"address": "0x1111111111111111111111111111111111111111"}]',
    )

    with TestClient(create_app()) as client:
        with client.websocket_connect("/rpc/gossip/ws?topic=blocks.test") as websocket:
            challenge = websocket.receive_json()
            assert challenge["type"] == "auth_challenge"
            websocket.send_json({"type": "block", "hash": "0x" + "d" * 64})
            error = websocket.receive_json()
            assert "authentication required" in error["error"].lower()
            with pytest.raises(WebSocketDisconnect) as excinfo:
                websocket.receive_json()
            assert excinfo.value.code == 1008


def test_gossip_websocket_bad_auth_response_still_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed challenge/response closes the conn, unaffected by the publish catch."""
    monkeypatch.setattr(settings, "gossip_auth_enabled", True)
    monkeypatch.setattr(
        settings,
        "validator_set",
        '[{"address": "0x1111111111111111111111111111111111111111"}]',
    )

    with TestClient(create_app()) as client:
        with client.websocket_connect("/rpc/gossip/ws?topic=blocks.test") as websocket:
            websocket.receive_json()  # auth_challenge
            websocket.send_json(
                {
                    "type": "auth_response",
                    "address": "0x2222222222222222222222222222222222222222",  # not in the set
                    "signature": "ab" * 65,
                    "challenge": "bogus",
                    "timestamp": 0.0,
                }
            )
            error = websocket.receive_json()
            assert "not a validator" in error["error"].lower()
            with pytest.raises(WebSocketDisconnect) as excinfo:
                websocket.receive_json()
            assert excinfo.value.code == 1008


def test_gossip_websocket_scoped_auth_and_replay_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1128: a valid scoped auth_response is accepted once; replay fails."""
    from aitbc_chain.gossip import gossip_auth

    key = "33" * 32
    from eth_keys import keys

    address = keys.PrivateKey(bytes.fromhex(key)).public_key.to_checksum_address()
    monkeypatch.setattr(settings, "gossip_auth_enabled", True)
    monkeypatch.setattr(settings, "gossip_auth_require_scope", False)
    monkeypatch.setattr(settings, "validator_set", f'[{{"address": "{address}"}}]')

    with TestClient(create_app()) as client:
        with client.websocket_connect("/rpc/gossip/ws?topic=blocks.test") as websocket:
            challenge = websocket.receive_json()
            assert challenge["type"] == "auth_challenge"
            scope = gossip_auth.channel_scope("blocks.test")
            signature = gossip_auth.sign_challenge(challenge["challenge"], address, challenge["timestamp"], key, scope)
            response = {
                "type": "auth_response",
                "address": address,
                "signature": signature,
                "timestamp": challenge["timestamp"],
                "challenge": challenge["challenge"],
            }
            websocket.send_json(response)
            ok = websocket.receive_json()
            assert ok.get("type") == "auth_ok"
            # replay of the identical response: the challenge was consumed
            websocket.send_json(response)

            msg = websocket.receive_json()
            assert "error" in msg or msg.get("type") != "auth_ok"


def test_gossip_websocket_unscoped_auth_flag_on_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1128: require_scope ON refuses an unscoped auth_response; OFF accepts it."""
    from aitbc_chain.gossip import gossip_auth

    key = "44" * 32
    from eth_keys import keys

    address = keys.PrivateKey(bytes.fromhex(key)).public_key.to_checksum_address()
    monkeypatch.setattr(settings, "gossip_auth_enabled", True)
    monkeypatch.setattr(settings, "validator_set", f'[{{"address": "{address}"}}]')

    def _try(flag: bool) -> dict:
        monkeypatch.setattr(settings, "gossip_auth_require_scope", flag)
        with TestClient(create_app()) as client:
            with client.websocket_connect("/rpc/gossip/ws?topic=blocks.test") as websocket:
                challenge = websocket.receive_json()
                signature = gossip_auth.sign_challenge(challenge["challenge"], address, challenge["timestamp"], key)
                websocket.send_json(
                    {
                        "type": "auth_response",
                        "address": address,
                        "signature": signature,
                        "timestamp": challenge["timestamp"],
                        "challenge": challenge["challenge"],
                    }
                )
                return websocket.receive_json()

    assert _try(False).get("type") == "auth_ok"
    assert "error" in _try(True)


def _gossip_ws_scope(client_ip: str) -> dict:
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": "/rpc/gossip/ws",
        "raw_path": b"/rpc/gossip/ws",
        "query_string": b"topic=transactions",
        "root_path": "",
        "headers": [],
        "client": (client_ip, 4444),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


async def _empty_receive() -> dict:
    return {"type": "websocket.disconnect"}


async def _empty_send(message: dict) -> None:
    return None


def _gossip_ws(client_ip: str) -> WebSocket:
    return WebSocket(_gossip_ws_scope(client_ip), receive=_empty_receive, send=_empty_send)


async def _noop(*args: object, **kwargs: object) -> None:
    return None


async def _receive_disconnect() -> str:
    raise WebSocketDisconnect()


async def _send_json_noop(message: dict) -> None:
    return None


async def _hang_forever(*args: object, **kwargs: object) -> None:
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_gossip_websocket_hung_close_still_releases_ip_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1158: a client that vanishes during teardown close must not strand the count.

    ``websocket.close()`` is bounded by ``asyncio.wait_for``; without the
    bound a hung close leaves ``_gossip_ip_connections`` inflated forever.
    """
    monkeypatch.setattr(websocket_module, "_GOSSIP_WS_OP_TIMEOUT", 0.05)
    ip = "198.51.100.23"
    websocket_module._gossip_ip_connections.pop(ip, None)

    ws = _gossip_ws(ip)
    ws.accept = _noop  # type: ignore[method-assign]
    ws.receive_text = _receive_disconnect  # type: ignore[method-assign]
    ws.send_json = _send_json_noop  # type: ignore[method-assign]
    ws.close = _hang_forever  # type: ignore[method-assign]

    try:
        await asyncio.wait_for(websocket_module.gossip_websocket(ws), timeout=5.0)
        assert websocket_module._gossip_ip_connections.get(ip, 0) == 0
    finally:
        websocket_module._gossip_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_gossip_websocket_hung_send_still_releases_ip_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1165: a peer that stops reading must not park the broker->client forwarder.

    ``send_json`` is bounded by ``_GOSSIP_WS_OP_TIMEOUT``; without the bound a
    hung send leaves the forwarder (and the per-IP slot) wedged forever. The
    client side stays connected (receive hangs) so the broker->client send is
    the path under test; subscription.close() must still run on unwind.
    """
    monkeypatch.setattr(websocket_module, "_GOSSIP_WS_OP_TIMEOUT", 0.05)
    ip = "198.51.100.25"
    websocket_module._gossip_ip_connections.pop(ip, None)
    closed: list[bool] = []

    class _Subscription:
        def __aiter__(self):
            async def _gen():
                yield {"type": "test"}
                await asyncio.Event().wait()

            return _gen()

        def close(self) -> None:
            closed.append(True)

    async def _subscribe(topic: str, max_queue_size: int = 100) -> _Subscription:
        return _Subscription()

    monkeypatch.setattr(websocket_module.gossip_broker, "subscribe", _subscribe)

    ws = _gossip_ws(ip)
    ws.accept = _noop  # type: ignore[method-assign]
    ws.receive_text = _hang_forever  # type: ignore[method-assign]
    ws.send_json = _hang_forever  # type: ignore[method-assign]
    ws.close = _noop  # type: ignore[method-assign]

    try:
        await asyncio.wait_for(websocket_module.gossip_websocket(ws), timeout=5.0)
        assert websocket_module._gossip_ip_connections.get(ip, 0) == 0
        assert closed == [True]
    finally:
        websocket_module._gossip_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_gossip_ws_send_json_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3923: ``_gossip_ws_send_json``'s wait_for is the bound itself — pin it
    directly. The end-to-end hung-send pin cannot reach this seam (no
    send_json fires in its flow), which is why the nightly mutation spot
    reported a false PASS on the unbounded variant."""
    monkeypatch.setattr(websocket_module, "_GOSSIP_WS_OP_TIMEOUT", 0.05)
    ws = _gossip_ws("198.51.100.27")
    ws.send_json = _hang_forever  # type: ignore[method-assign]

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            websocket_module._gossip_ws_send_json(ws, {"type": "ping"}),
            timeout=2.0,
        )
    # The inner bound fires at ~0.05s; an unbounded send would ride the
    # 2s outer cap — elapsed time is what distinguishes them.
    assert time.monotonic() - start < 1.0


@pytest.mark.asyncio
async def test_gossip_websocket_hung_fanout_send_still_releases_ip_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3923: the broker->client fanout send is bounded too.

    ``_gossip_forward_one_message`` sends via ``_gossip_ws_send_text`` —
    ``send_json`` mocks cannot reach it, which is how the #3874
    ``_stream_topic`` regression (raw ``send_text``, no ``wait_for``)
    slipped past ``test_gossip_websocket_hung_send_still_releases_ip_count``.
    A subscriber that stops reading mid-stream must time out the send,
    unwind the forwarder and still release the per-IP slot.
    """
    monkeypatch.setattr(websocket_module, "_GOSSIP_WS_OP_TIMEOUT", 0.05)
    ip = "198.51.100.26"
    websocket_module._gossip_ip_connections.pop(ip, None)
    closed: list[bool] = []

    class _Subscription:
        def __aiter__(self):
            async def _gen():
                yield {"type": "test"}
                await asyncio.Event().wait()

            return _gen()

        def close(self) -> None:
            closed.append(True)

    async def _subscribe(topic: str, max_queue_size: int = 100) -> _Subscription:
        return _Subscription()

    monkeypatch.setattr(websocket_module.gossip_broker, "subscribe", _subscribe)

    ws = _gossip_ws(ip)
    ws.accept = _noop  # type: ignore[method-assign]
    ws.receive_text = _hang_forever  # type: ignore[method-assign]
    ws.send_text = _hang_forever  # type: ignore[method-assign]
    ws.close = _noop  # type: ignore[method-assign]

    try:
        await asyncio.wait_for(websocket_module.gossip_websocket(ws), timeout=5.0)
        assert websocket_module._gossip_ip_connections.get(ip, 0) == 0
        assert closed == [True]
    finally:
        websocket_module._gossip_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_gossip_websocket_hung_accept_still_releases_ip_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1158: a client that never completes the accept handshake must not strand the count."""
    monkeypatch.setattr(websocket_module, "_GOSSIP_WS_OP_TIMEOUT", 0.05)
    ip = "198.51.100.24"
    websocket_module._gossip_ip_connections.pop(ip, None)

    ws = _gossip_ws(ip)
    ws.accept = _hang_forever  # type: ignore[method-assign]
    ws.receive_text = _receive_disconnect  # type: ignore[method-assign]
    ws.send_json = _send_json_noop  # type: ignore[method-assign]
    ws.close = _noop  # type: ignore[method-assign]

    try:
        await asyncio.wait_for(websocket_module.gossip_websocket(ws), timeout=5.0)
        assert websocket_module._gossip_ip_connections.get(ip, 0) == 0
    finally:
        websocket_module._gossip_ip_connections.pop(ip, None)


# ---------------------------------------------------------------------------
# #1587: /subscribe/ws per-IP cap, bounded sends, lease revalidation
# ---------------------------------------------------------------------------


class _SubscribeWs:
    """Minimal WebSocket double for subscription_websocket unit tests."""

    def __init__(self, client_ip: str, handshake: dict | None = None) -> None:
        self.client = SimpleNamespace(host=client_ip)
        self.headers: dict = {}
        self.query_params: dict = {}
        self.accepted = False
        self.sent: list = []
        self.closed: list = []
        self._handshake_sent = False
        self._handshake = handshake or {
            "node_id": "node-1",
            "chain_id": "chain-a",
            "transport": "websocket",
            "api_key": "test-peer-key",
        }

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        if not self._handshake_sent:
            self._handshake_sent = True
            return json.dumps(self._handshake)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send_json(self, message: dict) -> None:
        self.sent.append(message)

    async def close(self, code: int | None = None, reason: str | None = None) -> None:
        self.closed.append(code)


class _FakeBlockBroker:
    async def subscribe(self, topic: str, max_queue_size: int = 100):
        class _Sub:
            def __aiter__(self):
                async def _gen():
                    await asyncio.Event().wait()
                    yield  # pragma: no cover

                return _gen()

            def close(self) -> None:
                return None

        return _Sub()


def _accept_fleet_peer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1702: /subscribe/ws now requires a peer key — accept the test key as a
    fleet (unbound) key so the lease/broker paths under test still run.
    #1994: the binding check classifies via rpc_fleet_key_accepted first."""
    monkeypatch.setattr(websocket_module, "rpc_peer_key_accepted", lambda key: key == "test-peer-key")
    monkeypatch.setattr(websocket_module, "rpc_fleet_key_accepted", lambda key: key == "test-peer-key")
    monkeypatch.setattr(websocket_module.peer_keys, "is_issued_key", lambda key: False)


@pytest.mark.asyncio
async def test_subscribe_ws_per_ip_cap_refuses_before_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1587: a source IP at its connection cap is refused before accept —
    no socket, no broker subscription."""
    monkeypatch.setattr(settings, "subscribe_ws_max_connections_per_ip", 0)
    ip = "198.51.100.30"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(ip)
    try:
        await websocket_module.subscription_websocket(ws)
        assert ws.accepted is False
        assert ws.closed == [1008]
        assert websocket_module._subscribe_ip_connections.get(ip, 0) == 0
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_subscribe_ws_lease_expiry_closes_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1587: the lease was only checked at handshake — the heartbeat now
    revalidates it, so a lapsed lease closes the block push."""
    _accept_fleet_peer_key(monkeypatch)
    monkeypatch.setattr(websocket_module, "_broker_for_chain", lambda chain_id: _FakeBlockBroker())
    calls = {"n": 0}

    async def _expiry(node_id: str, chain_id: str | None = None) -> float:
        calls["n"] += 1
        # First call is the handshake check (valid); heartbeat re-checks expire.
        return time.time() + 3600 if calls["n"] == 1 else 0.0

    monkeypatch.setattr(websocket_module.lease_tracker, "get_lease_expiry", _expiry)
    real_sleep = asyncio.sleep

    async def _fast_sleep(delay: float, *args: object, **kwargs: object) -> None:
        await real_sleep(min(delay, 0.02))

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    ip = "198.51.100.31"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(ip)
    try:
        await asyncio.wait_for(websocket_module.subscription_websocket(ws), timeout=10.0)
        assert ws.accepted is True
        assert 1008 in ws.closed
        assert websocket_module._subscribe_ip_connections.get(ip, 0) == 0
        assert ("node-1", "chain-a") not in websocket_module._active_subscribers
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)
        websocket_module._active_subscribers.pop(("node-1", "chain-a"), None)


# ---------------------------------------------------------------------------
# #1702: /subscribe/ws requires a peer key bound to the claimed node_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscribe_ws_rejects_missing_peer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1702: a valid node_id alone is not enough — the lease proves a lease
    exists, not that the caller may use it."""
    monkeypatch.setattr(websocket_module, "rpc_peer_key_accepted", lambda key: bool(key))
    lease_calls = {"n": 0}

    async def _expiry(node_id: str, chain_id: str | None = None) -> float:
        lease_calls["n"] += 1
        return time.time() + 3600

    monkeypatch.setattr(websocket_module.lease_tracker, "get_lease_expiry", _expiry)
    ip = "198.51.100.40"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(ip, handshake={"node_id": "node-1", "chain_id": "chain-a"})
    try:
        await websocket_module.subscription_websocket(ws)
        assert ws.accepted is True
        assert 1008 in ws.closed
        assert any("peer key" in str(m.get("error", "")) for m in ws.sent)
        # Rejected before the lease lookup — no oracle for valid node_ids.
        assert lease_calls["n"] == 0
        assert ("node-1", "chain-a") not in websocket_module._active_subscribers
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_subscribe_ws_rejects_invalid_peer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websocket_module, "rpc_peer_key_accepted", lambda key: False)
    ip = "198.51.100.41"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(ip)
    try:
        await websocket_module.subscription_websocket(ws)
        assert 1008 in ws.closed
        assert any("peer key" in str(m.get("error", "")) for m in ws.sent)
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_subscribe_ws_issued_key_bound_to_other_node_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1702: an issued join key may only subscribe for its own node_id —
    same binding the REST routes enforce."""
    monkeypatch.setattr(websocket_module, "rpc_peer_key_accepted", lambda key: key == "issued-key")
    monkeypatch.setattr(websocket_module.peer_keys, "is_issued_key", lambda key: key == "issued-key")
    monkeypatch.setattr(websocket_module.peer_keys, "peer_key_node_scope", lambda key: "node-9")
    ip = "198.51.100.42"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(
        ip,
        handshake={"node_id": "node-1", "chain_id": "chain-a", "api_key": "issued-key"},
    )
    try:
        await websocket_module.subscription_websocket(ws)
        assert 1008 in ws.closed
        assert any("bound to a different node_id" in str(m.get("error", "")) for m in ws.sent)
        assert ("node-1", "chain-a") not in websocket_module._active_subscribers
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)


@pytest.mark.asyncio
async def test_subscribe_ws_issued_key_bound_to_node_reaches_lease_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1702: a correctly-bound issued key passes auth and reaches the lease
    check — with an expired lease it gets the lease error, not an auth error."""
    monkeypatch.setattr(websocket_module, "rpc_peer_key_accepted", lambda key: key == "issued-key")
    monkeypatch.setattr(websocket_module.peer_keys, "is_issued_key", lambda key: key == "issued-key")
    monkeypatch.setattr(websocket_module.peer_keys, "peer_key_node_scope", lambda key: "node-1")

    async def _expiry(node_id: str, chain_id: str | None = None) -> float:
        return 0.0

    monkeypatch.setattr(websocket_module.lease_tracker, "get_lease_expiry", _expiry)
    ip = "198.51.100.43"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(
        ip,
        handshake={"node_id": "node-1", "chain_id": "chain-a", "api_key": "issued-key"},
    )
    try:
        await websocket_module.subscription_websocket(ws)
        assert 1008 in ws.closed
        assert any("lease" in str(m.get("error", "")).lower() for m in ws.sent)
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)
        websocket_module._active_subscribers.pop(("node-1", "chain-a"), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_handshake",
    [
        {"node_id": ["node-1"], "chain_id": "chain-a"},
        {"node_id": {"id": "node-1"}, "chain_id": "chain-a"},
        {"node_id": "node-1", "chain_id": ["chain-a"]},
        {"node_id": "node-1", "chain_id": {"id": "chain-a"}},
        {"node_id": "", "chain_id": "chain-a"},
        {"node_id": None, "chain_id": "chain-a"},
    ],
)
async def test_subscribe_ws_rejects_non_string_ids_without_teardown_typeerror(
    monkeypatch: pytest.MonkeyPatch, bad_handshake: dict
) -> None:
    """AUDIT-BN-SUBSCRIBE-WS-UNHASHABLE-FINALLY-1: node_id/chain_id are bound
    before auth and the finally looks them up in _active_subscribers — an
    unhashable or empty value must be rejected at the handshake, never
    reach the teardown dict lookup."""
    lease_calls = {"n": 0}

    async def _expiry(node_id, chain_id=None) -> float:
        lease_calls["n"] += 1
        return time.time() + 3600

    monkeypatch.setattr(websocket_module.lease_tracker, "get_lease_expiry", _expiry)
    ip = "198.51.100.50"
    websocket_module._subscribe_ip_connections.pop(ip, None)
    ws = _SubscribeWs(ip, handshake=bad_handshake)
    try:
        # Must return cleanly — before the fix the finally raised TypeError.
        await websocket_module.subscription_websocket(ws)
        assert ws.accepted is True
        assert 1008 in ws.closed
        assert any("string" in str(m.get("error", "")) or "required" in str(m.get("error", "")) for m in ws.sent)
        # Rejected before any auth/lease work.
        assert lease_calls["n"] == 0
        assert len(websocket_module._active_subscribers) == 0
    finally:
        websocket_module._subscribe_ip_connections.pop(ip, None)
        websocket_module._active_subscribers.clear()
