"""#4559 pins — the per-suite deployed-path hard-fail itself.

The guard exists because the root conftest's AITBC_DATA_DIR redirect is a
single point of failure: the verify-node2.sh archive fallback stripped it
silently and the Dec-3 test batch wrote 409 rows into node2's live
marketplace database. These pins cover the guard's verdicts — deployed
sqlite paths raise, scratch/sqlite-memory/non-sqlite urls pass — and that
the suite's own resolved database in this run passes it (i.e. the guard is
not a false-positive machine that would fire on correctly-guarded runs).
"""

from __future__ import annotations

import pytest

from .conftest import DeployedStoragePathError, raise_if_deployed_db_path


def test_deployed_sqlite_path_raises() -> None:
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite+aiosqlite:////var/lib/aitbc/data/marketplace_service.db")


def test_nested_deployed_path_raises() -> None:
    """Anything INSIDE a deployed root counts, not just exact matches."""
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:////var/lib/aitbc/deep/nested/test.db")


def test_etc_and_log_roots_raise() -> None:
    for root in ("/etc/aitbc", "/var/log/aitbc"):
        with pytest.raises(DeployedStoragePathError):
            raise_if_deployed_db_path(f"sqlite:///{root}/sneaky.db")


def test_scratch_sqlite_path_passes(tmp_path) -> None:
    raise_if_deployed_db_path(f"sqlite+aiosqlite:///{tmp_path}/marketplace_service.db")


def test_memory_sqlite_passes() -> None:
    raise_if_deployed_db_path("sqlite+aiosqlite:///:memory:")


def test_non_sqlite_passes() -> None:
    """Postgres urls are not path-checkable — out of the incident class."""
    raise_if_deployed_db_path("postgresql+asyncpg://u@host/aitbc_market")


def test_similar_prefix_is_not_deployed() -> None:
    """``/var/lib/aitbc-evil`` must NOT match the ``/var/lib/aitbc`` root —
    the boundary check is path-component aware."""
    raise_if_deployed_db_path("sqlite:////var/lib/aitbc-evil/marketplace_service.db")


def test_fake_deployed_root_extension(monkeypatch, tmp_path) -> None:
    """AITBC_TEST_DEPLOYED_DIRS widens the deployed set — same semantics as
    the root conftest."""
    fake = tmp_path / "fake-deployed"
    fake.mkdir()
    monkeypatch.setenv("AITBC_TEST_DEPLOYED_DIRS", str(fake))
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path(f"sqlite:///{fake}/marketplace_service.db")


def test_this_suite_own_database_passes() -> None:
    """The guard must not fire on the correctly-redirected suite: the storage
    url this very run resolved is scratch, or the redirect itself is broken."""
    from market_service import storage

    raise_if_deployed_db_path(storage.DATABASE_URL)
