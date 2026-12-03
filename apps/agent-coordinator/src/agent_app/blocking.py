"""Dedicated bounded executor for blocking sqlite/RPC work (#3905).

``routers/tasks.py`` offloads ~20 blocking calls per request (sqlite
escrow ops, chain RPC status probes) via ``asyncio.to_thread`` — which
lands on the *shared* default executor sized ``min(32, cpu+4)``. A
request burst there starves every other ``to_thread`` caller in the
process, including the lifespan sweep loops. Route agent-coordinator
blocking work through this bounded pool instead: it caps concurrency
and isolates the burst from the default executor.
"""

import asyncio
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_R = TypeVar("_R")

# Mirrors the exchange app's _HANDLER_POOL convention: small bounded pool,
# env-tunable, named threads for fleet debugging.
_IO_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(os.environ.get("AGENT_COORDINATOR_IO_WORKERS", "8")),
    thread_name_prefix="agent-coord-io",
)


async def run_blocking[**P, R](fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """Run ``fn`` on the dedicated bounded pool instead of the default executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_IO_EXECUTOR, lambda: fn(*args, **kwargs))


def shutdown_io_executor() -> None:
    """Stop accepting new blocking work at shutdown.

    ``cancel_futures`` drops queued-but-unstarted calls (their awaiters
    see CancelledError); running threads are left to finish — they are
    daemon workers and must not stall lifespan teardown on a hung RPC.
    """
    _IO_EXECUTOR.shutdown(wait=False, cancel_futures=True)
