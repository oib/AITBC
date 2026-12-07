"""Repo-wide test setup, imported by pytest before any test module (V23-69).

Its one job is to stop the *deployed machine's* configuration from leaking into the test
process. `cli/aitbc_cli/commands/coin_requests.py` reads `/etc/aitbc/blockchain.env` and
friends into `os.environ` at import time — deliberately, because the CLI needs those values
before it imports storage — and importing that module during collection puts the hub's real
`BLOCKCHAIN_RPC_URL`, `GENESIS_*` and `AGENT_DB_PATH` in front of every test that runs
afterwards.

That made the suite depend on which machine it ran on. Tests asserting a config default read
the hub's value instead and failed here while passing in a clean container; the reverse is
worse, since a test can pass against deployed state that a CI box would never have. Both stayed
invisible while the app suites were not collected at all.
"""

from __future__ import annotations

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile

import pytest


def pytest_addoption(parser):
    """Keep `--reruns` invocations parseable on hosts without the test tier.

    `addopts` no longer carries `--reruns` — retries are per-test
    `pytest.mark.flaky` marks — but scripts and muscle memory still pass the
    flag, which only pytest-rerunfailures defines. Production installs may
    lack the plugin, and without it pytest aborts collection with
    "unrecognized arguments". When the plugin is not importable, register the
    options as no-ops so parsing succeeds; reruns simply do not happen on
    those hosts.
    """
    if importlib.util.find_spec("pytest_rerunfailures") is None:
        parser.addoption(
            "--reruns",
            action="store",
            default="0",
            help="no-op: pytest-rerunfailures is not installed",
        )
        parser.addoption(
            "--reruns-delay",
            action="store",
            default="0",
            help="no-op: pytest-rerunfailures is not installed",
        )


# Read by `_load_env_file`. Set before collection imports anything, so the env files are
# never read in-process. Deployments do not set it and are unaffected.
os.environ.setdefault("AITBC_SKIP_ENV_FILES", "1")

# `aitbc_chain.config.ChainSettings` does not consult AITBC_SKIP_ENV_FILES: it loads
# /etc/aitbc/blockchain.env unless AITBC_CHAIN_ENV_FILE redirects it. On a live node that
# file carries the fleet CHAIN_ID and the STATE_TRANSITION_V*_HEIGHT pins, so every test
# asserting defaults (v14_activation, side_root_shadow, governance/trading SDK chain ids)
# silently binds the host's pins. Empty value = load no env file; a deliberately set
# AITBC_CHAIN_ENV_FILE still wins.
os.environ.setdefault("AITBC_CHAIN_ENV_FILE", "")

# Same job, second leak, and a worse one (V23-73). Every service resolves its database path
# from `DATA_DIR`, which defaults to /var/lib/aitbc — the deployed machine's data directory.
# Nothing in the test process moved it, so `gpu_service`, `trading_service` and
# `market_service` built their engines against the live service databases at import time,
# `init_db()` ran `create_all` on them through the FastAPI lifespan, and
# `test_get_consumer_gpu_profiles` asserted on rows that production happened to hold. The
# blockchain suite went further and *created* directories there: `chain-a/` and `chain-sig/`,
# named after test-only chain IDs, sitting in the deployed data directory with real chain
# databases beside them.
#
# `DATA_DIR` already reads `AITBC_DATA_DIR`, so pointing that one variable at a temporary
# directory moves every derived path at once — including any service added later, which is the
# reason to fix it here rather than in a conftest per app. `setdefault`, so a deliberate
# override still wins.


# #3912: pytest's basetemp derives from tempfile.gettempdir(), i.e. $TMPDIR or /tmp.
# On hosts where /tmp is a tmpfs (node2: 32G tmpfs on a 24G no-swap box) every
# tmp_path — including the per-test sqlite DBs — lands on RAM, and stale
# pytest-of-*/pytest-* basetemp dirs accumulated to ~14G of pinned page cache,
# OOM-ing the box mid-suite. Redirect TMPDIR to real disk only when /tmp is
# tmpfs; hosts with a disk-backed /tmp are untouched. `tempfile.tempdir = None`
# clears gettempdir()'s cache so the new TMPDIR takes effect for this process.
def _tmp_is_tmpfs() -> bool:
    try:
        with open("/proc/mounts", encoding="utf-8") as mounts:
            for line in mounts:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "/tmp":  # nosec B108 # detecting the tmpfs mountpoint is the point
                    return parts[2] == "tmpfs"
    except OSError:
        pass
    return False


if _tmp_is_tmpfs() and "TMPDIR" not in os.environ and os.path.isdir("/var/tmp"):  # nosec # test tempdir redirect target
    os.environ["TMPDIR"] = "/var/tmp"  # nosec # test tempdir redirect target
    tempfile.tempdir = None

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="aitbc-tests-data-")
atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)
os.makedirs(os.path.join(_TEST_DATA_DIR, "data"), exist_ok=True)


# The deployed-path set, shared by the env rewrite below and the session-finish
# guard. These are the roots aitbc/constants.py falls back to when its own env
# vars are unset, plus the variants an exported AITBC_HOME would derive
# (<home>/data|config|logs — mirrors constants.py). A value counts as deployed
# when its realpath IS one of these or sits INSIDE one — realpath resolves
# symlinks and strips trailing slashes.
#
# AITBC_TEST_DEPLOYED_DIRS extends — never replaces — the set, os.pathsep-
# separated, so tests can declare fake deployed roots under /tmp without the
# suite ever touching real /etc or /var. It can only widen what counts as
# deployed, so it cannot weaken the check.
def _deployed_paths() -> tuple[str, ...]:
    roots = ["/var/lib/aitbc", "/etc/aitbc", "/var/log/aitbc"]
    home = os.environ.get("AITBC_HOME")
    if home:
        roots += [os.path.join(home, sub) for sub in ("data", "config", "logs")]
    roots += [p for p in os.environ.get("AITBC_TEST_DEPLOYED_DIRS", "").split(os.pathsep) if p]
    return tuple(os.path.realpath(p) for p in roots)


_DEPLOYED_PATHS = _deployed_paths()


def _is_deployed_path(value: str) -> bool:
    real = os.path.realpath(value)
    return any(real == root or real.startswith(root + os.sep) for root in _DEPLOYED_PATHS)


# Values _redirect_env replaces below, printed by pytest_report_header so the
# rewrite is visible in every run's header rather than silent.
_AMBIENT_REPLACED: list[str] = []


def _redirect_env(var: str, scratch: str) -> None:
    """Point `var` at `scratch` unless a deliberate non-deployed value is set.

    Unset gets the scratch default. An ambient value resolving to a deployed
    path — a leaked service env on a live node — is replaced and recorded for
    the header. Anything else is a deliberate override and keeps winning,
    which is the reason this isn't a plain assignment.
    """
    current = os.environ.get(var)
    if current is None:
        os.environ[var] = scratch
    elif _is_deployed_path(current):
        _AMBIENT_REPLACED.append(f"{var}={current}")
        os.environ[var] = scratch


_redirect_env("AITBC_DATA_DIR", _TEST_DATA_DIR)

# CONFIG_DIR and LOG_DIR freeze from the env at the same import (aitbc.constants); a suite
# that binds them to /etc/aitbc or /var/log/aitbc first would trip the wallet conftest's
# early-binding guard in every combined run. Redirect them here so constants can only ever
# bind scratch paths, whichever suite's import lands first.
for _sub, _env in (("config", "AITBC_CONFIG_DIR"), ("logs", "AITBC_LOG_DIR")):
    os.makedirs(os.path.join(_TEST_DATA_DIR, _sub), exist_ok=True)
    _redirect_env(_env, os.path.join(_TEST_DATA_DIR, _sub))

# #4451: `aitbc.aitbc_logging._get_log_file_path` prefers the plain `LOG_DIR`
# env var over `constants.LOG_DIR`, so redirecting only AITBC_LOG_DIR left the
# leak open: an ambient LOG_DIR=/var/log/aitbc (or a suite that bypassed this
# conftest's env rewrite) let root-run tests create <svc>/<svc>.log files the
# aitbc units can no longer write. Point LOG_DIR at the same scratch logs dir;
# _redirect_env still lets a deliberate non-deployed override win.
_redirect_env("LOG_DIR", os.path.join(_TEST_DATA_DIR, "logs"))


# #3922: with basetemp on real disk (the #3912 TMPDIR redirect), every
# throwaway sqlite DB a suite creates pays btrfs commits + fsync per write —
# coordinator-api got the pragma bypass in its own conftest, every other
# sqlite-heavy suite kept timing out. The flag is setdefault so a deliberate
# opt-out still wins; alembic subprocesses inherit it and their env.py files
# honor it. The connect wrapper covers raw sqlite3, SQLAlchemy pysqlite and
# aiosqlite in this process; per-connect flag checks let a test delenv to
# opt back into durable semantics.
try:
    from aitbc.testing.sqlite_nosync import NOSYNC_ENV, install_connect_wrapper
except ImportError:  # pragma: no cover - aitbc is always importable under pytest
    NOSYNC_ENV = "AITBC_TEST_SQLITE_NOSYNC"
    install_connect_wrapper = None  # type: ignore[assignment]

os.environ.setdefault(NOSYNC_ENV, "1")
if install_connect_wrapper is not None:
    install_connect_wrapper()


def pytest_report_header(config):  # noqa: ANN001, ANN201, ARG001
    """Surface ambient deployed paths the env rewrite replaced."""
    if not _AMBIENT_REPLACED:
        return None
    return "aitbc-tests: ambient env pointing at deployed paths replaced with scratch: " + "; ".join(_AMBIENT_REPLACED)


def _deployed_engine_urls() -> set[str]:
    """URLs of every SQLAlchemy engine bound to a deployed path right now."""
    import gc

    try:
        from sqlalchemy.engine import Engine
        from sqlalchemy.ext.asyncio import AsyncEngine
    except ImportError:
        # No SQLAlchemy means no engines were ever built -- nothing to check.
        return set()

    found: set[str] = set()
    for obj in gc.get_objects():
        if not isinstance(obj, Engine | AsyncEngine):
            continue
        try:
            url = obj.url
        except AttributeError:
            # `gc.get_objects()` walks everything, including objects that are not finished.
            # An `AsyncEngine` whose `__init__` raised, or that is mid-collection, has no
            # `sync_engine` yet, and `.url` proxies to it -- so asking raises rather than
            # answers. An engine that cannot say where it points cannot be checked, and
            # taking down the session teardown to say so is strictly worse than skipping it.
            continue
        database = url.database
        if database and _is_deployed_path(database):
            found.add(str(url))
    return found


def _deployed_constants_bindings() -> set[str]:
    """aitbc.constants paths bound to a deployed location.

    constants freezes DATA_DIR/CONFIG_DIR/LOG_DIR at first import — if that happened
    before this conftest ran (an unusual plugin or -p load order), the env rewrite
    above was already too late. Reads sys.modules only; does not import the module
    to ask.
    """
    constants = sys.modules.get("aitbc.constants")
    if constants is None:
        return set()
    found: set[str] = set()
    for name in ("DATA_DIR", "CONFIG_DIR", "LOG_DIR"):
        bound = getattr(constants, name, None)
        if bound is not None and _is_deployed_path(str(bound)):
            found.add(f"aitbc.constants.{name} = {bound}")
    return found


@pytest.fixture(autouse=True)
def _reset_trusted_api_key_hosts():
    """Isolate the process-global API-key trust set between tests.

    ``aitbc_cli.config.get_config()`` registers the configured service hosts
    as credential targets (PI-SDK-01 guard). That registration is
    process-global, so without a reset a test that loads config would make
    every later test's ``AITBCHTTPClient`` refuse credentials bound for the
    fake hosts those tests use — order-dependent failures across the
    combined suite. Tests that need trust call ``get_config()`` or
    ``set_trusted_api_key_hosts()`` themselves, which re-registers.
    """
    try:
        from aitbc.network.client import set_trusted_api_key_hosts
    except ImportError:
        yield
        return
    set_trusted_api_key_hosts(None)
    yield
    set_trusted_api_key_hosts(None)


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001, ANN201, ARG001
    """Fail the run if anything in it bound an engine or a constants path to a deployed location.

    The default above is a safety net, not a guarantee: a service can reach a deployed path
    without going through `DATABASE_URL` at all — its own variable, a settings object, a
    hard-coded string. Rather than enumerate the ways, this looks at what the session actually
    built. Every SQLAlchemy engine alive at the end of the run is checked, so a new service, or
    an old one that changes how it resolves its URL, is covered without anyone remembering to
    add it here.

    Checked at session finish rather than as a test, because a test would have to import the
    storage modules to inspect them, and importing them early is what binds the engine in the
    first place — the guard would decide the answer it was meant to measure.
    """
    found = _deployed_engine_urls() | _deployed_constants_bindings()

    if found:
        session.exitstatus = 1
        writer = session.config.get_terminal_writer()
        writer.line("")
        writer.line("Test run bound engines or constants paths to deployed locations:", red=True, bold=True)
        for url in sorted(found):
            writer.line(f"    {url}", red=True)
        writer.line(
            "Point the service at a throwaway file from its tests/conftest.py, the way "
            "apps/governance/tests/conftest.py does (V23-73).",
            red=True,
        )


# ---------------------------------------------------------------------------
# requires_* auto-skip, repo-wide (#1943 / R11-07-F4).
#
# pyproject.toml advertises requires_redis / requires_postgres / requires_genesis
# as "auto-skipped if the resource is absent", but the only
# pytest_collection_modifyitems hook lived under apps/blockchain-node/tests —
# the same marker anywhere else FAILED instead of skipping. This hook covers
# redis/postgres suite-wide; requires_genesis stays in the blockchain-node
# conftest because it is chain-path specific.
# ---------------------------------------------------------------------------

_PROBE_CACHE: dict[str, bool] = {}


def _tcp_probe(url: str, default_port: int) -> bool:
    if url not in _PROBE_CACHE:
        try:
            from aitbc.testing.endpoint_probe import url_reachable
        except ImportError:
            _PROBE_CACHE[url] = False
        else:
            _PROBE_CACHE[url] = url_reachable(url, default_port)
    return _PROBE_CACHE[url]


def pytest_collection_modifyitems(items):  # noqa: ANN001, ANN201, ARG001
    """Auto-skip requires_redis / requires_postgres tests when unreachable."""
    needs_redis = any("requires_redis" in item.keywords for item in items)
    needs_pg = any("requires_postgres" in item.keywords for item in items)
    if not (needs_redis or needs_pg):
        return
    import os

    redis_ok = pg_ok = False
    if needs_redis:
        redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        if redis_url.startswith("unix://"):
            from urllib.parse import urlsplit

            redis_ok = os.path.exists(urlsplit(redis_url).path)
        else:
            redis_ok = _tcp_probe(redis_url, 6379)
    if needs_pg:
        # Deliberately no localhost fallback (same rule as the blockchain-node
        # conftest): requires_postgres tests create/drop tables.
        pg_url = os.environ.get("MEMPOOL_DB_URL") or os.environ.get("DATABASE_URL")
        pg_ok = bool(pg_url) and _tcp_probe(pg_url, 5432)
    for item in items:
        if "requires_redis" in item.keywords and not redis_ok:
            item.add_marker(pytest.mark.skip(reason="Redis not available"))
        if "requires_postgres" in item.keywords and not pg_ok:
            item.add_marker(pytest.mark.skip(reason="PostgreSQL not available"))
