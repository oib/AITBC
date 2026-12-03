"""#3904 pins — agent-coordinator metrics/stream residuals.

* ``messages_sent_total{message_type}`` must not take the free-form
  request string — unknown values bucket to ``"other"`` so an authed
  caller cannot mint one uncapped-registry series per invented string.
* ``topic_subscriptions`` must drop a topic key once its last subscriber
  leaves (unsubscribe and disconnect paths).
* The ``receive_json`` frame-size bound is documented at the call site
  (uvicorn ``ws_max_size`` from #3903).
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

import pytest  # noqa: E402

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.monitoring.prometheus_metrics import (  # noqa: E402
    metrics_registry,
    performance_monitor,
)
from agent_app.websocket.agent_stream import ConnectionManager  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_registry():
    metrics_registry.reset_all()
    yield
    metrics_registry.reset_all()


class TestMessageTypeLabelBound:
    def _sent_counter(self):
        return metrics_registry.counter("messages_sent_total", "Total messages sent", ["message_type", "status"])

    def test_known_type_passes_through(self):
        performance_monitor.record_message_sent("direct", "delivered", 10)
        assert self._sent_counter().get_value(message_type="direct", status="delivered") == 1.0

    def test_unknown_type_buckets_to_other(self):
        performance_monitor.record_message_sent("totally-invented-xyz", "delivered", 10)
        counter = self._sent_counter()
        assert counter.get_value(message_type="other", status="delivered") == 1.0
        assert counter.get_value(message_type="totally-invented-xyz", status="delivered") == 0.0

    def test_distinct_junk_types_share_one_series(self):
        # The whole point: N invented strings → exactly one "other" series.
        for junk in ("junk-a", "junk-b", "junk-c"):
            performance_monitor.record_message_sent(junk, "pending", 5)
        values = self._sent_counter().get_all_values()
        assert len(values) == 1
        assert list(values.values()) == [3.0]


class TestTopicSubscriptionEviction:
    def _subscribe(self, cm: ConnectionManager, agent_id: str, topic: str) -> None:
        key = (agent_id, "s1")
        if key not in cm.active_connections:
            cm.active_connections[key] = MagicMock()
        cm.subscribe(agent_id, topic, stream="s1")

    def test_unsubscribe_last_subscriber_drops_topic_key(self):
        cm = ConnectionManager()
        self._subscribe(cm, "agent-1", "prices")
        assert "prices" in cm.topic_subscriptions
        cm.unsubscribe("agent-1", "prices", stream="s1")
        assert "prices" not in cm.topic_subscriptions

    def test_unsubscribe_keeps_topic_while_subscribers_remain(self):
        cm = ConnectionManager()
        self._subscribe(cm, "agent-1", "prices")
        self._subscribe(cm, "agent-2", "prices")
        cm.unsubscribe("agent-1", "prices", stream="s1")
        assert "prices" in cm.topic_subscriptions
        assert ("agent-2", "s1") in cm.topic_subscriptions["prices"]

    def test_disconnect_drops_empty_topic_keys(self):
        import asyncio

        cm = ConnectionManager()
        ws = AsyncMock()
        cm.active_connections[("agent-1", "s1")] = ws
        cm.subscribe("agent-1", "prices", stream="s1")
        cm.subscribe("agent-1", "alerts", stream="s1")
        assert set(cm.topic_subscriptions) == {"prices", "alerts"}
        asyncio.run(cm.disconnect("agent-1", stream="s1", websocket=ws))
        assert cm.topic_subscriptions == {}
        assert cm.agent_topics == {}

    def test_disconnect_keeps_shared_topic_key(self):
        import asyncio

        cm = ConnectionManager()
        ws1, ws2 = AsyncMock(), AsyncMock()
        cm.active_connections[("agent-1", "s1")] = ws1
        cm.active_connections[("agent-2", "s1")] = ws2
        cm.subscribe("agent-1", "prices", stream="s1")
        cm.subscribe("agent-2", "prices", stream="s1")
        asyncio.run(cm.disconnect("agent-1", stream="s1", websocket=ws1))
        assert "prices" in cm.topic_subscriptions
        assert ("agent-2", "s1") in cm.topic_subscriptions["prices"]
