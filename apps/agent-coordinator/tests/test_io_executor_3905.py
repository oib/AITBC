"""#3905 MEM-EXECUTOR-SATURATION-1: tasks.py blocking work leaves the
default executor.

``routers/tasks.py`` made ~25 ``asyncio.to_thread`` calls per request —
sqlite escrow ops plus chain RPC probes — all landing on the shared
default executor (``min(32, cpu+4)``). A request burst starved every
other ``to_thread`` caller in the process, including the lifespan sweep
loops. The calls now go through ``agent_app.blocking.run_blocking`` — a
dedicated bounded ``ThreadPoolExecutor``.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor


from agent_app import blocking
from agent_app.routers import tasks as tasks_mod


def test_pool_is_bounded_thread_pool_executor() -> None:
    assert isinstance(blocking._IO_EXECUTOR, ThreadPoolExecutor)
    # Default 8 workers, env-tunable — far below the shared default
    # executor's min(32, cpu+4) so a burst cannot starve co-located loops.
    assert blocking._IO_EXECUTOR._max_workers == 8


def test_run_blocking_returns_result_and_uses_named_pool_thread() -> None:
    seen: dict[str, str] = {}

    def work(x: int) -> int:
        seen["thread"] = threading.current_thread().name
        return x * 2

    result = asyncio.run(blocking.run_blocking(work, 21))

    assert result == 42
    assert seen["thread"].startswith("agent-coord-io")


def test_run_blocking_does_not_touch_default_executor() -> None:
    """The shared default executor must stay free for sweeps/lifespan."""

    def explode() -> None:
        raise AssertionError("default executor must not be used")

    # If run_blocking secretly used asyncio.to_thread this patch would fire.
    import asyncio as aio

    orig = aio.to_thread
    aio.to_thread = explode  # type: ignore[assignment]
    try:
        result = asyncio.run(blocking.run_blocking(lambda: "ok"))
    finally:
        aio.to_thread = orig  # type: ignore[assignment]
    assert result == "ok"


def test_tasks_router_has_no_to_thread_calls() -> None:
    """Source pin: the hot router must not regress to the default executor."""
    import inspect

    src = inspect.getsource(tasks_mod)
    assert "asyncio.to_thread" not in src
    assert src.count("await run_blocking(") >= 20


def test_shutdown_is_wired_into_lifespan_and_cancels_queued() -> None:
    import inspect

    from agent_app import lifespan as lifespan_mod

    shutdown_src = inspect.getsource(blocking.shutdown_io_executor)
    assert "cancel_futures=True" in shutdown_src
    assert "shutdown_io_executor()" in inspect.getsource(lifespan_mod)
