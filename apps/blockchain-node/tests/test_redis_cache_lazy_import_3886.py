"""#3886 (MEM-REDISCACHE-IMPORT-1): importing the state-transition path must not
construct ``RedisCache``.

``RedisCache.__init__`` pings Redis eagerly, so the module-level
``_cache = RedisCache(...)`` in ``state_transition.py`` made every importer of
the apply path pay a live Redis round-trip at import time — on Redis-less
hosts a warning plus the in-memory fallback, on reachable hosts a blocking
``PING`` before any block was applied. The binding is now a ``_LazyRedisCache``
proxy that resolves on first attribute access; these pins keep it lazy and
keep its truthiness/forwarding semantics identical to the old ``RedisCache |
None``.
"""

import os
import subprocess
import sys

import pytest

from aitbc_chain.state import state_transition
from aitbc_chain.state.state_transition import _LazyRedisCache

# The apply-path module that previously triggered the eager connect.
# ``state_transition_apply`` is reached through the ``state_transition``
# facade — a direct import is circular (its docstring requires the facade
# first), so the facade entry covers it.
_MODULES = [
    "aitbc_chain.state.state_transition",
]

# The child imports each module and reports whether the caching stack was
# pulled in. ``aitbc.caching.redis_cache`` is the module that owns
# ``RedisCache``; ``redis`` is the client package its constructor imports.
_CHILD_CODE = """
import importlib
import sys

modules = [%r]
bad = []
for name in modules:
    importlib.import_module(name)
    for heavy in ("aitbc.caching.redis_cache", "redis"):
        if heavy in sys.modules:
            bad.append((name, heavy))
            break
if bad:
    print("redis cache stack pulled at import:", bad)
    sys.exit(1)
print("clean")
"""


@pytest.fixture(scope="module")
def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("AITBC_CHAIN_ENV_FILE", None)
    # Same PYTHONPATH bootstrap as test_eth_utils_lazy_import_3851: the child
    # does not inherit pytest's pythonpath ini.
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    src_dir = os.path.join(repo_root, "apps", "blockchain-node", "src")
    env["PYTHONPATH"] = os.pathsep.join([repo_root, src_dir] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return env


@pytest.mark.parametrize("module", _MODULES)
def test_module_import_does_not_construct_redis_cache(module: str, _child_env: dict[str, str]) -> None:
    """Importing the apply path leaves the redis cache stack unloaded."""
    code = _CHILD_CODE % (module,)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_child_env,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    assert result.returncode == 0, f"{module}: {result.stdout}{result.stderr}"


def test_module_level_cache_is_proxy() -> None:
    """The ``_cache`` binding the apply path imports is the lazy proxy —
    resolution state is per-instance and may already be warm in a full-suite
    run, so only the type is pinned here."""
    assert isinstance(state_transition._cache, _LazyRedisCache)


def test_lazy_cache_resolves_once_and_forwards(monkeypatch: pytest.MonkeyPatch) -> None:
    """First attribute access builds one RedisCache; later calls reuse it."""
    import aitbc.caching as caching

    calls: list[dict] = []

    class _FakeCache:
        def __init__(self, **kwargs: object) -> None:
            calls.append(kwargs)

        def is_available(self) -> bool:
            return True

        def delete(self, key: str) -> bool:
            return key == "hit"

    monkeypatch.setattr(caching, "RedisCache", _FakeCache)
    proxy = _LazyRedisCache()

    assert not proxy._inner
    assert proxy.is_available() is True
    assert proxy.delete("hit") is True
    assert proxy.delete("miss") is False
    assert len(calls) == 1
    assert calls[0]["default_ttl"] == 30
    assert calls[0]["redis_url"].startswith("redis://")


def test_lazy_cache_failure_stays_falsy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A constructor failure latches: falsy forever, no retry, no raise."""
    import aitbc.caching as caching

    attempts: list[int] = []

    class _Boom:
        def __init__(self, **_kwargs: object) -> None:
            attempts.append(1)
            raise RuntimeError("no redis")

    monkeypatch.setattr(caching, "RedisCache", _Boom)
    proxy = _LazyRedisCache()

    assert not proxy
    assert proxy._failed is True
    assert not proxy
    assert len(attempts) == 1
