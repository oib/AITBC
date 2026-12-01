"""#3452: observability request metrics must use bounded route-template labels.

``ObservabilityASGIMiddleware`` labelled ``http_requests_total`` /
``http_request_duration_seconds`` (and the ``error_counts`` summary) with
the raw URL path. Anonymous GETs to random paths — and ordinary
per-agent/per-message URLs — each minted a new series, and the in-process
registry never evicts, growing the coordinator toward its MemoryMax
OOM-kill. The label is now the matched route template
(``scope["route"].path``), unrouted requests collapse to ``"unmatched"`` —
the same fix #3089 applied to the library middleware.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.middleware import ObservabilityASGIMiddleware  # noqa: E402
from agent_app.monitoring.prometheus_metrics import performance_monitor  # noqa: E402


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}")
    def get_item(item_id: str) -> dict:
        return {"id": item_id}

    app.add_middleware(ObservabilityASGIMiddleware)
    return app


def _request_keys() -> list[str]:
    counter = performance_monitor.registry.counters["http_requests_total"]
    with counter.lock:
        return list(counter.values.keys())


def _endpoints() -> set[str]:
    endpoints = set()
    for key in _request_keys():
        for part in key.split(","):
            if part.startswith('endpoint="'):
                endpoints.add(part[len('endpoint="') : -1])
    return endpoints


@pytest.fixture
def client():
    performance_monitor.registry.reset_all()
    performance_monitor.error_counts.clear()
    yield TestClient(_app())
    performance_monitor.registry.reset_all()
    performance_monitor.error_counts.clear()


def test_parameterised_route_labels_template_not_id(client):
    client.get("/items/abc-123")
    client.get("/items/def-456")

    endpoints = _endpoints()
    assert "/items/{item_id}" in endpoints
    assert "/items/abc-123" not in endpoints
    assert "/items/def-456" not in endpoints


def test_unmatched_paths_collapse_to_single_series(client):
    for i in range(25):
        client.get(f"/random-anon-path-{i}-" + "x" * 40)

    endpoints = _endpoints()
    assert "unmatched" in endpoints
    # the cardinality hole: no raw 404 path may appear as a label
    assert all(not e.startswith("/random-anon-path") for e in endpoints)
    # and every one of the 25 requests landed on the one collapsed series
    unmatched_keys = [k for k in _request_keys() if 'endpoint="unmatched"' in k and 'status="404"' in k]
    assert len(unmatched_keys) == 1
    assert (
        performance_monitor.registry.counters["http_requests_total"].get_value(
            method="GET", endpoint="unmatched", status="404"
        )
        == 25
    )


def test_error_counts_keyed_by_bounded_label(client):
    client.get("/items/err-1")  # 200 — not an error
    client.get("/missing-" + "y" * 30)  # 404

    assert performance_monitor.error_counts.get("GET_unmatched") == 1
    assert not any("missing-" in k for k in performance_monitor.error_counts)


def test_histogram_uses_same_bounded_label(client):
    client.get("/items/xyz-789")
    histogram = performance_monitor.registry.histograms["http_request_duration_seconds"]
    with histogram.lock:
        keys = list(histogram.counts.keys())
    assert any('endpoint="/items/{item_id}"' in k for k in keys)
    assert not any("xyz-789" in k for k in keys)
