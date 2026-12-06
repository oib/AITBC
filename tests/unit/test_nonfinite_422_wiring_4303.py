"""#4303 wiring pin: every production FastAPI app installs the JSON-safe
``RequestValidationError`` handler so a literal ``Infinity``/``NaN`` in a JSON
body answers 422 instead of 500.

The behavioral pin for the public RPC lives at
``apps/blockchain-node/tests/test_nonfinite_422_4303.py``; agent-coordinator's
equivalent is ``apps/agent-coordinator/tests/test_nan_validation_1676.py``.
coordinator-api keeps its own richer ``ErrorResponse``-shaped handler, which
drops ``input``/``ctx`` and is therefore already JSON-safe — it is pinned
separately below.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# app main module -> must contain both the import and a call on its app object
WIRED_APPS = {
    "apps/blockchain-node/src/aitbc_chain/app.py": "register_request_validation_error_handler(app)",
    "apps/blockchain-node/src/aitbc_chain/sync_manager_http.py": "register_request_validation_error_handler(app)",
    "apps/api-gateway/src/api_gateway/main.py": "register_request_validation_error_handler(app)",
    "apps/blockchain-event-bridge/src/blockchain_event_bridge/main.py": "register_request_validation_error_handler(app)",
    "apps/blockchain-explorer/main.py": "register_request_validation_error_handler(app)",
    "apps/edge/src/aitbc_edge/main.py": "register_request_validation_error_handler(app)",
    "apps/ffmpeg/main.py": "register_request_validation_error_handler(app)",
    "apps/governance/src/governance_service/main.py": "register_request_validation_error_handler(app)",
    "apps/gpu/src/gpu_service/main.py": "register_request_validation_error_handler(app)",
    "apps/hermes_agent/main.py": "register_request_validation_error_handler(app)",
    "apps/memory/src/memory_app/main.py": "register_request_validation_error_handler(app)",
    "apps/monitoring-service/src/monitoring_service/main.py": "register_request_validation_error_handler(app)",
    "apps/ollama_gate/main.py": "register_request_validation_error_handler(app)",
    "apps/whisper/main.py": "register_request_validation_error_handler(app)",
    # installed inside create_app() in agent_app/exceptions.py, called by main
    "apps/agent-coordinator/src/agent_app/exceptions.py": "register_request_validation_error_handler(app)",
    "apps/pool-hub/src/poolhub/app/main.py": "register_request_validation_error_handler(app)",
    "apps/trading/src/trading_service/main.py": "register_request_validation_error_handler(app)",
    "apps/market/src/market_service/main.py": "register_request_validation_error_handler(app)",
    "apps/exchange/simple_exchange/main.py": "register_request_validation_error_handler(app)",
    "apps/wallet/src/wallet_app/main.py": "register_request_validation_error_handler(app)",
}


def test_every_production_app_wires_the_json_safe_422_handler():
    missing = []
    for rel, call in WIRED_APPS.items():
        src = (ROOT / rel).read_text()
        if "register_request_validation_error_handler" not in src or call not in src:
            missing.append(rel)
    assert not missing, f"apps missing the JSON-safe 422 handler wiring: {missing}"


def test_no_production_app_left_unwired():
    """Guard the guard: a new FastAPI app main must join WIRED_APPS or this
    fails, so the #4303 coverage cannot silently shrink."""
    covered = set(WIRED_APPS)
    # coordinator-api intentionally absent: its custom handler is JSON-safe
    # (pinned below); everything else with FastAPI( must be in WIRED_APPS.
    mains = set()
    for path in ROOT.glob("apps/**/main.py"):
        if "__pycache__" in path.parts or "/tests/" in str(path) or "/examples/" in str(path):
            continue
        if "FastAPI(" in path.read_text(errors="replace"):
            mains.add(str(path.relative_to(ROOT)))
    # src-layout apps keep main.py under src/<pkg>/ — glob covers those too.
    # agent-coordinator's main.py delegates to register_exception_handlers()
    # (agent_app/exceptions.py, already in WIRED_APPS); coordinator-api keeps
    # its own JSON-safe handler (pinned separately).
    delegated = {"apps/agent-coordinator/src/agent_app/main.py"}
    uncovered = sorted(m for m in mains if m not in covered and "coordinator-api" not in m and m not in delegated)
    assert not uncovered, f"FastAPI app mains not covered by the 422 wiring pin: {uncovered}"


def test_coordinator_api_custom_handler_stays_json_safe():
    """coordinator-api keeps its ErrorResponse-shaped handler; it must keep
    dropping ``input``/``ctx`` — echoing them is the #1676 500 bug."""
    src = (ROOT / "apps/coordinator-api/src/coordinator_api/main.py").read_text()
    m = re.search(r"def validation_error_handler.*?(?=\n    @app\.|\ndef |\Z)", src, re.S)
    assert m, "coordinator-api validation_error_handler not found"
    body = m.group(0)
    assert "RequestValidationError" in src
    assert 'error["msg"]' in body or 'error["type"]' in body
    assert "input" not in body and '"ctx"' not in body and '["ctx"]' not in body
