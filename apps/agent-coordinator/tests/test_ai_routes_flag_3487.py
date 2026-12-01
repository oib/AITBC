"""Pins for #3487 — /v1/ai simulated surface behind a default-off flag.

The ai/ modules mounted on public /v1/ai are simulations nothing consumes
(hard-coded 0.85/0.82 accuracies, fabricated last_adaptation) and answered
errors — "Network not found", bad input, raw ``str(e)`` — as HTTP 200, while
``epochs<=0`` ended in an unhandled 500.

Fix: ``AGENT_AI_ROUTES_ENABLED`` (default off) gates the whole router to 404
and the /advanced-features/status echo reports the features ``disabled``;
while enabled, module ``{"status": "error"}`` results map to real HTTP
statuses and exception text never reaches the response.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.ai.advanced_ai import AdvancedAIIntegration
from agent_app.config import settings
from agent_app.routers import ai as ai_router
from agent_app.routers import consensus as consensus_router

OPERATOR_HEADERS = {"X-Api-Key": "op-key-3487"}

_ALL_AI_ROUTES = [
    ("GET", "/v1/ai/statistics", None),
    ("GET", "/v1/ai/learning/statistics", None),
    ("POST", "/v1/ai/learning/experience", {"json": {"context": {}, "action": "a"}}),
    ("POST", "/v1/ai/learning/predict?action=a", {"json": {"context": {}}}),
    ("POST", "/v1/ai/learning/recommend", {"json": {"context": {}, "available_actions": ["a"]}}),
    ("POST", "/v1/ai/neural-network/create", {"json": {"input_size": 2}}),
    ("POST", "/v1/ai/neural-network/net-1/train", {"json": [{"features": [0, 0], "target": 0}]}),
    ("POST", "/v1/ai/neural-network/net-1/predict", {"json": [0.0, 0.0]}),
    ("POST", "/v1/ai/ml-model/create", {"json": {"model_type": "linear_regression"}}),
    ("POST", "/v1/ai/ml-model/m1/train", {"json": [{"x": 1, "y": 2}]}),
    ("POST", "/v1/ai/ml-model/m1/predict", {"json": [1.0]}),
]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("COORDINATOR_API_KEY", "op-key-3487")
    app = FastAPI()
    app.include_router(ai_router.router, prefix="/v1")
    return TestClient(app)


def _set_flag(monkeypatch, enabled: bool) -> None:
    monkeypatch.setattr(settings, "agent_ai_routes_enabled", enabled)


@pytest.mark.parametrize("method,path,kwargs", _ALL_AI_ROUTES)
def test_flag_off_404s_every_ai_route(client, monkeypatch, method, path, kwargs):
    """Default off: the whole surface 404s — even for a valid operator key,
    the routes are hidden as if unmounted."""
    _set_flag(monkeypatch, False)
    resp = client.request(method, path, headers=OPERATOR_HEADERS, **(kwargs or {}))
    assert resp.status_code == 404, f"{method} {path} -> {resp.status_code}"


def test_flag_on_success_passthrough(client, monkeypatch):
    _set_flag(monkeypatch, True)
    stub = MagicMock()
    stub.get_ai_statistics = MagicMock(return_value={"status": "success", "total_models": 3})
    monkeypatch.setattr(ai_router, "ai_integration", stub)
    resp = client.get("/v1/ai/statistics", headers=OPERATOR_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["total_models"] == 3


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Network not found", 404),
        ("Model not found", 404),
        ("Model not trained", 409),
        ("Performance model not available", 409),
        ("epochs must be positive", 400),
        ("features must match the network input size", 400),
        ("Unsupported model type: x", 400),
        ("No available actions provided", 400),
        ("internal error", 500),
    ],
)
def test_error_results_map_to_http_status(client, monkeypatch, message, expected):
    _set_flag(monkeypatch, True)
    stub = MagicMock()
    stub.predict_with_neural_network = MagicMock(return_value={"status": "error", "message": message})
    monkeypatch.setattr(ai_router, "ai_integration", stub)
    resp = client.post(
        "/v1/ai/neural-network/net-1/predict",
        headers=OPERATOR_HEADERS,
        json=[0.0],
    )
    assert resp.status_code == expected, f"{message!r} -> {resp.status_code}"


def test_internal_error_never_leaks_exception_text(client, monkeypatch):
    _set_flag(monkeypatch, True)
    stub = MagicMock()
    stub.predict_with_neural_network = MagicMock(return_value={"status": "error", "message": "internal error"})
    monkeypatch.setattr(ai_router, "ai_integration", stub)
    resp = client.post(
        "/v1/ai/neural-network/net-1/predict",
        headers=OPERATOR_HEADERS,
        json=[0.0],
    )
    assert resp.status_code == 500
    assert "internal error" in resp.json()["detail"]
    assert "Traceback" not in resp.text and "line " not in resp.json()["detail"]


def test_unexpected_exception_is_generic_500(client, monkeypatch):
    _set_flag(monkeypatch, True)
    stub = MagicMock()
    stub.predict_with_neural_network = MagicMock(side_effect=RuntimeError("secret internals"))
    monkeypatch.setattr(ai_router, "ai_integration", stub)
    resp = client.post(
        "/v1/ai/neural-network/net-1/predict",
        headers=OPERATOR_HEADERS,
        json=[0.0],
    )
    assert resp.status_code == 500
    assert "secret internals" not in resp.text


def test_epochs_zero_is_client_error_not_500():
    """Module level: epochs<=0 used to fall through the training loop into
    an unbound-name crash. Now a clean error dict the router maps to 400."""
    adv = AdvancedAIIntegration()
    adv.create_neural_network({"network_id": "n1", "input_size": 2, "hidden_sizes": [], "output_size": 1})
    result = adv.train_neural_network("n1", [{"features": [0.0, 0.0], "target": 0.0}], epochs=0)
    assert result["status"] == "error"
    assert "must be" in result["message"]


def test_empty_training_data_is_client_error():
    adv = AdvancedAIIntegration()
    adv.create_neural_network({"network_id": "n2", "input_size": 2, "hidden_sizes": [], "output_size": 1})
    result = adv.train_neural_network("n2", [], epochs=10)
    assert result["status"] == "error"
    assert "non-empty" in result["message"]


def test_module_errors_carry_no_exception_text():
    """Except-path returns say 'internal error' — str(e) stays in the log."""
    adv = AdvancedAIIntegration()
    adv.create_neural_network({"network_id": "n3", "input_size": 2, "hidden_sizes": [], "output_size": 1})
    # Missing 'target' forces the except path (KeyError) — #3476's sample
    # validation checks 'features' shape first, so 'bogus' now 400s earlier.
    result = adv.train_neural_network("n3", [{"features": [0.0, 0.0]}], epochs=1)
    assert result == {"status": "error", "message": "internal error"}


def test_consensus_echo_reports_disabled(monkeypatch):
    _set_flag(monkeypatch, False)
    monkeypatch.setattr(consensus_router, "authorize_any_principal", lambda *a, **k: None)
    monkeypatch.setattr(
        consensus_router,
        "distributed_consensus",
        MagicMock(get_consensus_statistics=MagicMock(return_value={"active_nodes": 1})),
    )
    out = consensus_router.get_advanced_features_status(request=None, principal=None)
    assert out["features"]["realtime_learning"] == {"status": "disabled"}
    assert out["features"]["advanced_ai"] == {"status": "disabled"}
    # #3462: consensus is simulated (self-registered nodes, no real network
    # consumer) — the echo must not claim "active".
    assert out["features"]["distributed_consensus"]["status"] == "simulated"


def test_consensus_echo_reports_active_when_enabled(monkeypatch):
    _set_flag(monkeypatch, True)
    monkeypatch.setattr(consensus_router, "authorize_any_principal", lambda *a, **k: None)
    monkeypatch.setattr(
        consensus_router,
        "distributed_consensus",
        MagicMock(get_consensus_statistics=MagicMock(return_value={"active_nodes": 1})),
    )
    learning_stub = MagicMock()
    learning_stub.get_learning_statistics = MagicMock(
        return_value={"total_experiences": 7, "learning_rate": 0.02, "models_count": 2}
    )
    ai_stub = MagicMock()
    ai_stub.get_ai_statistics = MagicMock(return_value={"total_models": 1, "total_neural_networks": 1, "total_predictions": 4})
    monkeypatch.setattr(consensus_router, "learning_system", learning_stub)
    monkeypatch.setattr(consensus_router, "ai_integration", ai_stub)
    out = consensus_router.get_advanced_features_status(request=None, principal=None)
    assert out["features"]["realtime_learning"]["status"] == "active"
    assert out["features"]["realtime_learning"]["experiences"] == 7
    assert out["features"]["advanced_ai"]["status"] == "active"
    assert out["features"]["advanced_ai"]["models"] == 1
    assert out["features"]["distributed_consensus"]["status"] == "simulated"
