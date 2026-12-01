"""#1678: exchange mutating routes outside the signed-order paths are bounded.

Only the signed-order cancel path remains of the originally-audited
surface — the marketplace, bridge and wallet-connect mutations were removed
in #3234 (dead, unrouted-by-nginx handlers). This pin still drives the real
cancel handler with a tiny per-minute budget and asserts the 429 fires
before the expensive verify runs.
"""

from unittest.mock import MagicMock

import pytest

from apps.exchange.simple_exchange.handlers import base as base_mod
from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin


@pytest.fixture(autouse=True)
def _reset_buckets(monkeypatch):
    monkeypatch.setenv("EXCHANGE_MUTATING_PER_MIN", "2")
    monkeypatch.setenv("EXCHANGE_MAX_ORDERS_PER_MIN", "2")
    # test_http_contract's module fixture leaves this "0" in os.environ —
    # the cancel route 404s before reaching the limiter without it.
    monkeypatch.setenv("EXCHANGE_REQUIRE_SIGNED_ORDERS", "1")
    with base_mod._RATE_LOCK:
        base_mod._RATE_BUCKETS.clear()


def _handler() -> MagicMock:
    """Plain mock handler — module-level helpers read attrs via getattr."""
    h = MagicMock()
    h._client_ip = MagicMock(return_value="198.51.100.7")
    h.request = None
    h.send_json_response = MagicMock()
    h.send_error = MagicMock()
    return h


def _statuses(handler) -> list:
    return [c.kwargs.get("status") for c in handler.send_json_response.call_args_list]


def test_cancel_order_ip_bucket_fires_before_verify() -> None:
    """Signed cancel: the per-IP bucket runs before the body is read — the
    expensive secp256k1 verify never sees a flooded request."""
    h = _handler()
    h._read_json_body = MagicMock(return_value={"envelope": {}, "signature": "0x"})
    h._verify_signed_body = MagicMock(return_value=None)  # verify "fails" cleanly
    bound = ExchangeMixin.handle_cancel_order.__get__(h, ExchangeMixin)

    bound("1")
    bound("1")
    bound("1")

    assert _statuses(h)[-1] == 429
    # _read_json_body only ran for the two requests inside the budget.
    assert h._read_json_body.call_count == 2
