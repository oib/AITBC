"""#3857: gossip backend modules are imported lazily (MEM-GOSSIP-LAZY-IMPORTS-1).

``aitbc_chain.gossip.broker`` used to import all five backend modules at
top level, so every blockchain-node/rpc process paid for ``websockets``
(~1-3 MiB) and ``redis`` (~2-4 MiB) even when the configured backend was
in-memory. The backend classes are now resolved at ``create_backend()`` /
``_backend_for_chain()`` call time; this pin asserts a fresh interpreter
that imports only the broker (or the app shell) does not pull either
heavy library into ``sys.modules``.

``redis`` legitimately remains for ``aitbc_chain.app`` because
``rpc.websocket``/``chain_sync``/``hub_manager`` import
``redis.exceptions`` for their own Redis paths — that is out of scope for
this change, so the app-level assertion covers ``websockets`` only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"


def _fresh_modules(statement: str) -> dict[str, bool]:
    """Import ``statement`` in a fresh interpreter; report heavy-module presence."""
    code = (
        "import sys, json;"
        f"{statement};"
        "print(json.dumps({"
        "'websockets': 'websockets' in sys.modules,"
        "'redis': 'redis' in sys.modules,"
        "'redis_asyncio': 'redis.asyncio' in sys.modules,"
        "}))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_SRC) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, f"fresh import failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_broker_import_does_not_load_websockets_or_redis() -> None:
    mods = _fresh_modules("import aitbc_chain.gossip.broker")
    assert mods["websockets"] is False
    assert mods["redis"] is False
    assert mods["redis_asyncio"] is False


def test_app_import_does_not_load_websockets() -> None:
    mods = _fresh_modules("import aitbc_chain.app")
    assert mods["websockets"] is False
