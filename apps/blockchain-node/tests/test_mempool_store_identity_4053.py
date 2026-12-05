"""BRIDGE-MEMPOOL-SHARED-DB-CHECK-1 (#4053) — the shared-store assumption is observable.

``_local_mempool_reaches_producer`` treats any ``DatabaseMempool`` as
producer-reachable, but nothing verified ``MEMPOOL_DB_URL`` actually names a
store the producer shares — a per-process sqlite path passed the gate and
stranded bridge locks. This pins the three guards added for #4053:

- ``init_mempool`` logs a sanitized store identity and warns when the URL
  resolves to a store that cannot be shared (``sqlite:///:memory:``, or a
  relative sqlite path that resolves per-process working directory);
- ``mempool_store_identity`` powers a ``/health`` field so ops can diff
  producer vs rpc/p2p stores;
- the intake gate no longer counts a provably per-process
  ``DatabaseMempool`` (``sqlite:///:memory:``) as producer-reachable.
"""

from __future__ import annotations


import logging

import pytest

from aitbc_chain.config import settings
from aitbc_chain.cross_chain.bridge_transfer_intake import _local_mempool_reaches_producer
from aitbc_chain.mempool import (
    DatabaseMempool,
    _store_descriptor,
    init_mempool,
    mempool_store_identity,
    mempool_store_is_process_local,
)


@pytest.fixture(autouse=True)
def _restore_mempool():
    """init_mempool swaps the process singleton — restore it after each test."""
    import aitbc_chain.mempool as mempool_mod

    prior = mempool_mod._MEMPOOL
    try:
        yield
    finally:
        mempool_mod._MEMPOOL = prior


@pytest.fixture()
def production_env(monkeypatch):
    """Pin the production flags the gate reads so host env cannot leak in."""
    monkeypatch.delenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.delenv("ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.setattr(settings, "enable_block_production", False)
    monkeypatch.setattr(settings, "block_production_chains", "")
    return monkeypatch


class TestStoreDescriptor:
    def test_postgres_identity_strips_credentials(self):
        store = _store_descriptor("postgresql+psycopg2://aitbc_mempool:s3cret@db.internal:5432/aitbc_mempool")
        assert store == "postgresql://db.internal:5432/aitbc_mempool"
        assert "s3cret" not in store

    def test_sqlite_memory_identity(self):
        assert _store_descriptor("sqlite:///:memory:") == "sqlite:///:memory:"

    def test_sqlite_relative_path_resolves_absolute(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        store = _store_descriptor("sqlite:///rel-mempool.db")
        assert store == f"sqlite:///{tmp_path}/rel-mempool.db"

    def test_unparseable_url(self):
        assert _store_descriptor("not a url :::") == "unparseable"


class TestInitWarnings:
    def test_memory_url_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aitbc_chain.mempool"):
            init_mempool(backend="database", db_url="sqlite:///:memory:")
        assert any("per-process store" in r.message for r in caplog.records)

    def test_relative_sqlite_path_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aitbc_chain.mempool"):
            init_mempool(backend="database", db_url="sqlite:///rel-mempool.db")
        assert any("relative" in r.message for r in caplog.records)

    def test_absolute_sqlite_path_does_not_warn(self, tmp_path, caplog):
        db_path = tmp_path / "mempool.db"
        with caplog.at_level(logging.WARNING, logger="aitbc_chain.mempool"):
            init_mempool(backend="database", db_url=f"sqlite:///{db_path}")
        assert not any("#4053" in r.message or "relative" in r.message for r in caplog.records)

    def test_init_logs_store_identity(self, tmp_path, caplog):
        db_path = tmp_path / "mempool.db"
        with caplog.at_level(logging.INFO, logger="aitbc_chain.mempool"):
            init_mempool(backend="database", db_url=f"sqlite:///{db_path}")
        assert any(str(db_path) in r.message and "store=" in r.message for r in caplog.records)


class TestStoreIdentity:
    def test_uninitialized(self, monkeypatch):
        monkeypatch.setattr("aitbc_chain.mempool._MEMPOOL", None)
        assert mempool_store_identity() == {"backend": "uninitialized"}

    def test_memory_backend(self):
        init_mempool(backend="memory")
        assert mempool_store_identity()["backend"] == "memory"

    def test_database_backend_strips_credentials(self, tmp_path):
        init_mempool(backend="database", db_url=f"sqlite:///{tmp_path}/m.db")
        identity = mempool_store_identity()
        assert identity["backend"] == "database"
        assert identity["store"].startswith("sqlite:///")

    def test_implicit_pool_flagged(self, monkeypatch):
        from aitbc_chain.mempool import get_mempool

        monkeypatch.setattr("aitbc_chain.mempool._MEMPOOL", None)
        pool = get_mempool()  # implicit transient fallback
        assert getattr(pool, "_implicit", False) is True
        assert mempool_store_identity().get("note") == "implicit-uninitialized"


class TestProcessLocalStore:
    def test_sqlite_memory_is_process_local(self, tmp_path):
        pool = DatabaseMempool("sqlite:///:memory:")
        assert mempool_store_is_process_local(pool) is True

    def test_sqlite_file_is_not_process_local(self, tmp_path):
        pool = DatabaseMempool(f"sqlite:///{tmp_path}/shared.db")
        assert mempool_store_is_process_local(pool) is False

    def test_unconfigured_pool_is_not_process_local(self):
        pool = DatabaseMempool.__new__(DatabaseMempool)
        assert mempool_store_is_process_local(pool) is False


class TestGate:
    def test_process_local_database_pool_falls_through_to_production_check(self, production_env, monkeypatch):
        """sqlite :memory: DatabaseMempool + non-producer → refused like memory."""
        pool = DatabaseMempool("sqlite:///:memory:")
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: pool)
        assert _local_mempool_reaches_producer("chain-a") is False

    def test_shared_database_pool_still_reaches(self, production_env, monkeypatch, tmp_path):
        pool = DatabaseMempool(f"sqlite:///{tmp_path}/shared.db")
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: pool)
        assert _local_mempool_reaches_producer("chain-a") is True
