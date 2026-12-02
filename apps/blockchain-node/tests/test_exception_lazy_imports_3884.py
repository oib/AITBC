"""#3884: exception-only heavy imports stay out of the import graph (round 2).

``aitbc_chain.rpc.utils`` used to ``from fastapi import HTTPException`` at
top level for its RPC refusal helpers, and five modules used to
``from redis.exceptions import RedisError`` at top level for their except
tuples. Both pulled fastapi+starlette (~5-10MiB) and the redis-py stack
(~6.6MiB) into processes that never serve HTTP or never connect — the p2p /
consensus path reaches ``rpc.utils`` via ``state.state_transition`` ←
``consensus.poa`` ← ``main``.

The exception types are now resolved lazily: ``_http_exception()`` builds
the real ``fastapi.HTTPException`` inside the raise path (only reachable on
the RPC request path, where fastapi is already loaded) and
``_redis_error_types()`` resolves ``RedisError`` inside the except
expression. ``aitbc/__init__.py`` also stopped eagerly re-exporting the
middleware classes — they resolve through module ``__getattr__`` — which is
what actually keeps fastapi out of ``import aitbc.<submodule>`` chains.

Each check runs in a fresh subprocess because the pytest process itself may
already have the heavy modules in ``sys.modules`` — the pin is about what
*importing these modules* pulls in.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = Path(__file__).resolve().parents[1] / "src"


def _fresh_modules(statement: str) -> dict[str, bool]:
    """Import ``statement`` in a fresh interpreter; report heavy-module presence."""
    code = (
        "import sys, json;"
        f"{statement};"
        "print(json.dumps({"
        "'fastapi': 'fastapi' in sys.modules,"
        "'starlette': 'starlette' in sys.modules,"
        "'redis': 'redis' in sys.modules,"
        "'redis_asyncio': 'redis.asyncio' in sys.modules,"
        "'eth_keys': 'eth_keys' in sys.modules,"
        "'eth_utils': 'eth_utils' in sys.modules,"
        "'eth_hash': 'eth_hash' in sys.modules,"
        "}))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(_REPO_ROOT), str(_SRC), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert proc.returncode == 0, f"fresh import failed:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_rpc_utils_import_does_not_load_fastapi_or_redis() -> None:
    mods = _fresh_modules("import aitbc_chain.rpc.utils")
    assert mods["fastapi"] is False
    assert mods["starlette"] is False
    assert mods["redis"] is False
    assert mods["redis_asyncio"] is False


def test_p2p_consensus_path_does_not_load_fastapi() -> None:
    """state_transition ← poa ← consensus is the p2p/consensus import chain."""
    mods = _fresh_modules("import aitbc_chain.state.state_transition")
    assert mods["fastapi"] is False
    assert mods["starlette"] is False
    assert mods["eth_keys"] is False
    assert mods["eth_utils"] is False
    assert mods["eth_hash"] is False
    # NOTE: ``redis`` legitimately remains True here — state_transition
    # instantiates ``aitbc.caching.RedisCache`` at module level, which opens
    # a real client on import. That is a runtime connect, not an
    # exception-only import, and is out of scope for #3884.


def test_redis_exception_sites_do_not_load_redis() -> None:
    """Modules whose only redis need was exception types must stay redis-free."""
    for module in (
        "aitbc_chain.chain_sync",
        "aitbc_chain.network.hub_manager",
        "aitbc_chain.gossip.backends.broadcast",
        "aitbc_chain.lease_tracker",
    ):
        mods = _fresh_modules(f"import {module}")
        assert mods["redis"] is False, f"{module} pulled redis into sys.modules"
        assert mods["redis_asyncio"] is False, f"{module} pulled redis.asyncio into sys.modules"


def test_rpc_websocket_does_not_load_redis() -> None:
    """websocket.py legitimately imports fastapi (it is an RPC module) but
    its lease-validation except tuples must not drag in redis-py."""
    mods = _fresh_modules("import aitbc_chain.rpc.websocket")
    assert mods["redis"] is False
    assert mods["redis_asyncio"] is False
