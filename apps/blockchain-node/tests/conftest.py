from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from urllib.parse import urlsplit

import pytest

# Keep chain databases out of the deployed data directory. The repo-root conftest already
# does this for a full run, but this suite is also run on its own from apps/blockchain-node,
# where that file is not collected — and on its own is how it created `chain-a/` and
# `chain-sig/` under /var/lib/aitbc/data, named after the test-only chain IDs below (V23-73).
# `setdefault`, so the root conftest's directory wins when both are in play.
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="aitbc-chain-tests-data-")
atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)
os.makedirs(os.path.join(_TEST_DATA_DIR, "data"), exist_ok=True)
os.environ.setdefault("AITBC_DATA_DIR", _TEST_DATA_DIR)
# Keep the dispute store in-memory for the suite — file mode is covered by
# explicit state_path tests (#2387).
os.environ["AITBC_DISPUTE_STATE_FILE"] = "memory"
# Same for the island membership store (#2389).
os.environ["AITBC_ISLAND_STATE_FILE"] = "memory"

# Isolate tests from the deployment's blockchain.env. Sub-directories (e.g.
# consensus/) can opt back in by setting AITBC_CHAIN_ENV_FILE or by patching
# ``settings`` directly in their conftest.
os.environ.setdefault("AITBC_CHAIN_ENV_FILE", "")

from aitbc.testing.endpoint_probe import url_reachable
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata

# ensure models imported for metadata
from aitbc_chain.models import Block, Receipt, Transaction  # noqa: F401
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine


# Chain IDs used by isolated blockchain-node tests. AITBC's real chain whitelist
# lives in settings, but unit tests spin up throwaway chains; this fixture makes
# those chains valid for validate_chain_id() without touching production config.
_TEST_CHAIN_IDS = {
    "test-chain",
    "test",
    "chain-a",
    "chain-b",
    "chain-c",
    "chain-empty",
    "chain-sig",
    "secondary",
    "default-chain",
    "ait-test",
    "ait-testnet",
    "ait-mainnet",
    "bc-2.test",
    # test_no_create_db's existing-file case — an unlisted id would now be
    # refused as a foreign-chain open (#673) before the file check matters.
    "real-chain",
}


@pytest.fixture
def pin_heights_above(monkeypatch):
    """Pin every ``state_transition_vN_height`` above ``version`` to ``None``.

    The version ladder keeps growing (v17 at 8900, v18 at 9600 are baked);
    tests asserting a lower rung would otherwise see the newest version
    instead of the rung under test. One helper ends the per-file pin-list
    drift (Refs #739).
    """
    import re

    def _pin(version: int) -> None:
        for name in dir(settings):
            m = re.fullmatch(r"state_transition_v(\d+)_height", name)
            if m and int(m.group(1)) > version:
                monkeypatch.setattr(settings, name, None)

    return _pin


@pytest.fixture(autouse=True)
def _rate_limiting_off(monkeypatch) -> None:
    """Disable the shared rate-limit middleware for this suite — and only for it.

    Tight loops in these tests would trip the per-IP buckets. This used to be
    ``os.environ.setdefault("AITBC_ENABLE_RATE_LIMITING", "false")`` at conftest
    import time, which leaked the flag into every suite collected afterwards
    in the same pytest process and silently disabled rate limiting for the
    trading/pool-hub 429 pins (#1657). ``monkeypatch`` restores the previous
    value after each test; the flag is read per request, not at import.
    """
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture(autouse=True)
def _reset_gossip_challenge_state():
    """Give every test a fresh gossip-auth challenge budget.

    ``gossip_auth`` keeps module-global state: the pending-challenge table and
    the per-IP challenge-mint limiter (20 mints/min). Every ``TestClient``
    peer is the literal host ``testclient``, so a module that opens dozens of
    authenticated sockets exhausts the budget for whatever runs next, and
    ``create_challenge`` then returns ``None`` (``KeyError: 'challenge'`` in an
    unrelated test). The limiter is correct in production; the tests must not
    share its bucket. Cleared in place so modules holding a reference to the
    limiter object keep seeing the live one.
    """
    from aitbc_chain.gossip import gossip_auth

    gossip_auth._challenge_mint_rate._requests.clear()
    gossip_auth._PENDING_CHALLENGES.clear()
    yield
    gossip_auth._challenge_mint_rate._requests.clear()
    gossip_auth._PENDING_CHALLENGES.clear()


@pytest.fixture(autouse=True)
def _allow_test_chain_ids(monkeypatch) -> None:
    """Add the test chain IDs to supported_chains for the duration of each test."""
    existing = {c.strip() for c in settings.supported_chains.split(",") if c.strip()}
    supported = ",".join(sorted(existing | _TEST_CHAIN_IDS))
    monkeypatch.setattr(settings, "supported_chains", supported)
    # Explicit test-only default chain id: tests run as a *configured* node so
    # resolve_chain_id() never raises here unless a test unsets it on purpose.
    # "bc-2.test" stands in for the live chain's id without colliding with it.
    monkeypatch.setattr(settings, "chain_id", "bc-2.test")


# A `pytest_runtest_setup` hook used to sit here. It walked SQLModel's global metadata before
# every test in this directory and removed each table that did not belong to `aitbc_chain`,
# because this suite's fixtures called `SQLModel.metadata.create_all` and would otherwise have
# built coordinator-api's schema into a blockchain test's database.
#
# The cost was out of all proportion to that. `MetaData.remove` is permanent: a class registers
# its `Table` when its module first executes, and the module then stays in `sys.modules`, so
# nothing ever put those tables back. Every suite collected after this one ran with a registry
# this hook had emptied -- which is what left six coordinator-api test files failing on "no
# such table: users" while passing in isolation (V23-71b).
#
# `aitbc_chain` now owns its tables on `chain_metadata`, so the fixtures name that registry and
# there is nothing to keep out (V23-74).

# ---------------------------------------------------------------------------
# Auto-skip infrastructure-dependent tests when the resource is unreachable.
# Uses pytest_collection_modifyitems so the check runs once per session (not
# per-test), keeping collection fast.
# ---------------------------------------------------------------------------

_REDIS_AVAILABLE: bool | None = None
_POSTGRES_AVAILABLE: bool | None = None


def _check_redis() -> bool:
    """Fast TCP probe to the Redis host/port from REDIS_URL (default localhost:6379)."""
    global _REDIS_AVAILABLE
    if _REDIS_AVAILABLE is not None:
        return _REDIS_AVAILABLE
    url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    # redis://host:port/db, rediss://... or unix:///path/to.sock?db=0
    if url.startswith("unix://"):
        _REDIS_AVAILABLE = os.path.exists(urlsplit(url).path)
    else:
        _REDIS_AVAILABLE = url_reachable(url, 6379)
    return _REDIS_AVAILABLE


def _check_postgres() -> bool:
    """Fast TCP probe to the Postgres host/port from MEMPOOL_DB_URL / DATABASE_URL.

    Only an explicitly set URL counts. There is deliberately no ``localhost:5432``
    fallback: requires_postgres tests create and drop tables, and a host that runs a
    Postgres of its own (node2 does) would have them pointed at it just by being up.
    Point one of the variables at a scratch database to run them.
    """
    global _POSTGRES_AVAILABLE
    if _POSTGRES_AVAILABLE is not None:
        return _POSTGRES_AVAILABLE
    url = os.environ.get("MEMPOOL_DB_URL") or os.environ.get("DATABASE_URL")
    _POSTGRES_AVAILABLE = bool(url) and url_reachable(url, 5432)
    return _POSTGRES_AVAILABLE


def _check_genesis(chain_id: str | None = None) -> bool:
    """Check whether a genesis file exists on disk for the given chain."""
    from aitbc.constants import REPO_DIR

    cid = chain_id or os.environ.get("CHAIN_ID", "test-chain")
    # Common genesis locations
    candidates = [
        REPO_DIR / "apps" / "blockchain-node" / "data" / cid / "genesis.json",
        REPO_DIR / "data" / cid / "genesis.json",
        REPO_DIR / "apps" / "blockchain-node" / "genesis.json",
    ]
    # Also check the production data dir
    prod = os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data")
    candidates.append(__import__("pathlib").Path(prod) / cid / "genesis.json")
    return any(p.exists() for p in candidates)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Auto-skip tests marked requires_redis / requires_postgres / requires_genesis
    when the corresponding resource is not available."""
    redis_ok = _check_redis()
    postgres_ok = _check_postgres()

    for item in items:
        if "requires_redis" in item.keywords and not redis_ok:
            item.add_marker(pytest.mark.skip(reason="Redis not available"))
        if "requires_postgres" in item.keywords and not postgres_ok:
            item.add_marker(pytest.mark.skip(reason="PostgreSQL not available"))
        if "requires_genesis" in item.keywords and not _check_genesis():
            item.add_marker(pytest.mark.skip(reason="Genesis file not available"))


@pytest.fixture(name="engine")
def engine_fixture():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    try:
        yield engine
    finally:
        chain_metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture(name="session")
def session_fixture(engine):
    # #1314: parity with production sessions (autoflush=False,
    # expire_on_commit=False) — plain Session(engine) diverges.
    from aitbc_chain.database import prod_parity_sessionmaker

    with prod_parity_sessionmaker(bind=engine)() as session:
        yield session
        session.rollback()


import asyncio as _aiocapture_module
from aitbc_chain.gossip import gossip_broker as _gossip_broker

_captured_loop = None
_original_set_backend = _gossip_broker.set_backend


async def _set_backend_and_capture(backend):
    """Capture the event loop used by the broker and pass through to the original setter."""
    global _captured_loop
    _captured_loop = _aiocapture_module.get_running_loop()
    _gossip_broker._app_loop = _captured_loop
    # Recreate locks inside the captured loop to avoid loop mismatch when tests publish cross-thread.
    _gossip_broker._lock = _aiocapture_module.Lock()
    _gossip_broker._dedup_lock = _aiocapture_module.Lock()
    return await _original_set_backend(backend)


@pytest.fixture(autouse=True)
def _blockchain_node_in_memory(monkeypatch) -> None:
    """Use in-memory gossip/mempool backends and capture the app loop for cross-thread publishing."""
    monkeypatch.setattr(settings, "gossip_backend", "memory")
    monkeypatch.setattr(settings, "gossip_broadcast_url", "")
    monkeypatch.setattr(settings, "mempool_backend", "memory")
    monkeypatch.setattr(settings, "mempool_db_url", "")
    monkeypatch.setattr(settings, "gossip_priority_enabled", False)
    monkeypatch.setattr(_gossip_broker, "set_backend", _set_backend_and_capture)


@pytest.fixture(autouse=True)
def _fresh_mempool_store():
    """#4379: pending-copy probes read ``get_mempool()`` — hand each test a
    fresh implicit in-memory pool so seeded pending rows cannot leak
    across tests through the module-global ``_MEMPOOL``."""
    from aitbc_chain import mempool as _mempool_mod

    previous = _mempool_mod._MEMPOOL
    _mempool_mod._MEMPOOL = _mempool_mod.InMemoryMempool()
    yield
    _mempool_mod._MEMPOOL = previous
