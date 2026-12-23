"""#5173-adjacent pins for #5172 — the trading offer client drops every live
message because the server always sends OfferNotification batches and the
client only parses single events.

Pin contract (post-fix): ``OfferSubscriptionClient._parse_message`` returns
``list[OfferEvent]`` — every event a raw WebSocket message carries. A batch
envelope (``events``/``batch_size``/``chain_id``/``timestamp``, the shape
``OfferNotification.to_dict`` produces — the ONLY shape the server sends)
unpacks to its events in order; a bare single event parses as a one-element
list (mixed-version tolerance); noise parses to an empty list.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from aitbc.trading.offer_types import SyncedOffer
from aitbc.trading.subscription_client import OfferSubscriptionClient
from aitbc.trading.subscription_types import OfferEvent, OfferNotification


def _offer(offer_id: str = "offer_001", price: float = 2.5) -> SyncedOffer:
    return SyncedOffer(
        offer_id=offer_id,
        chain_id="ait-hub",
        provider="provider-1",
        service_type="gpu_market",
        price=price,
        quantity=1,
        status="available",
        attributes={"region": "us-east", "gpu_model": "A100"},
    )


def _event(offer_id: str = "offer_001", event_type: str = "created", price: float = 2.5) -> OfferEvent:
    return OfferEvent(
        event_type=event_type,
        offer_id=offer_id,
        chain_id="ait-hub",
        offer=_offer(offer_id, price) if event_type != "deleted" else None,
        source="trading-service",
    )


def _server_wire_message(events: list[OfferEvent]) -> str:
    """The server's real output: what ``_notify`` puts on the wire.

    The server serializes exactly ``notification.to_dict()`` as JSON —
    this helper builds the notification through the same shared type the
    server's notification service uses, so the client is pinned against
    the real wire shape rather than a hand-written imitation.
    """
    notification = OfferNotification.build(events, chain_id="ait-hub")
    return json.dumps(notification.to_dict())


class TestBatchParsing:
    def test_p1_real_server_message_yields_its_event(self) -> None:
        """The auditor's exact repro: a real server batch with 1 event must
        produce that event — pre-fix the client drops it silently."""
        client = OfferSubscriptionClient()
        events = client._parse_message(_server_wire_message([_event()]))
        assert isinstance(events, list), "batch must parse to a list of events"
        assert len(events) == 1
        assert events[0].event_type == "created"
        assert events[0].offer_id == "offer_001"
        assert events[0].offer is not None

    def test_p2_multi_event_batch_preserves_order_and_content(self) -> None:
        """Contract test: server-built batch with three events round-trips
        through the wire shape into the client intact and in order."""
        client = OfferSubscriptionClient()
        batch = [
            _event("o1", "created", 1.5),
            _event("o2", "updated", 3.0),
            _event("o3", "deleted"),
        ]
        events = client._parse_message(_server_wire_message(batch))
        assert isinstance(events, list)
        assert [e.offer_id for e in events] == ["o1", "o2", "o3"]
        assert [e.event_type for e in events] == ["created", "updated", "deleted"]
        assert events[0].offer is not None and float(events[0].offer.price) == pytest.approx(1.5)
        assert events[1].offer is not None and float(events[1].offer.price) == pytest.approx(3.0)
        assert events[2].offer is None

    def test_p3_iter_ws_messages_streams_batch_events(self) -> None:
        """The real consume path: a websocket yielding one batch message
        streams each event — pre-fix the generator yields nothing."""

        class FakeWS:
            def __init__(self, messages: list[str]) -> None:
                self._messages = messages

            def __aiter__(self):
                async def gen():
                    for m in self._messages:
                        yield m

                return gen()

            async def send(self, data: str) -> None:
                pass

        async def run() -> list[OfferEvent]:
            client = OfferSubscriptionClient()
            ws = FakeWS([_server_wire_message([_event("o1"), _event("o2")])])
            return [e async for e in client._iter_ws_messages(ws)]

        events = asyncio.run(run())
        assert [e.offer_id for e in events] == ["o1", "o2"]

    def test_p4_single_event_still_parses(self) -> None:
        """Control: a bare single-event message (mixed-version tolerance)
        keeps parsing as a one-element list."""
        client = OfferSubscriptionClient()
        msg = json.dumps(
            {
                "event_type": "created",
                "offer_id": "o1",
                "chain_id": "ait-hub",
                "offer": _offer("o1").to_dict(),
            }
        )
        events = client._parse_message(msg)
        if isinstance(events, list):
            assert len(events) == 1
            assert events[0].event_type == "created"
        else:
            # pre-fix shape: a single OfferEvent — the control holds either way
            assert events is not None and events.event_type == "created"

    def test_p5_malformed_entries_do_not_sink_good_events(self) -> None:
        """A batch whose entries include non-dict noise still yields the
        well-formed events — one bad entry must not silent-drop the batch."""
        client = OfferSubscriptionClient()
        good = _event("o1").to_dict()
        wire = json.dumps(
            {
                "events": [42, good, "noise", None],
                "chain_id": "ait-hub",
                "batch_size": 4,
                "timestamp": "2026-12-21T00:00:00+00:00",
            }
        )
        events = client._parse_message(wire)
        assert isinstance(events, list)
        assert [e.offer_id for e in events] == ["o1"]

    def test_p6_events_key_must_be_a_list(self) -> None:
        """A dict carrying a non-list ``events`` value is not a batch —
        parses to nothing rather than raising or hallucinating events."""
        client = OfferSubscriptionClient()
        for bad in ('{"events": 42}', '{"events": "x"}', '{"events": {"a": 1}}'):
            events = client._parse_message(bad)
            assert not events, f"non-list events key must yield nothing: {bad}"

    def test_p7_noise_messages_yield_nothing(self) -> None:
        """Control: keepalive pings, non-JSON garbage, non-dict JSON — no
        events, no raise."""
        client = OfferSubscriptionClient()
        for noise in ('{"type": "ping"}', "not json", json.dumps([1, 2, 3]), json.dumps({"offer_id": "o1"})):
            events = client._parse_message(noise)
            assert not events, f"noise must yield nothing: {noise!r}"


class TestNotificationRoundTrip:
    def test_p8_offer_notification_from_dict_round_trip(self) -> None:
        """The shared type must deserialize what it serializes — the client
        and server literally agree on one message format."""
        batch = [_event("o1", "created", 1.5), _event("o2", "deleted")]
        wire = OfferNotification.build(batch, chain_id="ait-hub").to_dict()
        parsed = OfferNotification.from_dict(wire)
        assert parsed.batch_size == 2
        assert parsed.chain_id == "ait-hub"
        assert [e.offer_id for e in parsed.events] == ["o1", "o2"]
        assert parsed.timestamp != ""
