"""Pins for AUDIT-LIB-PROMETHEUS-MIDDLEWARE-ENDPOINT-LABEL-…-1 (#3089).

``PrometheusMetricsMiddleware`` labelled every series with the raw
request path — ``route_path`` was never set — so ids in URLs and any
unauthenticated 404 path grew ``endpoint`` label cardinality without
bound. The label is now the matched route template (FastAPI exposes it
as ``scope["route"].path``), with unrouted requests collapsed to
``"unmatched"``.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.middleware.prometheus_metrics import (
    ERROR_COUNT,
    REQUEST_COUNT,
    REQUEST_LATENCY,
    PrometheusMetricsMiddleware,
)


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}")
    def get_item(item_id: str) -> dict:
        return {"id": item_id}

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    app.add_middleware(PrometheusMetricsMiddleware)
    return app


def _endpoint_labels(metric) -> set[str]:
    """All ``endpoint`` label values currently exported by ``metric``."""
    values: set[str] = set()
    for family in metric.collect():
        for sample in family.samples:
            endpoint = sample.labels.get("endpoint")
            if endpoint is not None:
                values.add(endpoint)
    return values


@pytest.fixture
def client():
    return TestClient(_app())


@pytest.mark.unit
def test_parameterised_route_labels_template_not_id(client):
    client.get("/items/abc-123")
    client.get("/items/def-456")

    endpoints = _endpoint_labels(REQUEST_COUNT)
    assert "/items/{item_id}" in endpoints
    assert "/items/abc-123" not in endpoints
    assert "/items/def-456" not in endpoints


@pytest.mark.unit
def test_static_route_labels_its_path(client):
    client.get("/health")
    assert "/health" in _endpoint_labels(REQUEST_COUNT)


@pytest.mark.unit
def test_unmatched_404_collapses_to_single_series(client):
    client.get("/definitely-not-a-route/" + "x" * 30)
    client.get("/another-missing-path")

    endpoints = _endpoint_labels(REQUEST_COUNT)
    assert "unmatched" in endpoints
    # no raw 404 path may appear — that is the unauthenticated cardinality hole
    assert all(not e.startswith("/definitely") and not e.startswith("/another") for e in endpoints)
    # and the 404s were counted under the collapsed label
    errors = _endpoint_labels(ERROR_COUNT)
    assert "unmatched" in errors


@pytest.mark.unit
def test_latency_histogram_uses_same_bounded_label(client):
    client.get("/items/xyz-789")
    endpoints = _endpoint_labels(REQUEST_LATENCY)
    assert "/items/{item_id}" in endpoints
    assert "/items/xyz-789" not in endpoints
