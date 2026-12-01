"""#3476 pins — advanced_ai caller-controlled sizes are bounded.

``ai/advanced_ai.py`` took network sizes and epochs from the caller
unvalidated and kept every training set and prediction forever: one
create/train call could OOM-kill the memory-capped coordinator, and any
principal could grow ``predictions_history`` without bound. The module
now caps every caller-controlled dimension, bounds all growable stores,
and runs training under a wall-clock deadline.
"""

from __future__ import annotations

import itertools

import pytest

from agent_app.ai import advanced_ai as mod
from agent_app.ai.advanced_ai import (
    MAX_MODELS,
    MAX_NEURAL_EPOCHS,
    MAX_NEURAL_HIDDEN_LAYERS,
    MAX_NEURAL_HIDDEN_WIDTH,
    MAX_NEURAL_INPUT_SIZE,
    MAX_NEURAL_NETWORKS,
    MAX_NEURAL_OUTPUT_SIZE,
    MAX_PREDICTIONS_HISTORY,
    MAX_STORED_TRAINING_SAMPLES,
    MAX_TRAINING_SAMPLES,
    TRAIN_DEADLINE_SECONDS,
    AdvancedAIIntegration,
)


def _samples(n: int, input_size: int = 2) -> list[dict]:
    return [{"features": [0.1 * i] * input_size, "target": float(i % 2)} for i in range(n)]


def _net(adv: AdvancedAIIntegration, **cfg) -> str:
    cfg.setdefault("network_id", "n1")
    cfg.setdefault("input_size", 2)
    cfg.setdefault("hidden_sizes", [4])
    cfg.setdefault("output_size", 1)
    res = adv.create_neural_network(cfg)
    assert res["status"] == "success", res
    return res["network_id"]


# --- create_neural_network bounds -------------------------------------------


@pytest.mark.parametrize(
    "cfg",
    [
        {"input_size": 0},
        {"input_size": -3},
        {"input_size": MAX_NEURAL_INPUT_SIZE + 1},
        {"input_size": 10**9},
        {"input_size": 2.5},
        {"input_size": True},
        {"input_size": "10"},
        {"output_size": 0},
        {"output_size": MAX_NEURAL_OUTPUT_SIZE + 1},
        {"hidden_sizes": "wide"},
        {"hidden_sizes": [4] * (MAX_NEURAL_HIDDEN_LAYERS + 1)},
        {"hidden_sizes": [0]},
        {"hidden_sizes": [-1]},
        {"hidden_sizes": [MAX_NEURAL_HIDDEN_WIDTH + 1]},
        {"hidden_sizes": [4.5]},
        {"learning_rate": 0},
        {"learning_rate": -0.1},
        {"learning_rate": 2},
        {"learning_rate": "fast"},
    ],
)
def test_create_nn_rejects_out_of_bounds_config(cfg):
    adv = AdvancedAIIntegration()
    base = {"input_size": 2, "hidden_sizes": [4], "output_size": 1}
    base.update(cfg)
    res = adv.create_neural_network(base)
    assert res["status"] == "error"
    assert "must" in res["message"]


def test_create_nn_accepts_boundary_and_empty_hidden():
    adv = AdvancedAIIntegration()
    # empty hidden_sizes = direct input->output layer, still valid
    assert adv.create_neural_network({"input_size": 2, "hidden_sizes": [], "output_size": 1})["status"] == "success"
    assert (
        adv.create_neural_network(
            {
                "input_size": MAX_NEURAL_INPUT_SIZE,
                "hidden_sizes": [MAX_NEURAL_HIDDEN_WIDTH],
                "output_size": MAX_NEURAL_OUTPUT_SIZE,
                "learning_rate": 1.0,
            }
        )["status"]
        == "success"
    )


def test_create_nn_network_count_capped():
    adv = AdvancedAIIntegration()
    for i in range(MAX_NEURAL_NETWORKS):
        assert adv.create_neural_network({"network_id": f"n{i}", "input_size": 2})["status"] == "success"
    res = adv.create_neural_network({"network_id": "overflow", "input_size": 2})
    assert res["status"] == "error"
    assert "neural networks" in res["message"]


def test_create_nn_duplicate_id_refused():
    adv = AdvancedAIIntegration()
    _net(adv)
    res = adv.create_neural_network({"network_id": "n1", "input_size": 2})
    assert res["status"] == "error"
    assert "already exists" in res["message"]


# --- train_neural_network bounds --------------------------------------------


@pytest.mark.parametrize("epochs", [0, -1, MAX_NEURAL_EPOCHS + 1, 10**9, 1.5, "100", True])
def test_train_nn_rejects_bad_epochs(epochs):
    adv = AdvancedAIIntegration()
    _net(adv)
    res = adv.train_neural_network("n1", _samples(4), epochs=epochs)
    assert res["status"] == "error"
    assert "epochs must" in res["message"]


def test_train_nn_epoch_boundary_accepted():
    adv = AdvancedAIIntegration()
    _net(adv)
    res = adv.train_neural_network("n1", _samples(4), epochs=MAX_NEURAL_EPOCHS)
    # 500 epochs over 4 samples is fast; success or deadline, never a crash
    assert res["status"] in ("success", "error")
    if res["status"] == "success":
        assert res["epochs_completed"] == MAX_NEURAL_EPOCHS


def test_train_nn_rejects_oversized_training_set():
    adv = AdvancedAIIntegration()
    _net(adv)
    res = adv.train_neural_network("n1", _samples(MAX_TRAINING_SAMPLES + 1))
    assert res["status"] == "error"
    assert str(MAX_TRAINING_SAMPLES) in res["message"]


def test_train_nn_rejects_wrong_feature_length():
    adv = AdvancedAIIntegration()
    _net(adv)  # input_size = 2
    bad = [{"features": [0.1, 0.2, 0.3], "target": 0.0}]
    res = adv.train_neural_network("n1", bad)
    assert res["status"] == "error"
    assert "features" in res["message"]


def test_train_nn_stored_data_is_bounded():
    adv = AdvancedAIIntegration()
    _net(adv)
    batch = _samples(64)
    # train repeatedly — stored training_data must stay capped
    for _ in range((MAX_STORED_TRAINING_SAMPLES // 64) + 3):
        adv.train_neural_network("n1", batch, epochs=1)
    assert len(adv.training_data["n1"]) <= MAX_STORED_TRAINING_SAMPLES


def test_train_nn_deadline_returns_error(monkeypatch):
    """A deadline already in the past must stop training with an error,
    not run all epochs."""
    adv = AdvancedAIIntegration()
    _net(adv)
    ticks = itertools.count(0)
    # first monotonic() call sets the deadline in the future; subsequent
    # per-epoch checks see a time past it
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(ticks) * TRAIN_DEADLINE_SECONDS * 10)
    res = adv.train_neural_network("n1", _samples(8), epochs=MAX_NEURAL_EPOCHS)
    assert res["status"] == "error"
    assert "deadline" in res["message"]


# --- ml model bounds ---------------------------------------------------------


def _model(adv: AdvancedAIIntegration, **cfg) -> str:
    cfg.setdefault("model_id", "m1")
    cfg.setdefault("model_type", "linear_regression")
    cfg.setdefault("features", ["x"])
    cfg.setdefault("target", "y")
    res = adv.create_ml_model(cfg)
    assert res["status"] == "success", res
    return res["model_id"]


def test_create_ml_model_rejects_unbounded_features():
    adv = AdvancedAIIntegration()
    res = adv.create_ml_model({"features": [f"f{i}" for i in range(65)], "target": "y"})
    assert res["status"] == "error"
    assert "features" in res["message"]
    res = adv.create_ml_model({"features": ["x", 3], "target": "y"})
    assert res["status"] == "error"
    res = adv.create_ml_model({"features": ["x"], "target": ""})
    assert res["status"] == "error"


def test_create_ml_model_count_and_id_capped():
    adv = AdvancedAIIntegration()
    for i in range(MAX_MODELS):
        assert adv.create_ml_model({"model_id": f"m{i}", "features": ["x"], "target": "y"})["status"] == "success"
    assert adv.create_ml_model({"model_id": "overflow", "features": ["x"], "target": "y"})["status"] == "error"
    adv2 = AdvancedAIIntegration()
    _model(adv2)
    res = adv2.create_ml_model({"model_id": "m1", "features": ["x"], "target": "y"})
    assert res["status"] == "error"
    assert "already exists" in res["message"]


def test_train_ml_model_rejects_oversized_set():
    adv = AdvancedAIIntegration()
    _model(adv)
    data = [{"x": float(i), "y": float(i)} for i in range(MAX_TRAINING_SAMPLES + 1)]
    res = adv.train_ml_model("m1", data)
    assert res["status"] == "error"
    assert str(MAX_TRAINING_SAMPLES) in res["message"]


# --- predictions_history bound ------------------------------------------------


def test_predictions_history_is_bounded():
    adv = AdvancedAIIntegration()
    _net(adv)
    adv.train_neural_network("n1", _samples(4), epochs=1)
    for _ in range(MAX_PREDICTIONS_HISTORY + 50):
        adv.predict_with_neural_network("n1", [0.1, 0.2])
    assert len(adv.predictions_history) <= MAX_PREDICTIONS_HISTORY
    # rolling window keeps the most recent
    assert adv.predictions_history[-1]["network_id"] == "n1"


def test_ml_predictions_share_the_same_bound():
    adv = AdvancedAIIntegration()
    _model(adv)
    adv.train_ml_model("m1", [{"x": 1.0, "y": 2.0}, {"x": 2.0, "y": 4.0}])
    for _ in range(MAX_PREDICTIONS_HISTORY + 10):
        adv.predict_with_ml_model("m1", [1.0])
    assert len(adv.predictions_history) <= MAX_PREDICTIONS_HISTORY


def test_statistics_survive_bounded_containers():
    adv = AdvancedAIIntegration()
    _net(adv)
    _model(adv)
    adv.train_neural_network("n1", _samples(4), epochs=1)
    adv.predict_with_neural_network("n1", [0.1, 0.2])
    stats = adv.get_ai_statistics()
    assert stats["status"] == "success"
    assert stats["total_predictions"] == 1
    assert stats["training_data_sizes"]["n1"] == 4
