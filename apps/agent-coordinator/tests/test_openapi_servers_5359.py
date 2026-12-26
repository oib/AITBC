"""#5359: the published openapi.json must carry a servers entry naming the
real public base so consumers can construct working URLs.

Both spec path families (/v1/* and /api/v1/agent/*) forward verbatim
through the api-gateway v2 service-qualified surface, so the correct base
is /api/v2/agent-coordinator — relative, host-independent.
"""

from __future__ import annotations

import os
import sys
import unittest.mock

import pytest

pytest.importorskip("fastapi")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _build_app():
    # settings/env-dependent import: build inside a controlled env
    from agent_app.main import create_app

    return create_app()


def test_openapi_carries_servers_entry():
    app = _build_app()
    spec = app.openapi()
    servers = spec.get("servers")
    assert servers, "spec must carry a servers entry — consumers cannot construct URLs without it"
    assert servers[0]["url"] == "/api/v2/agent-coordinator"


def test_openapi_server_url_env_override():
    with unittest.mock.patch.dict(os.environ, {"AGENT_OPENAPI_SERVER_URL": "/custom/base"}):
        app = _build_app()
        spec = app.openapi()
        assert spec["servers"][0]["url"] == "/custom/base"


def test_openapi_paths_unchanged_families():
    """The servers entry is the whole fix: paths stay verbatim-upstream —
    both families must still be present and unprefixed-rewritten."""
    app = _build_app()
    spec = app.openapi()
    paths = list(spec["paths"].keys())
    assert any(p.startswith("/v1/") for p in paths), "v1 family missing"
    assert any(p.startswith("/api/v1/agent/") for p in paths), "agent-api family missing"
