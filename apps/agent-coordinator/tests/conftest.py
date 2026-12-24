"""Shared fixtures for the coin-request policy tests (V23-62).

The coin-request path is the one path in the tree that moves money without a signature from the payer,
so its tests need two things held constant: a signer that cannot actually emit a transaction,
and a database that is not the deployed one.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

# This suite must collect standalone (`pytest tests` from the app dir) as well
# as under the repo-root run. Root pyproject.toml puts every app's src dir on
# pythonpath, but a path argument under apps/agent-coordinator selects *this*
# pyproject as the configfile, so the root list never applies. Insert the two
# src dirs the suite imports — same pattern as tests/conftest.py:
#   agent_app        <- ../src
#   coordinator_api  <- ../../coordinator-api/src
# test_follower_api_key_scope.test_the_environment_is_read_even_where_coordinator_api_imports
# asserts coordinator_api is importable: without this the suite fails the
# find_spec precondition rather than exercising the call-time env read.
_APP_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _APP_SRC not in sys.path:
    sys.path.insert(0, _APP_SRC)
_COORD_API_SRC = str(Path(__file__).resolve().parent.parent.parent / "coordinator-api" / "src")
if _COORD_API_SRC not in sys.path:
    sys.path.insert(0, _COORD_API_SRC)

os.environ.setdefault("SECRET_KEY", "test-secret-key")
# `agent_app.routers` below builds a JWTHandler at import; its secret resolution
# raises on hosts whose env files flag production (`NODE_ENV=production` in
# /etc/aitbc/blockchain.env) without a JWT_SECRET in the process env.
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)
# api_key manager FileLocks <storage>.lock at import; /var/lib/aitbc is
# root-only on hosts where the suite runs without the aitbc user.
import tempfile

os.environ.setdefault("API_KEY_STORAGE_PATH", os.path.join(tempfile.mkdtemp(prefix="test-apikeys-"), "api_keys.json"))
os.environ.setdefault("AGENT_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="test-agentdb-"), "agent.db"))
os.environ.setdefault("AITBC_DATA_DIR", tempfile.mkdtemp(prefix="test-datadir-"))
# #1523: agent endpoints now pass the fleet SSRF guard — test fixtures use
# loopback/unresolvable agent URLs, allowlisted via the operator escape.
# #4072: set per-test by the _ssrf_test_allowlist fixture below — a
# process-global env var here leaked into every suite collected after this
# one in the same pytest process.

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.db import agent_db  # noqa: E402
from aitbc.models import CoinRequest, CoinRequestStatus  # noqa: E402
from aitbc import rate_limiting  # noqa: E402
from agent_app.routers import coin_requests  # noqa: E402

from aitbc.utils.units import ait_to_units

API_KEY = "test-coordinator-api-key"
TREASURY_BALANCE = ait_to_units(1_000_000_000)
TX_HASH = "0x" + "cd" * 32

# Under the hub's automatic ceiling (100 AIT), so the coin-request policy approves it unattended.
PAYOUT = 1_000_000


class FakeTransactionService:
    """Stands in for the real signer so no test can emit a transaction."""

    instances: list[FakeTransactionService] = []

    def __init__(self) -> None:
        self.genesis_private_key = "0x" + "11" * 32
        self.genesis_address = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"
        self.rpc_url = "http://localhost:8202"
        self.signed: list[dict] = []
        FakeTransactionService.instances.append(self)

    def get_balance(self, _address: str) -> int:
        return TREASURY_BALANCE

    def generate_signed_transaction(self, to_address: str, amount: int, fee: int) -> dict:
        payload = {"to": to_address, "amount": amount, "fee": fee}
        self.signed.append(payload)
        return payload


class _FakeGetResponse:
    """Minimal requests.Response stand-in for the #3400 direct tx lookup."""

    def __init__(self, status_code: int = 404, record: dict | None = None) -> None:
        self.status_code = status_code
        self._record = record or {}

    def json(self):  # noqa: ANN201
        return self._record


class _FakeSession:
    """GET surface for AITBCHTTPClient.session — every lookup 404s by default;
    tests that need a hit override ``get``.

    #5106: the execute-replay probe asks the node for the row's stored hash
    by hash. In conftest-world ``TX_HASH`` is the one payment that ever
    happened — every successful fake POST admits exactly it — so the by-hash
    probe must find it (a real node that admitted a tx still has it). Any
    other hash 404s, which is what lets the dead-hash pins prove absence.
    """

    def get(self, _url: str, timeout: float | None = None, **_kwargs):  # noqa: ANN202
        tx_hash = _url.rsplit("/", 1)[-1]
        if tx_hash == TX_HASH:
            return _FakeGetResponse(200, {"tx_hash": TX_HASH, "status": "confirmed"})
        return _FakeGetResponse()


class FakeHttpClient:
    def __init__(self, *_args, **_kwargs) -> None:
        self.session = _FakeSession()

    def _build_url(self, endpoint: str) -> str:
        return endpoint

    def post(self, _path: str, json: dict) -> dict:  # noqa: A002
        return {"transaction_hash": TX_HASH}


def signed_transactions() -> list[dict]:
    """Every transaction any service instance signed during this test."""
    return [tx for service in FakeTransactionService.instances for tx in service.signed]


def stored_request(request_id: str) -> CoinRequest | None:
    """Read a request back out of the test database, detached from its session."""
    with agent_db.get_db_session() as session:
        found = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        if found is not None:
            session.expunge(found)
        return found


def store_request(session, spec: dict, status: CoinRequestStatus, sender: str = "agent-under-test") -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        CoinRequest(
            id=spec["id"],
            sender=sender,
            recipient=spec["wallet_address"],
            amount=spec["amount"],
            wallet_address=spec["wallet_address"],
            status=status,
            approval_mode="manual",
            approved_by="cli" if status is CoinRequestStatus.APPROVED else None,
            created_at=now,
            expires_at=now + timedelta(days=1),
        )
    )


def record_claiming_coin_request(
    sender: str, amount: int, wallet_address: str, *, first_grant: bool = False
) -> tuple[str | None, bool]:
    """Claim a coin-request row through the LIVE claim path (#3415).

    Returns the retired ``_record_claiming_coin_request`` contract —
    ``(request_id, already_granted)`` — mapped from
    ``_budgeted_claim_coin_request``, which is what production actually
    calls: ``claimed`` → ``(id, False)``, ``prior_grant`` → ``(None, True)``,
    and ``budget``/``unavailable`` → ``(None, False)`` (the old "ledger
    unwritable, do not pay" answer).
    """
    from agent_app.websocket import agent_stream

    rid, outcome, _reason = agent_stream._budgeted_claim_coin_request(sender, amount, wallet_address, first_grant=first_grant)
    if outcome == "prior_grant":
        return None, True
    if outcome == "claimed":
        return rid, False
    return None, False


@pytest.fixture(autouse=True)
def _ssrf_test_allowlist(monkeypatch):
    """Scope the #1523 SSRF test allowlist to this suite's tests.

    ``url_safety`` reads the env var per call, so a function-scoped
    monkeypatch covers every request this suite makes while leaving the
    variable untouched for unrelated suites in a combined run (#4072).
    """
    if "AITBC_OUTBOUND_URL_ALLOWED_TARGETS" not in os.environ:
        monkeypatch.setenv(
            "AITBC_OUTBOUND_URL_ALLOWED_TARGETS",
            "localhost,localhost:8001,agent-1:9000,127.0.0.1",
        )


@pytest.fixture(autouse=True)
def _rate_limiting_off(monkeypatch):
    """Disable the shared rate-limit middleware for this suite — and only for it.

    Several suites POST in tight loops that would trip the 120/min bucket.
    This used to be ``os.environ["AITBC_ENABLE_RATE_LIMITING"] = "false"`` at
    module import time, which leaked the flag into every suite collected
    afterwards in the same pytest process and silently disabled rate limiting
    for the trading/pool-hub 429 pins (#1657). ``monkeypatch`` restores the
    previous value after each test. Suites that need limiting ON (e.g.
    test_coin_request_rate_limit) set it back with their own monkeypatch.
    """
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture(autouse=True)
def _signature_mode_advisory(monkeypatch):
    """Pin AGENT_MSG_SIGNATURE_MODE=advisory for the suite.

    #1846 flipped the in-code default to ``enforce``; most of this suite was
    written against the old ``advisory`` default (signed-envelope and
    scope-mismatch checks logged but allowed). Tests that exercise a specific
    mode set it themselves — this fixture only restores the ambient default
    the suite was authored under. The enforce-default itself is pinned in
    test_agent_coordinator_auth_floor_1846.py.
    """
    from agent_app.config import settings

    monkeypatch.setattr(settings, "agent_msg_signature_mode", "advisory")


class _AllBoundWallets:
    """#3401 test stub: answers ``True`` for ``wallet in bound`` on any item.

    ``wallet_binding_block_reason`` asks ``canonical_address(wallet) in bound``;
    this container makes every wallet bound so suites written before the
    registered-agent binding keep exercising their own subject. The #3401 pin
    file overrides ``_registered_identity_wallets`` per-test.
    """

    def __contains__(self, item: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def _coin_wallet_binding_stub(monkeypatch):
    """#3401: stub the registered-agent wallet binding open suite-wide.

    Auto-approval now requires ``wallet_address`` to match a registered
    agent's proven ``identity_address``; most coin suites predate the binding
    and exercise unrelated paths (expiry, idempotency, execute claiming).
    The #3401 pin file installs real registries per-test.
    """
    from agent_app.services import coin_request_policy

    monkeypatch.setattr(coin_request_policy, "_registered_identity_wallets", lambda: _AllBoundWallets())


@pytest.fixture
def coin_request_env(monkeypatch, tmp_path):
    """A hub with a real (empty) database, a fake signer and a known API key."""
    FakeTransactionService.instances.clear()
    monkeypatch.setenv("COORDINATOR_API_KEY", API_KEY)
    # #1855: coin-request/workflow routes trust only FOLLOWER_API_KEY by
    # default — the fixture's API_KEY now rides the dedicated follower key.
    monkeypatch.setenv("FOLLOWER_API_KEY", API_KEY)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("AITBC_ALLOW_LEGACY_SHARED_KEYS", raising=False)
    monkeypatch.delenv("COIN_REQUEST_AUTO_APPROVE_MAX", raising=False)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", FakeHttpClient, raising=False)

    # The engine is a module global cached on first use, so pointing AGENT_DB_PATH at a
    # fresh file is not enough on its own.
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coin_requests.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    # Rate-limit buckets are module-global for the whole pytest process — a test
    # file that approaches a route's cap would otherwise leave 429s for the next
    # one that shares the TestClient source IP.
    for limiter in rate_limiting._rate_limiters.values():
        limiter._requests.clear()

    yield

    agent_db._engine = None
    agent_db._SessionLocal = None


@pytest.fixture
def bare_client(coin_request_env):
    """A hub whose database has no requests in it at all."""
    app = FastAPI()
    app.include_router(coin_requests.router)
    return TestClient(app)
