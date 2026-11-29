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

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import uvicorn  # noqa: E402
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
