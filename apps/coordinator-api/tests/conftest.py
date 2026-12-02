"""Shared fixtures for coordinator-api integration tests."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from collections.abc import Generator

import pytest
from sqlalchemy import Engine, create_engine, event
from sqlmodel import Session, SQLModel

# Point the app at a throwaway DB and disable auth middleware before importing main.
# The path is per-process: a fixed /tmp name made two pytest processes on one
# host open the same file and die on "database is locked".
os.environ.setdefault(
    "URL",
    f"sqlite:///{tempfile.mkdtemp(prefix='aitbc-coordinator-test-')}/coordinator.db",
)
os.environ.setdefault("JWT_SECRET", "test-secret-for-coordinator-tests" * 2)
os.environ.setdefault("TEST_MODE", "true")

os.environ.setdefault("EXPLORER_API_URL", "http://127.0.0.1:8100/health")
os.environ.setdefault("MARKET_STATS_URL", "http://127.0.0.1:8102/health")
os.environ.setdefault("ECON_STATS_URL", "http://127.0.0.1:8104/health")
os.environ.setdefault("MARKET_HEALTH_URL", "http://127.0.0.1:8102/health")
os.environ.setdefault("MARKET_HEALTH_URL_ALT", "http://127.0.0.1:8104/health")
os.environ.setdefault("BLOCKCHAIN_RPC_URL", "http://127.0.0.1:8202")
os.environ.setdefault("COORDINATOR_HEALTH_URL", "http://127.0.0.1:8203/health")
# The suite runs as a configured service: chain-id resolution fails loudly
# without one since #307, so tests pin an explicit test id up front.
os.environ.setdefault("CHAIN_ID", "ait-testchain")
# File-backed challenge/nonce stores (bond wallet proofs #1967, swarm keys
# #1771) resolve under AITBC_DATA_DIR — keep them inside the temp dir so a
# test run never writes to /var/lib/aitbc.
os.environ.setdefault("AITBC_DATA_DIR", tempfile.mkdtemp(prefix="aitbc-coordinator-data-"))

from coordinator_api.main import app  # noqa: E402
from coordinator_api.storage import get_session  # noqa: E402


# #3912: with basetemp on real disk (btrfs on the fleet's storage nodes)
# every per-test sqlite DB pays btrfs transaction commits + fsync per write —
# the suite's sqlite I/O went from tmpfs-fast to minutes-per-test and the
# alembic integration tests blew the 60s pytest-timeout inside plain
# CREATE TABLE. These DBs are throwaway and durability is not under test, so
# every sqlite connection this process opens gets synchronous=OFF +
# journal_mode=MEMORY (class-level listener: covers db_engine AND the dozens
# of ad-hoc engines other fixtures/helpers create). Non-sqlite DBAPIs are
# skipped by the isinstance guard.
@event.listens_for(Engine, "connect")
def _sqlite_test_pragmas(dbapi_connection, _connection_record) -> None:
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA synchronous=OFF")
    cursor.execute("PRAGMA journal_mode=MEMORY")
    cursor.close()


# The alembic integration tests shell out to ``python -m alembic``
# subprocesses whose engines never see the listener above; env.py applies
# the same pragmas when this flag is set (it is read only in tests —
# production alembic runs never set it).
os.environ.setdefault("AITBC_TEST_SQLITE_NOSYNC", "1")


@pytest.fixture(autouse=True)
def _rate_limiting_off(monkeypatch) -> None:
    """Disable the shared rate-limit middleware for this suite — and only for it.

    #1601 added @rate_limit to ~75 mutating routes; per-endpoint buckets are
    keyed on the TestClient peer, so suites that POST repeatedly would trip
    429s. The decorator itself is covered by tests/test_rate_limiting.py and
    the route-coverage pin is AST-based, neither needs live enforcement here.
    This used to be ``os.environ.setdefault`` at conftest import time, which
    leaked the flag into every suite collected afterwards in the same pytest
    process and silently disabled rate limiting for the trading/pool-hub 429
    pins (#1657). ``monkeypatch`` restores the previous value after each
    test; the flag is read per request, not at import.
    """
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture
def db_engine(tmp_path):
    """Create a fresh SQLite engine with all tables.

    File-backed per-test DB: the old ``sqlite:///:memory:`` + StaticPool
    handed every Session the SAME DBAPI connection, so concurrent
    ``run_in_threadpool`` workers raced on one sqlite connection
    (sqlite3.InterfaceError, #1904). Shared-cache in-memory is no better —
    its table locks raise ``database table is locked`` instead of waiting.
    A real file gives each pooled connection its own handle and the default
    busy timeout serializes writers so the CAS predicates actually hold.
    """
    engine = create_engine(
        f"sqlite:///{tmp_path}/test.db",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    yield engine
    # Autouse-adjacent via db_session -> _seed_client_refs, so this runs for
    # nearly every test. Without dispose() each engine's QueuePool keeps its
    # sqlite file handles open until cyclic GC; hundreds of tests per run
    # exhausted RLIMIT_NOFILE under coverage.
    #
    # #3912: dispose() closes EVERY pooled connection — including ones still
    # checked out to leaked anyio/run_in_threadpool workers. A worker mid-
    # execute on a connection the main thread closes underneath it segfaults
    # inside sqlite3 (reproduced 4x in the vbatch4 sweep). Give in-flight
    # checkouts a bounded window to return before closing; a worker that
    # never lets go falls through to the old behavior rather than hanging
    # the suite.
    checkedout = getattr(engine.pool, "checkedout", None)
    if checkedout is not None:
        deadline = time.monotonic() + 5.0
        while checkedout() and time.monotonic() < deadline:
            time.sleep(0.05)
    engine.dispose()


@pytest.fixture
def db_session(db_engine) -> Generator[Session]:
    """Yield a database session bound to the in-memory engine."""
    with Session(db_engine) as session:
        yield session


@pytest.fixture(autouse=True)
def _seed_client_refs(db_session):
    """Seed the bare-name client refs the job/payment tests use.

    resolve_client no longer provisions placeholder users for arbitrary
    strings (GAP-59) -- only wallet addresses auto-create. Tests that call
    create_job(client_id="client1") need the ref to name a real user; seeding
    by id makes resolution return the ref unchanged, so stored client_id and
    client_ref match what the tests were written against.
    """
    from coordinator_api.contexts.infrastructure.domain.user import User

    for ref in ("client1", "client-1"):
        db_session.add(User(id=ref, email=f"{ref}@example.com", username=ref))
    db_session.commit()


@pytest.fixture
def client(db_session):
    """Yield a TestClient that uses the in-memory DB session."""
    from fastapi.testclient import TestClient

    def override_get_session() -> Generator[Session]:
        yield db_session

    app.dependency_overrides[get_session] = override_get_session
    # NB: not ``with TestClient(app)`` — entering the context runs the app
    # lifespan (sweepers, redis, DB init) which this suite deliberately skips.
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def evm_rental_readback():
    """#3070 CRIT-1: factory for the AIPowerRental agreement readback mock.

    ``PaymentFundingMixin._confirm_evm_agreement_terms`` eth_calls
    ``getRentalAgreement`` and ``agreementQuoteDigest`` on the rental
    contract before an EVM payment may reach ``confirmed``. Tests that
    expect confirmation must stub ``call_contract``; this factory returns a
    ``unittest.mock.patch`` whose defaults describe the agreement the signed
    quote under test would have produced on-chain. Override any field to
    simulate a mismatched or dust agreement.
    """
    from unittest.mock import patch

    def _make(
        quote,
        *,
        agreement_id,
        provider=None,
        consumer=None,
        duration=None,
        price=None,
        platform_fee=0,
        status=1,
        model=None,
        digest=None,
        compute_units=1,
        dispute_resolved=False,
    ):
        provider = quote.provider if provider is None else provider
        consumer = quote.buyer if consumer is None else consumer
        duration = quote.duration_seconds if duration is None else duration
        price = quote.principal_units if price is None else price
        model = quote.model_id if model is None else model
        digest = quote.digest_sha256() if digest is None else digest

        def _call(contract_address, abi, function_name, args=None, block_identifier=None):
            if function_name == "getRentalAgreement":
                return [
                    agreement_id,
                    provider,
                    consumer,
                    duration,
                    price,
                    0,
                    0,
                    platform_fee,
                    status,
                    model,
                    compute_units,
                    b"\x00" * 32,
                ]
            if function_name == "agreementQuoteDigest":
                return digest
            if function_name == "disputes":
                # DisputeInfo: (exists, initiator, reason, disputeTime,
                # resolved, resolutionAmount) — #3515 readback check.
                return [True, consumer, "", 0, dispute_resolved, 0]
            raise AssertionError(f"unexpected contract call: {function_name}")

        return patch("aitbc.ethereum_rpc.EthereumRPCClient.call_contract", side_effect=_call)

    return _make
