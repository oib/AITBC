"""#3891 MEM-RATELIMIT-CARD-1: rate_limit_hits_total must label the route template.

The 429 handler labelled ``endpoint`` with ``request.url.path`` — the raw URL.
Every rate-limited hit on an ID-bearing path (``/v1/jobs/<id>``,
``/v1/trading/agents/<uuid>``, tx-hash paths) minted a permanent series on the
dedicated ``rate_limit_registry``, which never evicts: unbounded registry
growth and a cardinality bomb on ``/rate-limit-metrics``. The label is now the
matched route template (``scope["route"].path``), with ``state.route_path``
honoured and ``"unmatched"`` as the fallback — the same convention #3089 gave
``PrometheusMetricsMiddleware``.
"""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi", reason="coordinator-api deps not installed")
pytest.importorskip("slowapi", reason="slowapi not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from limits import parse  # noqa: E402
from slowapi.errors import RateLimitExceeded  # noqa: E402
from slowapi.wrappers import Limit  # noqa: E402

from coordinator_api.main import _register_rate_limit_metrics  # noqa: E402


def _limit() -> Limit:
    return Limit(
        parse("1/minute"),
        key_func=lambda request: "test",
        scope=None,
        per_method=False,
        methods=None,
        error_message=None,
        exempt_when=None,
        cost=1,
        override_defaults=False,
    )


def _app() -> FastAPI:
    app = FastAPI()
    _register_rate_limit_metrics(app)

    @app.get("/v1/widgets/{widget_id}")
    async def widget(widget_id: str) -> dict:
        raise RateLimitExceeded(_limit())

    @app.get("/v1/static-hit")
    async def static_hit() -> dict:
        raise RateLimitExceeded(_limit())

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app(), raise_server_exceptions=False)


def _series_body(client: TestClient) -> str:
    response = client.get("/rate-limit-metrics")
    assert response.status_code == 200
    return response.text


def test_parameterised_route_labels_template_not_id(client: TestClient) -> None:
    """Two different ids on one route must share a single endpoint series."""
    assert client.get("/v1/widgets/aaa-111").status_code == 429
    assert client.get("/v1/widgets/bbb-222").status_code == 429

    body = _series_body(client)
    assert 'endpoint="/v1/widgets/{widget_id}"' in body
    assert "aaa-111" not in body
    assert "bbb-222" not in body


def test_static_route_labels_its_template(client: TestClient) -> None:
    assert client.get("/v1/static-hit").status_code == 429
    body = _series_body(client)
    assert 'endpoint="/v1/static-hit"' in body
