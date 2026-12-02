"""#3846 pins — agent-coordinator messaging metrics reach /v1/metrics.

Pre-fix the metrics were registered but never emitted (``record_message_sent``
had no caller), and no prometheus scrape job existed — the series was dark
end-to-end. These pins cover the in-repo half:

* a successful ``POST /send`` increments ``messages_sent_total`` and the
  ``/v1/metrics`` exposition contains the sample (the scrape half is pinned
  in aitbc-ops ``tests/unit/test_agent_coordinator_scrape_job.py``).
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.monitoring.prometheus_metrics import metrics_registry  # noqa: E402
from agent_app.routers import messages as messages_router  # noqa: E402
from agent_app.routers import monitoring as monitoring_router  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    metrics_registry.reset_all()
    app = FastAPI()
    app.include_router(messages_router.router)
    app.include_router(monitoring_router.router, prefix="/v1")
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=False)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(monitoring_router, "authorize_any_principal", lambda *args: None)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    yield TestClient(app), storage, cm
    metrics_registry.reset_all()


def _send_payload() -> dict:
    return {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": {"text": "hello"},
        "message_type": "direct",
        "encrypt": False,
    }


def test_send_records_messages_sent_total(client):
    """Unfixed: record_message_sent has no caller — the counter stays empty."""
    c, _, _ = client
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200

    counter = metrics_registry.counters["messages_sent_total"]
    assert counter.get_value(message_type="direct", status="pending") == 1.0


def test_v1_metrics_exposes_messages_sent_total_after_send(client):
    """Unfixed: /v1/metrics emits HELP/TYPE but zero samples for the counter."""
    c, _, _ = client
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 200

    body = c.get("/v1/metrics").text
    assert "messages_sent_total" in body
    assert 'messages_sent_total{message_type="direct",status="pending"} 1.0' in body
    # Label-less histogram must render `name_count value` — `{_default}` is
    # invalid exposition and fails the entire prometheus scrape.
    assert "message_size_bytes_count 1" in body
    assert "{_default}" not in body


def test_label_less_histogram_renders_valid_exposition() -> None:
    """Direct pin on the renderer: no-label histogram → no braces."""
    from agent_app.routers.monitoring import _render_metric_samples

    lines = _render_metric_samples(
        "h",
        {"type": "histogram", "counts": {"_default": 2}, "sums": {"_default": 3.5}},
    )
    assert lines == ["h_count 2", "h_sum 3.5"]


def test_failed_send_records_nothing(client):
    """A send that can be neither delivered nor persisted must not count."""
    c, storage, cm = client
    storage.store_message = AsyncMock(return_value=False)
    cm.send_personal_message = AsyncMock(return_value=False)

    resp = c.post("/api/v1/agent/messages/send", json=_send_payload())
    assert resp.status_code == 503
    assert metrics_registry.counters["messages_sent_total"].get_all_values() == {}
