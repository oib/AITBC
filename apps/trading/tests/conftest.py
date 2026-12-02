"""Trading service test configuration.

trading_service.main reads TRADING_API_KEY into a module constant at import time, so the
test key must be set before the app is first imported. The client fixtures below also set
the matching header by default so authenticated route tests can run unchanged.

The database is already a throwaway: the repo-root conftest points ``AITBC_DATA_DIR`` at a
temporary directory, so ``trading_service.storage`` resolves to a file under it rather than to
``/var/lib/aitbc/data/trading_service.db``, which is what the suite ran against until V23-73.
"""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TRADING_API_KEY", "test-trading-key")


@pytest.fixture(scope="session", autouse=True)
def _test_database():
    """Build the schema this suite needs, the way a deployment builds it.

    Alembic and nothing else, because this service's ``init_db()`` deliberately creates
    nothing ("Schema management is Alembic's job") — a database nobody has migrated has no
    tables at all, which is why the suite used to run against the deployed file.

    This used to run ``trading_metadata.create_all`` afterwards as well, because
    ``alembic upgrade head`` built two of the nine tables and stopped. Migration 003 builds
    the other seven, so the stopgap is gone — and its absence is the test. If a model is
    added without a migration, this suite fails on ``no such table`` rather than papering
    over the gap, which is the failure a deployment would have hit instead.
    """
    from alembic import command
    from alembic.config import Config

    app_dir = Path(__file__).resolve().parent.parent
    config = Config(str(app_dir / "alembic.ini"))
    config.set_main_option("script_location", str(app_dir / "alembic"))
    command.upgrade(config, "head")


@pytest.fixture(autouse=True)
def _deposit_address_configured(monkeypatch):
    """#3284: create-payment answers 501 while no treasury address is
    configured. The flow tests below exercise the configured path; the
    unconfigured 501 gate is pinned separately."""
    from trading_service.config import settings

    monkeypatch.setattr(settings, "exchange_deposit_address", "0x" + "11" * 20)


@pytest.fixture(autouse=True)
def _reset_offer_cache_singleton():
    """#3834: ``get_offer_cache()`` is a process-wide singleton — reset it
    per test so no-arg service constructions cannot see another test's
    offers when Redis is unavailable (in-memory fallback)."""
    import aitbc.trading.offer_cache as offer_cache

    offer_cache._default_offer_cache = None  # noqa: SLF001
    yield
    offer_cache._default_offer_cache = None  # noqa: SLF001


@pytest.fixture
def client():
    """Authenticated TestClient for the Trading service."""
    from trading_service.main import app

    return TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
