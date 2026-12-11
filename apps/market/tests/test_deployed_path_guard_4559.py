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


def test_file_uri_deployed_path_raises(monkeypatch, tmp_path) -> None:
    """#4559 respin — the validator probe: sqlite URI mode. The database
    string 'file:/<deployed>/...?uri=true' is not a literal relative
    filename — sqlite opens the deployed path it names. The original guard
    realpathed the raw string as a relative path and passed it."""
    fake_deployed = tmp_path / "deployed"
    monkeypatch.setenv("AITBC_TEST_DEPLOYED_DIRS", str(fake_deployed))
    url = f"sqlite+aiosqlite:///file:{fake_deployed}/data/marketplace_service.db?uri=true"
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path(url)


def test_file_uri_absolute_deployed_path_raises() -> None:
    """#4559 respin: same against the real /var/lib/aitbc root, no env needed."""
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:///file:/var/lib/aitbc/data/marketplace_service.db?uri=true")


def test_file_uri_triple_slash_form_raises() -> None:
    """#4559 respin: file:///abs is the empty-authority absolute form."""
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:///file:///var/lib/aitbc/data/x.db?uri=true")


def test_file_uri_scratch_path_passes(tmp_path) -> None:
    """#4559 respin: a file: URI under a scratch dir must keep working —
    URI mode is legitimate test infrastructure."""
    url = f"sqlite:///file:{tmp_path}/ok.db?uri=true"
    raise_if_deployed_db_path(url)


def test_file_uri_memory_passes() -> None:
    """#4559 respin: file::memory: is not a filesystem path at all."""
    raise_if_deployed_db_path("sqlite:///file::memory:?cache=shared&uri=true")


def test_file_uri_remote_authority_fails_closed() -> None:
    """#4559 respin: file://host/path is unclassifiable (sqlite rejects
    non-local authorities at open time) — the guard fails closed."""
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:///file://somehost/var/lib/aitbc/x.db?uri=true")


def test_percent_encoded_file_uri_decoded() -> None:
    """#4559 respin: percent-encoding must not smuggle the path past the check."""
    encoded = "/var/lib/aitbc".replace("/", "%2F")
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path(f"sqlite:///file:{encoded}/data/x.db?uri=true")


def test_query_string_stripped_for_plain_paths() -> None:
    """#4559 respin: query parameters are not part of the filesystem path."""
    raise_if_deployed_db_path("sqlite:////tmp/scratch-ok.db?uri=true")


@pytest.mark.parametrize("spelling", ["1", "yes", "on", "y", "t"])
def test_file_uri_sqlalchemy_truthy_spellings_raise(spelling: str) -> None:
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path(f"sqlite:///file:/var/lib/aitbc/data/x.db?uri={spelling}")


def test_file_uri_repeated_uri_parameter_cannot_bypass() -> None:
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:///file:/var/lib/aitbc/data/x.db?uri=false&uri=false")


def test_file_uri_invalid_uri_parameter_fails_closed() -> None:
    with pytest.raises(DeployedStoragePathError):
        raise_if_deployed_db_path("sqlite:///file:/var/lib/aitbc/data/x.db?uri=bogus")
