"""Tests for aitbc.async_tasks — task registry and fire-and-forget spawns (#1602)."""

import asyncio

import pytest

import aitbc.async_tasks as async_tasks
from aitbc.async_tasks import TaskRegistry, create_task_with_logging, get_global_registry


async def test_create_task_with_logging_registers_with_global_registry() -> None:
    """create_task_with_logging tasks must be visible to cancel_all (#1602)."""
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.sleep(3600)

    name = "test-1602-registered"
    task = create_task_with_logging(forever(), name=name)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert get_global_registry().get_status()[name] == "running"
    finally:
        await get_global_registry().cancel(name)
        get_global_registry()._tasks.pop(name, None)
    assert task.done()


async def test_global_registry_cancel_all_stops_logging_tasks() -> None:
    """The shutdown path (cancel_all) must reach create_task_with_logging spawns."""
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.sleep(3600)

    name = "test-1602-cancel-all"
    task = create_task_with_logging(forever(), name=name)
    await asyncio.wait_for(started.wait(), timeout=1)
    try:
        await get_global_registry().cancel_all(timeout=1)
        assert task.done()
    finally:
        get_global_registry()._tasks.pop(name, None)


async def test_track_prunes_done_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """track() must not grow the registry without bound for per-request spawns."""
    monkeypatch.setattr(async_tasks, "_TRACK_PRUNE_THRESHOLD", 6)
    registry = TaskRegistry()

    async def quick() -> int:
        return 1

    # Fill past the threshold with done tasks, then track a live one.
    for i in range(6):
        t = asyncio.create_task(quick())
        await t
        registry.track(t, name=f"done-{i}")
    assert len(registry._tasks) == 6

    blocker = asyncio.Event()

    async def pending() -> None:
        await blocker.wait()

    live = asyncio.create_task(pending())
    registry.track(live, name="live")
    assert len(registry._tasks) == 7

    # Next track call sees len > threshold and prunes the done entries.
    registry.track(asyncio.create_task(quick()), name="trigger")
    await asyncio.sleep(0)
    assert "live" in registry._tasks
    assert not any(n.startswith("done-") for n in registry._tasks)
    live.cancel()
    blocker.set()


async def test_track_same_name_tasks_all_reach_cancel_all_3111() -> None:
    """#3111: concurrent same-name runners (execute_workflow_async) must all
    be tracked — the second live task used to be left untracked and
    survived shutdown."""
    registry = TaskRegistry()
    blocker = asyncio.Event()

    async def runner() -> None:
        await blocker.wait()

    t1 = asyncio.create_task(runner(), name="execute_workflow_async")
    t2 = asyncio.create_task(runner(), name="execute_workflow_async")
    registry.track(t1, name="execute_workflow_async")
    registry.track(t2, name="execute_workflow_async")
    try:
        assert registry.get_status()["execute_workflow_async"] == "running"
        assert len(registry._tasks["execute_workflow_async"]) == 2
        await registry.cancel_all(timeout=1)
        assert t1.done() and t2.done()
    finally:
        blocker.set()
        for t in (t1, t2):
            if not t.done():
                t.cancel()


async def test_track_does_not_retain_done_tasks_same_name_3813() -> None:
    """#3813: high-frequency same-name spawns (mesh-gossip-publish:<peer>:<topic>)
    used to accumulate every done task forever — the prune keyed on distinct
    names, and a list with one live entry kept all its done tasks. Done tasks
    pin coroutine frames and message payloads."""
    registry = TaskRegistry()

    async def quick() -> int:
        return 1

    name = "mesh-gossip-publish:peer:topic"
    for _ in range(20):
        t = asyncio.create_task(quick())
        registry.track(t, name=name)
        await t
    # trigger one more prune cycle after the last task has completed
    tail = asyncio.create_task(quick())
    registry.track(tail, name=name)
    await tail
    assert len(registry._tasks[name]) <= 2


async def test_track_keeps_terminal_status_after_prune_3813() -> None:
    """#3813: pruning must keep the most recent done task per name so
    get_status() still reports completed/error/cancelled terminal states."""
    registry = TaskRegistry()

    async def quick() -> int:
        return 1

    name = "one-shot-worker"
    for _ in range(5):
        t = asyncio.create_task(quick())
        registry.track(t, name=name)
        await t
    tail = asyncio.create_task(quick())
    registry.track(tail, name=name)
    await tail
    assert registry.get_status()[name] == "completed"


async def test_track_never_prunes_live_tasks_3813() -> None:
    """#3813 interacting with #3111: pruning must only ever drop DONE tasks —
    every live same-name task stays tracked so cancel_all reaches it."""
    registry = TaskRegistry()
    blocker = asyncio.Event()

    async def runner() -> None:
        await blocker.wait()

    async def quick() -> int:
        return 1

    name = "execute_workflow_async"
    done1 = asyncio.create_task(quick())
    registry.track(done1, name=name)
    await done1
    lives = [asyncio.create_task(runner()) for _ in range(3)]
    for t in lives:
        registry.track(t, name=name)
    try:
        kept = registry._tasks[name]
        assert sum(1 for t in kept if not t.done()) == 3
        assert all(t in kept for t in lives)
    finally:
        blocker.set()
        for t in lives:
            if not t.done():
                t.cancel()
