"""Conftest for the Market service tests — builds the schema this suite needs.

The database is already a throwaway: the repo-root conftest points `AITBC_DATA_DIR` at a
temporary directory, so `market_service.storage` resolves to a file under it rather than
to `/var/lib/aitbc/data/marketplace_service.db`, which is what the suite ran against — and ran
`create_all` on — until V23-73.

The tables still have to be created. `init_db()` runs in the FastAPI lifespan, which a bare
`TestClient(app)` never triggers.
"""

import os
import sys
from pathlib import Path

import pytest

# V23-74: the deployed node may set DATABASE_URL/DB_TYPE to point at a live database.
# Pop them so the test suite builds its own throwaway SQLite+aiosqlite database.
os.environ.pop("DATABASE_URL", None)
os.environ.pop("DB_TYPE", None)
# The suite runs as a configured service: default_chain_id no longer
# substitutes a literal chain since #307, so tests pin an explicit test id.
# CHAIN_ID feeds the strict resolver; DEFAULT_CHAIN_ID must stay unset so the
# settings field keeps its empty default (the v066 config tests assert that).
os.environ.setdefault("CHAIN_ID", "ait-testchain")

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


# TEST-GUARD-DEFENSE-1 (#4559): per-suite hard-fail when the resolved database
# path sits under a deployed root. The repo-root conftest's AITBC_DATA_DIR
# redirect is a single point of failure: the verify-node2.sh archive fallback
# stripped it silently (git archive exits 128 when any pathspec is absent, and
# the fallback recipe dropped conftest.py/pyproject.toml), and the Dec-3 test
# batch wrote 409 rows into node2's live marketplace_service.db. Duplicating
# the deployed-path logic here — rather than importing it from the root
# conftest — is the point: the check must survive the root conftest's absence.
def _deployed_roots() -> tuple[str, ...]:
    """Same semantics as the root conftest's ``_deployed_paths`` — keep in sync."""
    roots = ["/var/lib/aitbc", "/etc/aitbc", "/var/log/aitbc"]
    home = os.environ.get("AITBC_HOME")
    if home:
        roots += [os.path.join(home, sub) for sub in ("data", "config", "logs")]
    roots += [p for p in os.environ.get("AITBC_TEST_DEPLOYED_DIRS", "").split(os.pathsep) if p]
    return tuple(os.path.realpath(p) for p in roots)


class DeployedStoragePathError(RuntimeError):
    """The suite's resolved database is a deployed machine's database."""


def _sqlite_filesystem_path(db_path: str, *, uri_mode: bool) -> str | None:
    """The filesystem path sqlite will actually open, or None when the form
    cannot be classified conclusively (#4559 respin).

    sqlite accepts URI filenames when SQLAlchemy's ``uri`` connect argument is
    true: ``file:/abs/path``, ``file:///abs/path``, ``file:relative/path`` are
    NOT literal filenames named ``file:...`` — the raw string the guard used
    to realpath. Percent-encoding is decoded; a non-local authority
    (``file://host/path``) is unclassifiable — sqlite rejects it at open
    time, but a defense-in-depth guard fails closed rather than guessing.
    ``:memory:`` (plain or ``file:``-prefixed) is returned verbatim so the
    caller can pass it through.
    """
    import urllib.parse

    if not (uri_mode and db_path.lower().startswith("file:")):
        return db_path
    rest = urllib.parse.unquote(db_path[5:])
    if rest.startswith(":memory:"):
        return ":memory:"
    if rest.startswith("//"):
        authority, _, tail = rest[2:].partition("/")
        if authority not in ("", "localhost"):
            return None
        return "/" + tail
    return rest


def raise_if_deployed_db_path(url: str) -> None:
    """Hard-fail when a sqlite database url resolves under a deployed root.

    Non-sqlite urls cannot be path-checked and pass — the incident class is
    the sqlite default derived from DATA_DIR. Ambient DATABASE_URL/DB_TYPE
    are already popped above, so the remaining vectors are DATA_DIR-derived
    defaults and a sqlite MARKET_DATABASE_URL. sqlite URI filenames are
    decoded to the path they will really open (#4559 respin) and any
    unclassifiable form fails closed.
    """
    if not url.startswith("sqlite"):
        return

    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.util import asbool

    try:
        parsed = make_url(url)
    except SQLAlchemyError as exc:
        raise DeployedStoragePathError(
            f"market test suite database url {url!r} is not parseable as a SQLAlchemy URL — "
            "failing closed rather than risking a deployed write (#4559)."
        ) from exc

    db_path = parsed.database
    if not db_path or db_path == ":memory:":
        return
    raw_uri = parsed.query.get("uri")
    try:
        uri_mode = asbool(raw_uri) if raw_uri is not None else False
    except (TypeError, ValueError) as exc:
        raise DeployedStoragePathError(
            f"market test suite database url {url!r} has an unclassifiable sqlite uri={raw_uri!r} "
            "parameter — failing closed rather than risking a deployed write (#4559)."
        ) from exc

    resolved = _sqlite_filesystem_path(db_path, uri_mode=uri_mode)
    if resolved is None:
        raise DeployedStoragePathError(
            f"market test suite database url {url!r} is a sqlite file: URI the guard cannot "
            "classify conclusively — failing closed rather than risking a deployed write (#4559)."
        )
    if resolved == ":memory:" or not resolved:
        return
    real = os.path.realpath(resolved)
    for root in _deployed_roots():
        if real == root or real.startswith(root + os.sep):
            raise DeployedStoragePathError(
                f"market test suite resolved its database to deployed path {real!r} (url {url!r}). "
                "The repo-root conftest's AITBC_DATA_DIR redirect is absent or bypassed — "
                "refusing to run a single test rather than write into a live database (#4559)."
            )


@pytest.fixture(scope="session", autouse=True)
def _storage_never_deployed():
    """Gate the schema build on the deployed-path hard-fail (#4559).

    Runs before ``init_db`` — the first use that connects — so the suite
    dies on test one with a loud error instead of writing into production.
    """
    from market_service import storage

    raise_if_deployed_db_path(storage.DATABASE_URL)
    yield


@pytest.fixture(scope="session", autouse=True)
def _test_database(_storage_never_deployed):
    """Create this service's tables before the first test.

    Depends on the #4559 deployed-path gate explicitly — autouse ordering
    alone does not guarantee the check runs before the first connect.
    """
    import asyncio

    from market_service import storage

    asyncio.run(storage.init_db())


@pytest.fixture(autouse=True)
def _rate_limiting_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the shared rate-limit middleware for this suite — and only for it.

    Every TestClient request shares one client IP, so the whole suite draws on a
    single 120/min mutating-method bucket; module request volume tips whichever
    test happens to cross the line next (#1976: the provider-release-window
    module pushed test_v6mkt_job_input into a 429). Same pattern as the
    agent-coordinator, blockchain-node and blockchain-explorer conftests —
    ``monkeypatch`` restores the previous value after each test, so nothing
    leaks into sibling suites in the same pytest process. Tests that need the
    limiter ON (test_rate_limit_methods) set the flag back themselves.
    """
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture(autouse=True)
def _auth_disabled_for_tests(request):
    """Route tests exercise handler behaviour, not the key gate.

    The mutating routes are API-key gated (#813); the suite disables the
    authenticator per test so legacy callers keep working. Modules that
    test the gate itself opt out by name.
    """
    if request.module.__name__.split(".")[-1] in {
        "test_market_auth_missing",
        "test_access_secret_hashing",
        "test_market_operator_tier_1893",
        "test_market_authz_audit_26xx",
    }:
        yield
        return
    from market_service import main as market_main

    auths = (market_main._market_user_key_auth, market_main._market_operator_key_auth)
    old = [a.auth_enabled for a in auths]
    for a in auths:
        a.auth_enabled = False
    try:
        yield
    finally:
        for a, was in zip(auths, old, strict=True):
            a.auth_enabled = was
