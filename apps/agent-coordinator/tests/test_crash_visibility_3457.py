"""#3457: crash-looping agent-coordinator must leave a traceback in the journal.

``uvicorn.run(log_level="critical")`` suppressed lifespan startup failures and
unhandled ASGI tracebacks, and the app's own 500 handler + observability
middleware logged the exception message with no ``exc_info`` — a crash-looping
coordinator left only 'Starting AITBC Agent Coordinator...' in the journal.

Pins: uvicorn runs at ``warning`` with ``access_log`` still off, and both error
paths carry ``exc_info`` (compact one-line journal entry via JournalFormatter,
full traceback via StructuredFormatter file output).
"""

from __future__ import annotations

import logging
import os
import runpy
import sys
from pathlib import Path

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import uvicorn  # noqa: E402
import aitbc.aitbc_logging as aitbc_logging  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app import main as agent_main  # noqa: E402
from agent_app.exceptions import register_exception_handlers  # noqa: E402
from agent_app.middleware import ObservabilityASGIMiddleware  # noqa: E402


def test_uvicorn_runs_at_warning_access_log_still_off(monkeypatch):
    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen["args"] = args
        seen.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setattr(agent_main.settings, "host", "127.0.0.1")
    agent_main.main()
    assert seen["log_level"] == "warning"
    assert seen["access_log"] is False


def _app_with_boom() -> FastAPI:
    app = FastAPI()

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaput")

    register_exception_handlers(app)
    return app


def test_500_handler_logs_exc_info(caplog):
    with caplog.at_level(logging.ERROR, logger="agent_app.exceptions"):
        TestClient(_app_with_boom(), raise_server_exceptions=False).get("/boom")
    records = [r for r in caplog.records if "Internal server error" in r.getMessage()]
    assert records, "500 handler did not log"
    assert all(r.exc_info for r in records), "500 handler lost the traceback"


def test_observability_middleware_logs_exc_info(caplog):
    app = _app_with_boom()
    app.add_middleware(ObservabilityASGIMiddleware)
    with caplog.at_level(logging.ERROR, logger="agent_app.middleware"):
        TestClient(app, raise_server_exceptions=False).get("/boom")
    records = [r for r in caplog.records if "unhandled" in r.getMessage()]
    assert records, "observability middleware did not log the unhandled error"
    assert all(r.exc_info for r in records), "middleware lost the traceback"


def test_explicit_bind_host_overrides_unsafe_settings(monkeypatch):
    hosts = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: hosts.append(kw["host"]))
    monkeypatch.setattr(agent_main.settings, "host", "0.0.0.0")

    agent_main.main(bind_host="127.0.0.1")

    assert hosts == ["127.0.0.1"]


def test_unsafe_settings_host_fails_closed_without_launch(monkeypatch):
    hosts = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: hosts.append(kw["host"]))
    monkeypatch.setattr(agent_main.settings, "host", "0.0.0.0")

    with pytest.raises(SystemExit, match="require --allow-non-loopback"):
        agent_main.main()

    assert hosts == []


def test_non_loopback_bind_requires_explicit_allow_flag(monkeypatch):
    hosts = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: hosts.append(kw["host"]))

    agent_main.main(bind_host="0.0.0.0", allow_non_loopback=True)

    assert hosts == ["0.0.0.0"]


def test_wrapper_forwards_execstart_cli_pin(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "aitbc-agent-coordinator-wrapper.py"
    captured = []
    original_path = sys.path[:]

    def fake_execvpe(file, args, env):
        captured.append((file, args, env))

    monkeypatch.setattr(aitbc_logging, "configure_logging", lambda *a, **kw: None)
    monkeypatch.setattr(os, "execvpe", fake_execvpe)
    monkeypatch.setattr(sys, "argv", [str(path), "--bind-host", "127.0.0.1"])
    try:
        runpy.run_path(str(path))
    finally:
        sys.path[:] = original_path

    assert len(captured) == 1
    assert captured[0][1][-2:] == ["--bind-host", "127.0.0.1"]
