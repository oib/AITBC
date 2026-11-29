"""#3467 pins — hygiene: off-loop lifespan I/O, single app build, stub removal.

Three audit arms:

1. ``expire_old_requests`` ran its SQLite session work and
   ``sweep_stale_assignments`` ran ``expire_stale_assignments`` (a sync
   ``_persist_assignment`` write per expired row) directly on the event
   loop. The DB legs now run via ``asyncio.to_thread`` — with the balancer
   scan kept on-loop because it mutates balancer state (#3477 rule).
2. ``main()`` passed the ``"agent_app.main:app"`` import string to
   ``uvicorn.run``, so uvicorn re-imported the module and built a second
   app (second ``create_app()``, second ``configure_logging()``, leaked
   file handler). It now passes the already-built ``app`` object unless
   ``UVICORN_RELOAD`` needs the string.
3. Dead surface removed: stub ``monitor``/``swarm`` routers unmounted
   (``monitor.py`` deleted, ``swarm.py`` kept only for its pinned models),
   and the unused ``settings.workers`` / ``"workers"`` config keys dropped.
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402

from agent_app import lifespan, state  # noqa: E402
from agent_app.config import ConfigUtils, EnvironmentConfig, Settings  # noqa: E402
from agent_app.routers import ROUTERS  # noqa: E402
from agent_app.routing.load_balancer import LoadBalancer, TaskAssignment  # noqa: E402


class TestOffLoopLifespanIo:
    async def test_expire_old_requests_runs_db_leg_via_to_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[object] = []
        real_to_thread = asyncio.to_thread

        async def spy_to_thread(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(fn)
            return await real_to_thread(fn, *args, **kwargs)

        class _Done(Exception):
            pass

        real_sleep = asyncio.sleep

        async def break_after_first(seconds: float) -> None:
            if seconds > 100:
                raise _Done
            await real_sleep(0)

        monkeypatch.setattr(lifespan, "_expire_old_requests_once", lambda: 0)
        monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
        monkeypatch.setattr(asyncio, "sleep", break_after_first)
        with pytest.raises(_Done):
            await lifespan.expire_old_requests()
        assert calls == [lifespan._expire_old_requests_once]

    async def test_sweep_stale_assignments_persists_via_to_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[object] = []
        real_to_thread = asyncio.to_thread

        async def spy_to_thread(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(fn)
            return await real_to_thread(fn, *args, **kwargs)

        class _Done(Exception):
            pass

        real_sleep = asyncio.sleep

        async def break_after_first(seconds: float) -> None:
            if seconds > 10:
                raise _Done
            await real_sleep(0)

        assignment = TaskAssignment(
            task_id="t-1",
            agent_id="agent-1",
            assigned_at=datetime.now(UTC) - timedelta(hours=2),
        )
        fake_lb = AsyncMock()
        fake_lb.expire_stale_assignments_deferred = lambda: (["t-1"], [assignment])
        persisted: list[list[TaskAssignment]] = []
        fake_lb.persist_assignments = lambda items: persisted.append(list(items))

        monkeypatch.setattr(state, "load_balancer", fake_lb)
        monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
        monkeypatch.setattr(asyncio, "sleep", break_after_first)
        with pytest.raises(_Done):
            await lifespan.sweep_stale_assignments()
        assert calls == [fake_lb.persist_assignments]
        assert persisted == [[assignment]]

    def test_deferred_expiry_defers_store_writes(self) -> None:
        """``expire_stale_assignments_deferred`` marks state but does not hit
        the store; ``persist_assignments`` performs the writes."""

        class _Store:
            def __init__(self) -> None:
                self.saved: list[TaskAssignment] = []

            def load_all(self) -> list[TaskAssignment]:
                return []

            def save(self, assignment: TaskAssignment) -> None:
                self.saved.append(assignment)

            def delete(self, task_id: str) -> None:
                pass

        store = _Store()
        lb = LoadBalancer(registry=AsyncMock(), assignment_store=store)  # type: ignore[arg-type]
        stale = TaskAssignment(
            task_id="t-stale",
            agent_id="agent-1",
            assigned_at=datetime.now(UTC) - timedelta(hours=2),
        )
        lb.task_assignments["t-stale"] = stale

        ids, pending = lb.expire_stale_assignments_deferred()
        assert ids == ["t-stale"]
        assert pending == [stale]
        assert stale.status == "timeout"
        assert store.saved == []

        lb.persist_assignments(pending)
        assert store.saved == [stale]


class TestSingleAppBuild:
    def test_main_passes_app_object_unless_reload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import agent_app.main as main_mod

        captured: dict[str, object] = {}

        def fake_run(target, **kwargs):  # type: ignore[no-untyped-def]
            captured["target"] = target
            captured["kwargs"] = kwargs

        monkeypatch.setattr(main_mod.uvicorn, "run", fake_run)
        monkeypatch.delenv("UVICORN_RELOAD", raising=False)

        main_mod.main()
        assert captured["target"] is main_mod.app
        assert isinstance(captured["target"], FastAPI)
        assert captured["kwargs"]["reload"] is False

        monkeypatch.setenv("UVICORN_RELOAD", "true")
        main_mod.main()
        assert captured["target"] == "agent_app.main:app"
        assert captured["kwargs"]["reload"] is True


class TestStubSurfaceRemoved:
    def test_monitor_router_file_and_mount_gone(self) -> None:
        assert importlib.util.find_spec("agent_app.routers.monitor") is None
        import agent_app.routers.swarm as swarm_mod  # noqa: PLC0415

        assert swarm_mod.router not in ROUTERS
        assert all(getattr(r, "prefix", "") != "/monitor" for r in ROUTERS)

    def test_workers_config_removed(self) -> None:
        assert not hasattr(Settings, "workers")
        for cfg in (
            EnvironmentConfig.get_development_config(),
            EnvironmentConfig.get_testing_config(),
            EnvironmentConfig.get_staging_config(),
            EnvironmentConfig.get_production_config(),
        ):
            assert "workers" not in cfg
        for name in ("agent_coordinator", "agent_registry", "task_distributor", "metrics", "health"):
            assert "workers" not in ConfigUtils.get_service_config(name)
