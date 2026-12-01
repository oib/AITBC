"""#3232: body-read errors must produce exactly one response body, non-object
JSON bodies must 400 (not 500), and HEAD must route like GET.

Respin design note: ``_read_json_body`` raises ``BodyRejected`` (a
BaseException) after sending the error itself, instead of returning a None
sentinel callers must check. The raise is what keeps the frozen bridge
surface safe: ``handle_bridge_estimate``/``handle_bridge_withdraw`` wrap the
read in broad ``except Exception`` cleanup that would swallow a normal
exception — and a None-check design would have required editing those frozen
files. The pins below cover the swallow hazard explicitly.
"""

import pytest
from fastapi.testclient import TestClient

from apps.exchange.simple_exchange.main import app


@pytest.fixture(autouse=True)
def _high_rate_limits(monkeypatch):
    # The per-IP buckets are process-global; keep this file's repeated
    # register/orders posts under the caps regardless of test order.
    monkeypatch.setenv("EXCHANGE_REGISTER_PER_MIN", "100000")
    monkeypatch.setenv("EXCHANGE_MUTATING_PER_MIN", "1000000")


@pytest.fixture()
def client():
    return TestClient(app)


class TestSingleErrorBody:
    def test_invalid_json_is_one_parseable_400(self, client):
        r = client.post(
            "/api/orders",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        # Was: send_error(400) then a second handler response — unparseable.
        assert "error" in r.json()

    def test_invalid_json_body_is_exactly_one_json_document(self, client):
        """The pre-fix response was two concatenated JSON objects; strict
        parse of the whole body must succeed and match the first error."""
        import json

        r = client.post(
            "/api/orders",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        payload = json.loads(r.content.decode())
        assert payload == {"error": "Invalid JSON body"}

    def test_missing_content_length_raises_after_411(self):
        """Unit pin: the reader sends the error itself and raises
        BodyRejected — the caller never continues with a body that was
        never read."""
        import io
        from unittest.mock import MagicMock

        from apps.exchange.simple_exchange.handlers.base import BaseHandler, BodyRejected

        stub = MagicMock()
        stub.headers = {}
        stub.rfile = io.BytesIO(b"")
        stub.send_error = MagicMock()
        stub._read_json_body = BaseHandler._read_json_body.__get__(stub, BaseHandler)
        with pytest.raises(BodyRejected):
            stub._read_json_body()
        stub.send_error.assert_called_once_with(411, "Content-Length required")

    def test_body_rejected_is_not_swallowed_by_except_exception(self):
        """The swallow hazard: BaseException pedigree means handler-level
        ``except Exception`` cleanup cannot catch it. (The end-to-end half
        of this proof targeted the frozen bridge handlers, which #3234
        retired in the same wave — no surviving handler wraps the read in
        ``except Exception``, so the pedigree assertion is the pin.)"""
        from apps.exchange.simple_exchange.handlers.base import BodyRejected

        assert not issubclass(BodyRejected, Exception)
        assert issubclass(BodyRejected, BaseException)


class TestNonObjectBody:
    @pytest.mark.parametrize("payload", [b"[1,2,3]", b'"text"', b"123", b"null", b"true"])
    def test_non_object_json_is_400_not_500(self, client, payload):
        r = client.post(
            "/api/exchange/nodes/register",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        assert r.json()["error"] == "JSON body must be an object"

    def test_non_object_on_orders_route_is_400(self, client):
        r = client.post(
            "/api/orders",
            content=b"[1,2,3]",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        assert r.json()["error"] == "JSON body must be an object"

    def test_empty_object_body_still_reaches_handler(self, client):
        # {} is a dict — the reader returns it; the handler owns the 400.
        r = client.post(
            "/api/exchange/nodes/register",
            content=b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        assert r.json()["error"] == "Missing request body"


class TestHeadRouting:
    def test_head_matches_get_status_and_has_no_body(self, client):
        # /health: public content-bearing GET route with no DB dependency. (The
        # original pin path /v1/bridge/status was retired by #3234 in the same wave.)
        get = client.get("/health")
        head = client.head("/health")
        assert get.status_code == 200
        assert head.status_code == get.status_code
        assert head.content == b""

    def test_head_unknown_path_is_404_not_405(self, client):
        assert client.head("/no-such-path").status_code == 404

    def test_head_health_probe(self, client):
        assert client.head("/health").status_code == 200
