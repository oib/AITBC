"""Phase-0 pin for MARKET-AUTH-MISSING-1 (#813).

The market service's mutating routes answer without credentials. Only
``require_market_api_key`` is wired (job access + parameters/apply);
everything else — release/refund, book, cancel, match, offer/job creation,
rental-token upsert, /v1/transactions — is open, and the service holds
BLOCKCHAIN_RPC_API_KEY, so it is an unauthenticated proxy into the gated
escrow-settle endpoints.

Desired behaviour (pinned here): every mutating route answers 401/403 to a
request without credentials. All cases FAIL on current main — the routes
answer — that is the bug demonstration.
"""

from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from market_service.main import app


@pytest.fixture(scope="module")
def client():
    # Arm the authenticators the way production runs it (MARKET_API_KEY set);
    # without a key configured the dependency refuses 501 rather than 401.
    # #1893: require_market_api_key is now a function accepting either tier;
    # configure both underlying authenticators.
    from market_service import main as market_main

    market_main._market_user_key_auth.auth_enabled = True
    market_main._market_user_key_auth.expected_key = "test-market-key"
    market_main._market_operator_key_auth.auth_enabled = True
    market_main._market_operator_key_auth.expected_key = "test-operator-key"
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


MUTATING_ROUTES = [
    ("POST", "/v1/market/jobs/job-x/release", {"tx_hash": "0xdeadbeef"}),
    ("POST", "/v1/market/jobs/job-x/refund", {}),
    ("POST", "/v1/market/jobs/job-x/cancel", {}),
    ("POST", "/v1/market/offers/offer-x/book", {}),
    ("POST", "/v1/market/offers/offer-x/cancel", {}),
    ("POST", "/v1/market/offers", {"provider": "0xabc", "price": "1"}),
    ("POST", "/v1/market/bids/bid-x/complete", {"tx_hash": "0xdead"}),
    ("POST", "/v1/market/bids/bid-x/escrow/retry", {}),
    ("POST", "/v1/market/match", {}),
    ("POST", "/v1/market/jobs", {"state": "FAILED"}),
    ("POST", "/v1/market/jobs/job-x/pin-confirm", {"size": 1}),
    ("POST", "/v1/market/ipfs/rental-token", {"access_key": "k", "access_secret": "s"}),
    ("POST", "/v1/transactions", {}),
]


@pytest.mark.parametrize("method,path,body", MUTATING_ROUTES)
def test_mutating_route_requires_credentials(client, method, path, body):
    resp = client.request(method, path, json=body)
    assert resp.status_code in (401, 403), f"{method} {path} answered {resp.status_code} without credentials"
