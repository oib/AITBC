"""
Advanced AI/ML Integration for AITBC Agent Coordinator
Implements machine learning models, neural networks, and intelligent decision making
"""

from __future__ import annotations

import statistics
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from aitbc.aitbc_logging import get_logger


class _LazyNumpy:
    """numpy on first attribute access, not at module import (#3831).

    This module sits in the service startup import graph via
    ``agent_app.routers.ai``/``consensus``, where a top-level
    ``import numpy`` cost tens of MiB of RSS on every start even though the
    ``/v1/ai`` surface is default-disabled (``AGENT_AI_ROUTES_ENABLED``,
    #3487). The ``np.`` call sites below stay untouched: the first one
    triggers the real import and swaps the module into ``globals()`` so
    later lookups are direct — the ``_LazyNumpy`` precedent in
    ``coordinator_api/.../dynamic_pricing_common.py`` (#3818).
    """

    def __getattr__(self, name: str) -> Any:
        try:
            import numpy as real_np
        except ImportError:
            # Preserve the old ``np = None`` fallback: a missing numpy
            # surfaces as AttributeError on first use, which _OPS_ERRORS
            # already maps to the module's ``{"status": "error"}`` result.
            globals()["np"] = None
            raise AttributeError(name) from None
        globals()["np"] = real_np
        return getattr(real_np, name)


if TYPE_CHECKING:
    import numpy as np
else:
    np = _LazyNumpy()

logger = get_logger(__name__)

# Expected failure surface for the best-effort ML handlers below:
# in-memory data-shape, numeric and numpy-op errors only — this module does
# no I/O. Genuine BaseExceptions still propagate (#1865).
_OPS_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ArithmeticError,
    RuntimeError,
)

# #3476: this module runs caller-sized numpy work inside a memory-capped
# service on a publicly routed surface — every caller-controlled dimension
# is bounded here, not just at the router, so non-HTTP callers get the same
# limits. Training also runs under a wall-clock deadline.
MAX_NEURAL_INPUT_SIZE = 512
MAX_NEURAL_HIDDEN_LAYERS = 6
MAX_NEURAL_HIDDEN_WIDTH = 512
MAX_NEURAL_OUTPUT_SIZE = 32
MAX_NEURAL_EPOCHS = 500
MAX_TRAINING_SAMPLES = 2048
MAX_MODEL_FEATURES = 64
MAX_MODELS = 64
MAX_NEURAL_NETWORKS = 16
MAX_STORED_TRAINING_SAMPLES = 2048  # per network — stats only, never retrained from
MAX_PERFORMANCE_ENTRIES = 100
MAX_PREDICTIONS_HISTORY = 10_000
TRAIN_DEADLINE_SECONDS = 30.0


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _bounded_int(value: Any, lo: int, hi: int) -> int | None:
    """Return value if it is a real int inside [lo, hi], else None."""
    if not _is_int(value) or not lo <= value <= hi:
        return None
    return int(value)


def _validate_neural_config(config: dict[str, Any]) -> tuple[int, list[int], int, float] | str:
    """Validate create_neural_network config; returns dims or an error message."""
    input_size = config.get("input_size", 10)
    hidden_sizes = config.get("hidden_sizes", [64, 32])
    output_size = config.get("output_size", 1)
    learning_rate = config.get("learning_rate", 0.01)
    if _bounded_int(input_size, 1, MAX_NEURAL_INPUT_SIZE) is None:
        return f"input_size must be an integer in [1, {MAX_NEURAL_INPUT_SIZE}]"
    if _bounded_int(output_size, 1, MAX_NEURAL_OUTPUT_SIZE) is None:
        return f"output_size must be an integer in [1, {MAX_NEURAL_OUTPUT_SIZE}]"
    if not isinstance(hidden_sizes, list) or len(hidden_sizes) > MAX_NEURAL_HIDDEN_LAYERS:
        return f"hidden_sizes must be a list of at most {MAX_NEURAL_HIDDEN_LAYERS} layer widths"
    for width in hidden_sizes:
        if _bounded_int(width, 1, MAX_NEURAL_HIDDEN_WIDTH) is None:
            return f"each hidden_sizes entry must be an integer in [1, {MAX_NEURAL_HIDDEN_WIDTH}]"
    if not isinstance(learning_rate, (int, float)) or isinstance(learning_rate, bool):
        return "learning_rate must be a number"
    if not 0 < float(learning_rate) <= 1:
        return "learning_rate must be in (0, 1]"
    return int(input_size), [int(w) for w in hidden_sizes], int(output_size), float(learning_rate)


def _validate_training_samples(training_data: Any, input_size: int | None = None) -> str | None:
    """Return an error message if the training set is unusable, else None."""
    if not isinstance(training_data, list) or not training_data:
        return "training_data must be a non-empty list"
    if len(training_data) > MAX_TRAINING_SAMPLES:
        return f"training_data must contain at most {MAX_TRAINING_SAMPLES} samples"
    if input_size is not None:
        for sample in training_data:
            features = sample.get("features") if isinstance(sample, dict) else None
            if not isinstance(features, list) or len(features) != input_size:
                return f"every sample's features must be a list of {input_size} values"
    return None


@dataclass
class MLModel:
    """Represents a machine learning model"""

    model_id: str
    model_type: str
    features: list[str]
    target: str
    accuracy: float
    parameters: dict[str, Any] = field(default_factory=dict)
    training_data_size: int = 0
    last_trained: datetime | None = None


@dataclass
class NeuralNetwork:
    """Simple neural network implementation"""

    input_size: int
    hidden_sizes: list[int]
    output_size: int
    weights: list[np.ndarray] = field(default_factory=list)
    biases: list[np.ndarray] = field(default_factory=list)
    learning_rate: float = 0.01


class AdvancedAIIntegration:
    """Advanced AI/ML integration system"""

    def __init__(self) -> None:
        self.models: dict[str, MLModel] = {}
        self.neural_networks: dict[str, NeuralNetwork] = {}
        # #3476: every caller-growable store is bounded — training data is
        # stats-only (never retrained from), predictions are a rolling
        # window, and performance lists keep the most recent entries.
        self.training_data: dict[str, deque[dict[str, Any]]] = defaultdict(lambda: deque(maxlen=MAX_STORED_TRAINING_SAMPLES))
        self.predictions_history: deque[dict[str, Any]] = deque(maxlen=MAX_PREDICTIONS_HISTORY)
        self.model_performance: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=MAX_PERFORMANCE_ENTRIES))

    def create_neural_network(self, config: dict[str, Any]) -> dict[str, Any]:
        """Create a new neural network"""
        try:
            if len(self.neural_networks) >= MAX_NEURAL_NETWORKS:
                return {"status": "error", "message": f"at most {MAX_NEURAL_NETWORKS} neural networks"}
            validated = _validate_neural_config(config)
            if isinstance(validated, str):
                return {"status": "error", "message": validated}
            network_id = config.get("network_id", str(uuid.uuid4()))
            if not isinstance(network_id, str) or not network_id:
                return {"status": "error", "message": "network_id must be a non-empty string"}
            if network_id in self.neural_networks:
                return {"status": "error", "message": "network_id already exists"}
            input_size, hidden_sizes, output_size, learning_rate = validated
            layers = [input_size] + hidden_sizes + [output_size]
            weights = []
            biases = []
            for i in range(len(layers) - 1):
                limit = np.sqrt(6 / (layers[i] + layers[i + 1]))
                weights.append(np.random.uniform(-limit, limit, (layers[i], layers[i + 1])))
                biases.append(np.zeros((1, layers[i + 1])))
            network = NeuralNetwork(
                input_size=input_size,
                hidden_sizes=hidden_sizes,
                output_size=output_size,
                weights=weights,
                biases=biases,
                learning_rate=learning_rate,
            )
            self.neural_networks[network_id] = network
            return {
                "status": "success",
                "network_id": network_id,
                "architecture": {"input_size": input_size, "hidden_sizes": hidden_sizes, "output_size": output_size},
                "created_at": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error creating neural network: %s", e)
            return {"status": "error", "message": "internal error"}

    def _sigmoid(self, x: np.ndarray) -> np.ndarray:
        """Sigmoid activation function"""
        # np.asarray keeps the declared ndarray return under mypy — numpy's
        # scalar-op stubs type ``1 / (1 + arr)`` as Any (#3831).
        return np.asarray(1 / (1 + np.exp(-np.clip(x, -500, 500))))

    def _sigmoid_derivative(self, x: np.ndarray) -> np.ndarray:
        """Derivative of sigmoid function"""
        s = self._sigmoid(x)
        return np.asarray(s * (1 - s))

    def _relu(self, x: np.ndarray) -> np.ndarray:
        """ReLU activation function"""
        return np.asarray(np.maximum(0, x))

    def _relu_derivative(self, x: np.ndarray) -> np.ndarray:
        """Derivative of ReLU function"""
        return (x > 0).astype(float)

    def train_neural_network(self, network_id: str, training_data: list[dict[str, Any]], epochs: int = 100) -> dict[str, Any]:
        """Train a neural network"""
        try:
            if network_id not in self.neural_networks:
                return {"status": "error", "message": "Network not found"}
            if _bounded_int(epochs, 1, MAX_NEURAL_EPOCHS) is None:
                return {"status": "error", "message": f"epochs must be an integer in [1, {MAX_NEURAL_EPOCHS}]"}
            network = self.neural_networks[network_id]
            sample_error = _validate_training_samples(training_data, network.input_size)
            if sample_error:
                return {"status": "error", "message": sample_error}
            X = np.array([data["features"] for data in training_data])
            y = np.array([data["target"] for data in training_data])
            if y.ndim == 1:
                y = y.reshape(-1, 1)
            losses = []
            deadline = time.monotonic() + TRAIN_DEADLINE_SECONDS
            for _epoch in range(epochs):
                if time.monotonic() > deadline:
                    return {"status": "error", "message": "training deadline exceeded"}
                activations = [X]
                z_values = []
                for i in range(len(network.weights) - 1):
                    z = np.dot(activations[-1], network.weights[i]) + network.biases[i]
                    z_values.append(z)
                    activations.append(self._relu(z))
                z = np.dot(activations[-1], network.weights[-1]) + network.biases[-1]
                z_values.append(z)
                activations.append(self._sigmoid(z))
                predictions = activations[-1]
                loss = -np.mean(y * np.log(predictions + 1e-15) + (1 - y) * np.log(1 - predictions + 1e-15))
                losses.append(loss)
                delta = (predictions - y) / len(X)
                network.weights[-1] -= network.learning_rate * np.dot(activations[-2].T, delta)
                network.biases[-1] -= network.learning_rate * np.sum(delta, axis=0, keepdims=True)
                for i in range(len(network.weights) - 2, -1, -1):
                    delta = np.dot(delta, network.weights[i + 1].T) * self._relu_derivative(z_values[i])
                    network.weights[i] -= network.learning_rate * np.dot(activations[i].T, delta)
                    network.biases[i] -= network.learning_rate * np.sum(delta, axis=0, keepdims=True)
            self.training_data[network_id].extend(training_data)
            predictions = (activations[-1] > 0.5).astype(float)
            accuracy = np.mean(predictions == y)
            self.model_performance[network_id].append(accuracy)
            return {
                "status": "success",
                "network_id": network_id,
                "epochs_completed": epochs,
                "final_loss": losses[-1] if losses else 0,
                "accuracy": accuracy,
                "training_data_size": len(training_data),
                "trained_at": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error training neural network: %s", e)
            return {"status": "error", "message": "internal error"}

    def predict_with_neural_network(self, network_id: str, features: list[float]) -> dict[str, Any]:
        """Make predictions using a trained neural network"""
        try:
            if network_id not in self.neural_networks:
                return {"status": "error", "message": "Network not found"}
            network = self.neural_networks[network_id]
            if len(features) != network.input_size:
                return {"status": "error", "message": "features must match the network input size"}
            x = np.array(features).reshape(1, -1)
            activation = x
            for i in range(len(network.weights) - 1):
                activation = self._relu(np.dot(activation, network.weights[i]) + network.biases[i])
            prediction = self._sigmoid(np.dot(activation, network.weights[-1]) + network.biases[-1])
            prediction_record = {
                "network_id": network_id,
                "features": features,
                "prediction": float(prediction[0][0]),
                "timestamp": datetime.now(UTC).isoformat(),
            }
            self.predictions_history.append(prediction_record)
            return {
                "status": "success",
                "network_id": network_id,
                "prediction": float(prediction[0][0]),
                "confidence": max(prediction[0][0], 1 - prediction[0][0]),
                "predicted_at": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error making prediction: %s", e)
            return {"status": "error", "message": "internal error"}

    def create_ml_model(self, config: dict[str, Any]) -> dict[str, Any]:
        """Create a new machine learning model"""
        try:
            if len(self.models) >= MAX_MODELS:
                return {"status": "error", "message": f"at most {MAX_MODELS} ML models"}
            model_id = config.get("model_id", str(uuid.uuid4()))
            if not isinstance(model_id, str) or not model_id:
                return {"status": "error", "message": "model_id must be a non-empty string"}
            if model_id in self.models:
                return {"status": "error", "message": "model_id already exists"}
            model_type = config.get("model_type", "linear_regression")
            features = config.get("features", [])
            target = config.get("target", "")
            if not isinstance(features, list) or len(features) > MAX_MODEL_FEATURES:
                return {"status": "error", "message": f"features must be a list of at most {MAX_MODEL_FEATURES} names"}
            if not all(isinstance(f, str) and f for f in features):
                return {"status": "error", "message": "features must be non-empty strings"}
            if not isinstance(target, str) or not target:
                return {"status": "error", "message": "target must be a non-empty string"}
            model = MLModel(
                model_id=model_id,
                model_type=model_type,
                features=features,
                target=target,
                accuracy=0.0,
                parameters=config.get("parameters", {}),
                training_data_size=0,
                last_trained=None,
            )
            self.models[model_id] = model
            return {
                "status": "success",
                "model_id": model_id,
                "model_type": model_type,
                "features": features,
                "target": target,
                "created_at": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error creating ML model: %s", e)
            return {"status": "error", "message": "internal error"}

    def train_ml_model(self, model_id: str, training_data: list[dict[str, Any]]) -> dict[str, Any]:
        """Train a machine learning model"""
        try:
            if model_id not in self.models:
                return {"status": "error", "message": "Model not found"}
            sample_error = _validate_training_samples(training_data)
            if sample_error:
                return {"status": "error", "message": sample_error}
            model = self.models[model_id]
            if model.model_type == "linear_regression":
                accuracy = self._train_linear_regression(model, training_data)
            elif model.model_type == "logistic_regression":
                accuracy = self._train_logistic_regression(model, training_data)
            else:
                return {"status": "error", "message": f"Unsupported model type: {model.model_type}"}
            model.accuracy = accuracy
            model.training_data_size = len(training_data)
            model.last_trained = datetime.now(UTC)
            self.model_performance[model_id].append(accuracy)
            return {
                "status": "success",
                "model_id": model_id,
                "accuracy": accuracy,
                "training_data_size": len(training_data),
                "trained_at": model.last_trained.isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error training ML model: %s", e)
            return {"status": "error", "message": "internal error"}

    def _train_linear_regression(self, model: MLModel, training_data: list[dict[str, Any]]) -> float:
        """Train a linear regression model"""
        try:
            X = np.array([[data[feature] for feature in model.features] for data in training_data])
            y = np.array([data[model.target] for data in training_data])
            X_b = np.c_[np.ones((X.shape[0], 1)), X]
            try:
                theta = np.linalg.inv(X_b.T.dot(X_b)).dot(X_b.T).dot(y)
            except np.linalg.LinAlgError:
                theta = np.linalg.pinv(X_b.T.dot(X_b)).dot(X_b.T).dot(y)
            model.parameters["theta"] = theta.tolist()
            predictions = X_b.dot(theta)
            ss_total = np.sum((y - np.mean(y)) ** 2)
            ss_residual = np.sum((y - predictions) ** 2)
            r_squared = 1 - ss_residual / ss_total if ss_total != 0 else 0
            return max(0, r_squared)
        except _OPS_ERRORS as e:
            logger.error("Error training linear regression: %s", e)
            return 0.0

    def _train_logistic_regression(self, model: MLModel, training_data: list[dict[str, Any]]) -> float:
        """Train a logistic regression model"""
        try:
            X = np.array([[data[feature] for feature in model.features] for data in training_data])
            y = np.array([data[model.target] for data in training_data])
            X_b = np.c_[np.ones((X.shape[0], 1)), X]
            theta = np.zeros(X_b.shape[1])
            learning_rate = 0.01
            epochs = 1000
            deadline = time.monotonic() + TRAIN_DEADLINE_SECONDS
            for epoch in range(epochs):
                if epoch % 50 == 0 and time.monotonic() > deadline:
                    logger.warning("logistic regression hit the %ss training deadline", TRAIN_DEADLINE_SECONDS)
                    return 0.0
                z = X_b.dot(theta)
                predictions = 1 / (1 + np.exp(-np.clip(z, -500, 500)))
                gradient = X_b.T.dot(predictions - y) / len(y)
                theta -= learning_rate * gradient
            model.parameters["theta"] = theta.tolist()
            predictions = (predictions > 0.5).astype(int)
            accuracy = float(np.mean(predictions == y))
            return accuracy
        except _OPS_ERRORS as e:
            logger.error("Error training logistic regression: %s", e)
            return 0.0

    def predict_with_ml_model(self, model_id: str, features: list[float]) -> dict[str, Any]:
        """Make predictions using a trained ML model"""
        try:
            if model_id not in self.models:
                return {"status": "error", "message": "Model not found"}
            model = self.models[model_id]
            if "theta" not in model.parameters:
                return {"status": "error", "message": "Model not trained"}
            if len(features) != len(model.features):
                return {"status": "error", "message": "features must match the model's feature count"}
            theta = np.array(model.parameters["theta"])
            x = np.array([1] + features)
            if model.model_type == "linear_regression":
                prediction = float(x.dot(theta))
            elif model.model_type == "logistic_regression":
                z = x.dot(theta)
                prediction = 1 / (1 + np.exp(-np.clip(z, -500, 500)))
            else:
                return {"status": "error", "message": f"Unsupported model type: {model.model_type}"}
            prediction_record = {
                "model_id": model_id,
                "features": features,
                "prediction": prediction,
                "timestamp": datetime.now(UTC).isoformat(),
            }
            self.predictions_history.append(prediction_record)
            return {
                "status": "success",
                "model_id": model_id,
                "prediction": prediction,
                "confidence": min(1.0, max(0.0, prediction)) if model.model_type == "logistic_regression" else None,
                "predicted_at": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error making ML prediction: %s", e)
            return {"status": "error", "message": "internal error"}

    def get_ai_statistics(self) -> dict[str, Any]:
        """Get comprehensive AI/ML statistics"""
        try:
            total_models = len(self.models)
            total_networks = len(self.neural_networks)
            total_predictions = len(self.predictions_history)
            model_stats = {}
            for model_id, performance_list in self.model_performance.items():
                if performance_list:
                    model_stats[model_id] = {
                        "latest_accuracy": performance_list[-1],
                        "average_accuracy": statistics.mean(performance_list),
                        "improvement": performance_list[-1] - performance_list[0] if len(performance_list) > 1 else 0,
                    }
            training_stats = {}
            for model_id, data_list in self.training_data.items():
                training_stats[model_id] = len(data_list)
            return {
                "status": "success",
                "total_models": total_models,
                "total_neural_networks": total_networks,
                "total_predictions": total_predictions,
                "model_performance": model_stats,
                "training_data_sizes": training_stats,
                "available_model_types": list({model.model_type for model in self.models.values()}),
                "last_updated": datetime.now(UTC).isoformat(),
            }
        except _OPS_ERRORS as e:
            logger.error("Error getting AI statistics: %s", e)
            return {"status": "error", "message": "internal error"}


ai_integration = AdvancedAIIntegration()
