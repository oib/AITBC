"""
Advanced Learning Service for AI-Powered Agent Features
Implements meta-learning, federated learning, and continuous model improvement
"""

import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging


class _LazyNumpy:
    """numpy on first attribute access, not at module import.

    This module sits in coordinator-api's startup import graph, where a
    top-level ``import numpy`` cost ~9.4s of import time plus numpy's RSS
    on every service start. The ``np.`` call sites below stay untouched:
    the first one triggers the real import and swaps the module into
    ``globals()`` so later lookups are direct.
    """

    def __getattr__(self, name: str) -> Any:
        import numpy as _np_real

        globals()["np"] = _np_real
        return getattr(_np_real, name)


if TYPE_CHECKING:
    import numpy as np
else:
    np = _LazyNumpy()

logger = get_logger(__name__)

# Failure surface: in-memory model/session bookkeeping (KeyError/AttributeError/
# TypeError/ValueError), the lazy numpy import (ImportError), asyncio sleeps.
_OPS_ERRORS: tuple[type[BaseException], ...] = (
    ArithmeticError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    asyncio.TimeoutError,
)

# In-memory registry bounds (#3888): every create/setup/import call appends
# to plain dicts that previously grew without limit. The service is dormant
# today, so the caps are generous safety bounds, not working limits — the
# eviction policy is oldest-inserted-first (dicts are insertion-ordered),
# mirroring the _MAX_* prune-on-write pattern from #3882. ``learning_analytics``
# is keyed 1:1 by model_id and shares the model cap; ``meta_learning_tasks``
# currently has no write site but is bounded for when one is added.
_MAX_MODELS = 500
_MAX_LEARNING_SESSIONS = 1000
_MAX_FEDERATED_NODES = 500
_MAX_META_LEARNING_TASKS = 500


def _evict_oldest(mapping: dict[str, Any], cap: int) -> None:
    """Drop oldest-inserted entries until ``len(mapping) <= cap``."""
    while len(mapping) > cap:
        mapping.pop(next(iter(mapping)))


class LearningType(StrEnum):
    """Types of learning approaches"""

    META_LEARNING = "meta_learning"
    FEDERATED = "federated"
    REINFORCEMENT = "reinforcement"
    SUPERVISED = "supervised"
    UNSUPERVISED = "unsupervised"
    TRANSFER = "transfer"
    CONTINUAL = "continual"


class ModelType(StrEnum):
    """Types of AI models"""

    TASK_PLANNING = "task_planning"
    BIDDING_STRATEGY = "bidding_strategy"
    RESOURCE_ALLOCATION = "resource_allocation"
    COMMUNICATION = "communication"
    COLLABORATION = "collaboration"
    DECISION_MAKING = "decision_making"
    PREDICTION = "prediction"
    CLASSIFICATION = "classification"


class LearningStatus(StrEnum):
    """Learning process status"""

    INITIALIZING = "initializing"
    TRAINING = "training"
    VALIDATING = "validating"
    DEPLOYING = "deploying"
    ACTIVE = "active"
    PAUSED = "paused"
    FAILED = "failed"
    COMPLETED = "completed"


@dataclass
class LearningModel:
    """AI learning model information"""

    id: str
    agent_id: str
    model_type: ModelType
    learning_type: LearningType
    version: str
    parameters: dict[str, Any]
    performance_metrics: dict[str, float]
    training_data_size: int
    validation_data_size: int
    created_at: datetime
    last_updated: datetime
    status: LearningStatus
    accuracy: float = 0.0
    precision: float = 0.0
    recall: float = 0.0
    f1_score: float = 0.0
    loss: float = 0.0
    training_time: float = 0.0
    inference_time: float = 0.0


@dataclass
class LearningSession:
    """Learning session information"""

    id: str
    model_id: str
    agent_id: str
    learning_type: LearningType
    start_time: datetime
    end_time: datetime | None
    status: LearningStatus
    training_data: list[dict[str, Any]]
    validation_data: list[dict[str, Any]]
    hyperparameters: dict[str, Any]
    results: dict[str, Any]
    iterations: int
    convergence_threshold: float
    early_stopping: bool
    early_stopping_patience: int
    checkpoint_frequency: int


@dataclass
class FederatedNode:
    """Federated learning node information"""

    id: str
    agent_id: str
    endpoint: str
    data_size: int
    model_version: str
    last_sync: datetime
    contribution_weight: float
    bandwidth_limit: int
    computation_limit: int
    is_active: bool


@dataclass
class MetaLearningTask:
    """Meta-learning task definition"""

    id: str
    task_type: str
    input_features: list[str]
    output_features: list[str]
    support_set_size: int
    query_set_size: int
    adaptation_steps: int
    inner_lr: float
    outer_lr: float
    meta_iterations: int


@dataclass
class LearningAnalytics:
    """Learning analytics data"""

    agent_id: str
    model_id: str
    total_training_time: float
    total_inference_time: float
    accuracy_improvement: float
    performance_gain: float
    data_efficiency: float
    computation_efficiency: float
    learning_rate: float
    convergence_speed: float
    last_evaluation: datetime


class AdvancedLearningService:
    """Service for advanced AI learning capabilities"""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.models: dict[str, LearningModel] = {}
        self.learning_sessions: dict[str, LearningSession] = {}
        self.federated_nodes: dict[str, FederatedNode] = {}
        self.meta_learning_tasks: dict[str, MetaLearningTask] = {}
        self.learning_analytics: dict[str, LearningAnalytics] = {}
        self.max_model_size = 100 * 1024 * 1024
        self.max_training_time = 3600
        self.default_batch_size = 32
        self.default_learning_rate = 0.001
        self.convergence_threshold = 0.001
        self.early_stopping_patience = 10
        self.meta_learning_algorithms = ["MAML", "Reptile", "Meta-SGD"]
        self.federated_algorithms = ["FedAvg", "FedProx", "FedNova"]
        self.reinforcement_algorithms = ["DQN", "PPO", "A3C", "SAC"]
        self.model_templates: dict[ModelType, dict[str, Any]] = {
            ModelType.TASK_PLANNING: {"architecture": "transformer", "layers": 6, "hidden_size": 512, "attention_heads": 8},
            ModelType.BIDDING_STRATEGY: {"architecture": "lstm", "layers": 3, "hidden_size": 256, "dropout": 0.2},
            ModelType.RESOURCE_ALLOCATION: {"architecture": "cnn", "layers": 4, "filters": 64, "kernel_size": 3},
            ModelType.COMMUNICATION: {"architecture": "rnn", "layers": 2, "hidden_size": 128, "bidirectional": True},
            ModelType.COLLABORATION: {"architecture": "gnn", "layers": 3, "hidden_size": 256, "aggregation": "mean"},
            ModelType.DECISION_MAKING: {"architecture": "mlp", "layers": 4, "hidden_size": 512, "activation": "relu"},
            ModelType.PREDICTION: {"architecture": "transformer", "layers": 8, "hidden_size": 768, "attention_heads": 12},
            ModelType.CLASSIFICATION: {"architecture": "cnn", "layers": 5, "filters": 128, "kernel_size": 3},
        }

    async def initialize(self) -> None:
        """Initialize the advanced learning service"""
        logger.info("Initializing Advanced Learning Service")
        await self._load_learning_data()
        create_task_with_logging(self._monitor_learning_sessions(), name="monitor_learning_sessions")
        create_task_with_logging(self._process_federated_learning(), name="process_federated_learning")
        create_task_with_logging(self._optimize_model_performance(), name="optimize_model_performance")
        create_task_with_logging(self._cleanup_inactive_sessions(), name="cleanup_inactive_sessions")
        logger.info("Advanced Learning Service initialized")

    def _evict_oldest_model(self) -> None:
        """Evict the oldest-inserted model and everything keyed by it (#3888).

        ``learning_analytics`` is 1:1 with ``models``; sessions referencing
        the evicted model would ``KeyError`` inside ``_execute_learning_session``
        (caught by ``_OPS_ERRORS`` but noisy), so they are dropped with it.
        """
        model_id = next(iter(self.models))
        self.models.pop(model_id)
        self.learning_analytics.pop(model_id, None)
        orphaned = [sid for sid, session in self.learning_sessions.items() if session.model_id == model_id]
        for session_id in orphaned:
            self.learning_sessions.pop(session_id)
        logger.warning("Evicted oldest model %s at _MAX_MODELS cap (+%d dependent session(s))", model_id, len(orphaned))

    def _enforce_registry_caps(self) -> None:
        """Prune-on-write bound for the in-memory registries (#3888)."""
        _evict_oldest(self.learning_sessions, _MAX_LEARNING_SESSIONS)
        _evict_oldest(self.federated_nodes, _MAX_FEDERATED_NODES)
        _evict_oldest(self.meta_learning_tasks, _MAX_META_LEARNING_TASKS)
        _evict_oldest(self.learning_analytics, _MAX_MODELS)
        while len(self.models) > _MAX_MODELS:
            self._evict_oldest_model()

    async def create_model(
        self, agent_id: str, model_type: ModelType, learning_type: LearningType, hyperparameters: dict[str, Any] | None = None
    ) -> LearningModel:
        """Create a new learning model"""
        try:
            model_id = await self._generate_model_id()
            template = self.model_templates.get(model_type, {})
            parameters = {**template, **(hyperparameters or {})}
            model = LearningModel(
                id=model_id,
                agent_id=agent_id,
                model_type=model_type,
                learning_type=learning_type,
                version="1.0.0",
                parameters=parameters,
                performance_metrics={},
                training_data_size=0,
                validation_data_size=0,
                created_at=datetime.now(UTC),
                last_updated=datetime.now(UTC),
                status=LearningStatus.INITIALIZING,
            )
            self.models[model_id] = model
            self.learning_analytics[model_id] = LearningAnalytics(
                agent_id=agent_id,
                model_id=model_id,
                total_training_time=0.0,
                total_inference_time=0.0,
                accuracy_improvement=0.0,
                performance_gain=0.0,
                data_efficiency=0.0,
                computation_efficiency=0.0,
                learning_rate=self.default_learning_rate,
                convergence_speed=0.0,
                last_evaluation=datetime.now(UTC),
            )
            self._enforce_registry_caps()
            logger.info("Model created: %s for agent %s", model_id, agent_id)
            return model
        except _OPS_ERRORS as e:
            logger.error("Failed to create model: %s", e)
            raise

    async def start_learning_session(
        self,
        model_id: str,
        training_data: list[dict[str, Any]],
        validation_data: list[dict[str, Any]],
        hyperparameters: dict[str, Any] | None = None,
    ) -> LearningSession:
        """Start a learning session"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            model = self.models[model_id]
            session_id = await self._generate_session_id()
            default_hyperparams = {
                "learning_rate": self.default_learning_rate,
                "batch_size": self.default_batch_size,
                "epochs": 100,
                "convergence_threshold": self.convergence_threshold,
                "early_stopping": True,
                "early_stopping_patience": self.early_stopping_patience,
            }
            final_hyperparams = {**default_hyperparams, **(hyperparameters or {})}
            session = LearningSession(
                id=session_id,
                model_id=model_id,
                agent_id=model.agent_id,
                learning_type=model.learning_type,
                start_time=datetime.now(UTC),
                end_time=None,
                status=LearningStatus.INITIALIZING,
                training_data=training_data,
                validation_data=validation_data,
                hyperparameters=final_hyperparams,
                results={},
                iterations=0,
                convergence_threshold=final_hyperparams.get("convergence_threshold", self.convergence_threshold),
                early_stopping=final_hyperparams.get("early_stopping", True),
                early_stopping_patience=final_hyperparams.get("early_stopping_patience", self.early_stopping_patience),
                checkpoint_frequency=10,
            )
            self.learning_sessions[session_id] = session
            self._enforce_registry_caps()
            model.status = LearningStatus.TRAINING
            model.last_updated = datetime.now(UTC)
            create_task_with_logging(self._execute_learning_session(session_id), name="execute_learning_session")
            logger.info("Learning session started: %s", session_id)
            return session
        except _OPS_ERRORS as e:
            logger.error("Failed to start learning session: %s", e)
            raise

    async def execute_meta_learning(self, agent_id: str, tasks: list[MetaLearningTask], algorithm: str = "MAML") -> str:
        """Execute meta-learning for rapid adaptation"""
        try:
            model = await self.create_model(
                agent_id=agent_id, model_type=ModelType.TASK_PLANNING, learning_type=LearningType.META_LEARNING
            )
            session_id = await self._generate_session_id()
            meta_data = await self._prepare_meta_learning_data(tasks)
            session = LearningSession(
                id=session_id,
                model_id=model.id,
                agent_id=agent_id,
                learning_type=LearningType.META_LEARNING,
                start_time=datetime.now(UTC),
                end_time=None,
                status=LearningStatus.TRAINING,
                training_data=meta_data["training"],
                validation_data=meta_data["validation"],
                hyperparameters={
                    "algorithm": algorithm,
                    "inner_lr": 0.01,
                    "outer_lr": 0.001,
                    "meta_iterations": 1000,
                    "adaptation_steps": 5,
                },
                results={},
                iterations=0,
                convergence_threshold=0.001,
                early_stopping=True,
                early_stopping_patience=10,
                checkpoint_frequency=10,
            )
            self.learning_sessions[session_id] = session
            self._enforce_registry_caps()
            create_task_with_logging(self._execute_meta_learning(session_id, algorithm), name="execute_meta_learning")
            logger.info("Meta-learning started: %s", session_id)
            return session_id
        except _OPS_ERRORS as e:
            logger.error("Failed to execute meta-learning: %s", e)
            raise

    async def setup_federated_learning(self, model_id: str, nodes: list[FederatedNode], algorithm: str = "FedAvg") -> str:
        """Setup federated learning across multiple agents"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            for node in nodes:
                self.federated_nodes[node.id] = node
            session_id = await self._generate_session_id()
            session = LearningSession(
                id=session_id,
                model_id=model_id,
                agent_id="federated",
                learning_type=LearningType.FEDERATED,
                start_time=datetime.now(UTC),
                end_time=None,
                status=LearningStatus.TRAINING,
                training_data=[],
                validation_data=[],
                hyperparameters={
                    "algorithm": algorithm,
                    "aggregation_frequency": 10,
                    "min_participants": 2,
                    "max_participants": len(nodes),
                    "communication_rounds": 100,
                },
                results={},
                iterations=0,
                convergence_threshold=0.001,
                early_stopping=False,
                early_stopping_patience=10,
                checkpoint_frequency=5,
            )
            self.learning_sessions[session_id] = session
            self._enforce_registry_caps()
            create_task_with_logging(
                self._execute_federated_learning(session_id, algorithm), name="execute_federated_learning"
            )
            logger.info("Federated learning setup: %s", session_id)
            return session_id
        except _OPS_ERRORS as e:
            logger.error("Failed to setup federated learning: %s", e)
            raise

    async def predict_with_model(self, model_id: str, input_data: dict[str, Any]) -> dict[str, Any]:
        """Make prediction using trained model"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            model = self.models[model_id]
            if model.status != LearningStatus.ACTIVE:
                raise ValueError(f"Model {model_id} not active")
            start_time = datetime.now(UTC)
            prediction = await self._simulate_inference(model, input_data)
            inference_time = (datetime.now(UTC) - start_time).total_seconds()
            analytics = self.learning_analytics[model_id]
            analytics.total_inference_time += inference_time
            analytics.last_evaluation = datetime.now(UTC)
            logger.info("Prediction made with model %s", model_id)
            return prediction
        except _OPS_ERRORS as e:
            logger.error("Failed to predict with model %s: %s", model_id, e)
            raise

    async def adapt_model(
        self, model_id: str, adaptation_data: list[dict[str, Any]], adaptation_steps: int = 5
    ) -> dict[str, float]:
        """Adapt model to new data"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            model = self.models[model_id]
            if model.learning_type not in [LearningType.META_LEARNING, LearningType.CONTINUAL]:
                raise ValueError(f"Model {model_id} does not support adaptation")
            adaptation_results = await self._simulate_model_adaptation(model, adaptation_data, adaptation_steps)
            model.accuracy = adaptation_results.get("accuracy", model.accuracy)
            model.last_updated = datetime.now(UTC)
            analytics = self.learning_analytics[model_id]
            analytics.accuracy_improvement = adaptation_results.get("improvement", 0.0)
            analytics.data_efficiency = adaptation_results.get("data_efficiency", 0.0)
            logger.info("Model adapted: %s", model_id)
            return adaptation_results
        except _OPS_ERRORS as e:
            logger.error("Failed to adapt model %s: %s", model_id, e)
            raise

    async def get_model_performance(self, model_id: str) -> dict[str, Any]:
        """Get comprehensive model performance metrics"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            model = self.models[model_id]
            analytics = self.learning_analytics[model_id]
            performance = {
                "model_id": model_id,
                "model_type": model.model_type.value,
                "learning_type": model.learning_type.value,
                "status": model.status.value,
                "accuracy": model.accuracy,
                "precision": model.precision,
                "recall": model.recall,
                "f1_score": model.f1_score,
                "loss": model.loss,
                "training_time": model.training_time,
                "inference_time": model.inference_time,
                "total_training_time": analytics.total_training_time,
                "total_inference_time": analytics.total_inference_time,
                "accuracy_improvement": analytics.accuracy_improvement,
                "performance_gain": analytics.performance_gain,
                "data_efficiency": analytics.data_efficiency,
                "computation_efficiency": analytics.computation_efficiency,
                "learning_rate": analytics.learning_rate,
                "convergence_speed": analytics.convergence_speed,
                "last_updated": model.last_updated,
                "last_evaluation": analytics.last_evaluation,
            }
            return performance
        except _OPS_ERRORS as e:
            logger.error("Failed to get model performance: %s", e)
            raise

    async def get_learning_analytics(self, agent_id: str) -> list[LearningAnalytics]:
        """Get learning analytics for an agent"""
        analytics = []
        for _model_id, model_analytics in self.learning_analytics.items():
            if model_analytics.agent_id == agent_id:
                analytics.append(model_analytics)
        return analytics

    async def get_top_models(self, model_type: ModelType | None = None, limit: int = 100) -> list[LearningModel]:
        """Get top performing models"""
        models = list(self.models.values())
        if model_type:
            models = [m for m in models if m.model_type == model_type]
        models.sort(key=lambda x: x.accuracy, reverse=True)
        return models[:limit]

    async def optimize_model(self, model_id: str) -> bool:
        """Optimize model performance"""
        try:
            if model_id not in self.models:
                raise ValueError(f"Model {model_id} not found")
            model = self.models[model_id]
            optimization_results = await self._simulate_model_optimization(model)
            model.accuracy = optimization_results.get("accuracy", model.accuracy)
            model.inference_time = optimization_results.get("inference_time", model.inference_time)
            model.last_updated = datetime.now(UTC)
            logger.info("Model optimized: %s", model_id)
            return True
        except _OPS_ERRORS as e:
            logger.error("Failed to optimize model %s: %s", model_id, e)
            return False

    async def _execute_learning_session(self, session_id: str) -> None:
        """Execute a learning session"""
        try:
            session = self.learning_sessions[session_id]
            model = self.models[session.model_id]
            session.status = LearningStatus.TRAINING
            for iteration in range(session.hyperparameters.get("epochs", 100)):
                if session.status != LearningStatus.TRAINING:
                    break
                await asyncio.sleep(0.1)
                session.iterations = iteration
                if iteration > 0 and iteration % 10 == 0:
                    loss = np.random.uniform(0.1, 1.0) * (1.0 - iteration / 100)
                    session.results[f"epoch_{iteration}"] = {"loss": loss}
                    if loss < session.convergence_threshold:
                        session.status = LearningStatus.COMPLETED
                        break
                    if session.early_stopping and iteration > session.early_stopping_patience:
                        if loss > session.results.get(f"epoch_{iteration - session.early_stopping_patience}", {}).get(
                            "loss", 1.0
                        ):
                            session.status = LearningStatus.COMPLETED
                            break
            model.accuracy = np.random.uniform(0.7, 0.95)
            model.precision = np.random.uniform(0.7, 0.95)
            model.recall = np.random.uniform(0.7, 0.95)
            model.f1_score = np.random.uniform(0.7, 0.95)
            model.loss = session.results.get(f"epoch_{session.iterations}", {}).get("loss", 0.1)
            model.training_time = (datetime.now(UTC) - session.start_time).total_seconds()
            model.inference_time = np.random.uniform(0.01, 0.1)
            model.status = LearningStatus.ACTIVE
            model.last_updated = datetime.now(UTC)
            session.end_time = datetime.now(UTC)
            session.status = LearningStatus.COMPLETED
            analytics = self.learning_analytics[session.model_id]
            analytics.total_training_time += model.training_time
            analytics.convergence_speed = session.iterations / model.training_time
            logger.info("Learning session completed: %s", session_id)
        except _OPS_ERRORS as e:
            logger.error("Failed to execute learning session %s: %s", session_id, e)
            session.status = LearningStatus.FAILED

    async def _execute_meta_learning(self, session_id: str, algorithm: str) -> None:
        """Execute meta-learning"""
        try:
            session = self.learning_sessions[session_id]
            model = self.models[session.model_id]
            session.status = LearningStatus.TRAINING
            for iteration in range(session.hyperparameters.get("meta_iterations", 1000)):
                if session.status != LearningStatus.TRAINING:
                    break
                await asyncio.sleep(0.01)
                session.iterations = iteration
                if iteration % 100 == 0:
                    loss = np.random.uniform(0.1, 1.0) * (1.0 - iteration / 1000)
                    session.results[f"meta_iter_{iteration}"] = {"loss": loss}
                    if loss < session.convergence_threshold:
                        break
            model.accuracy = np.random.uniform(0.8, 0.98)
            model.status = LearningStatus.ACTIVE
            model.last_updated = datetime.now(UTC)
            session.end_time = datetime.now(UTC)
            session.status = LearningStatus.COMPLETED
            logger.info("Meta-learning completed: %s", session_id)
        except _OPS_ERRORS as e:
            logger.error("Failed to execute meta-learning %s: %s", session_id, e)
            session.status = LearningStatus.FAILED

    async def _execute_federated_learning(self, session_id: str, algorithm: str) -> None:
        """Execute federated learning"""
        try:
            session = self.learning_sessions[session_id]
            model = self.models[session.model_id]
            session.status = LearningStatus.TRAINING
            for round_num in range(session.hyperparameters.get("communication_rounds", 100)):
                if session.status != LearningStatus.TRAINING:
                    break
                await asyncio.sleep(0.1)
                session.iterations = round_num
                if round_num % 10 == 0:
                    loss = np.random.uniform(0.1, 1.0) * (1.0 - round_num / 100)
                    session.results[f"round_{round_num}"] = {"loss": loss}
                    if loss < session.convergence_threshold:
                        break
            model.accuracy = np.random.uniform(0.75, 0.92)
            model.status = LearningStatus.ACTIVE
            model.last_updated = datetime.now(UTC)
            session.end_time = datetime.now(UTC)
            session.status = LearningStatus.COMPLETED
            logger.info("Federated learning completed: %s", session_id)
        except _OPS_ERRORS as e:
            logger.error("Failed to execute federated learning %s: %s", session_id, e)
            session.status = LearningStatus.FAILED

    async def _simulate_inference(self, model: LearningModel, input_data: dict[str, Any]) -> dict[str, Any]:
        """Simulate model inference"""
        if model.model_type == ModelType.TASK_PLANNING:
            return {
                "prediction": "task_plan",
                "confidence": np.random.uniform(0.7, 0.95),
                "execution_time": np.random.uniform(0.1, 1.0),
                "resource_requirements": {"gpu_hours": np.random.uniform(0.5, 2.0), "memory_gb": np.random.uniform(2, 8)},
            }
        elif model.model_type == ModelType.BIDDING_STRATEGY:
            return {  # not-money: ratio, threshold or configuration default — not an amount of money
                "bid_price": np.random.uniform(0.01, 0.1),
                "success_probability": np.random.uniform(0.6, 0.9),
                "wait_time": np.random.uniform(60, 300),
            }
        elif model.model_type == ModelType.RESOURCE_ALLOCATION:
            return {
                "allocation": "optimal",
                "efficiency": np.random.uniform(0.8, 0.95),
                "cost_savings": np.random.uniform(0.1, 0.3),
            }
        else:
            return {"prediction": "default", "confidence": np.random.uniform(0.7, 0.95)}

    async def _simulate_model_adaptation(
        self, model: LearningModel, adaptation_data: list[dict[str, Any]], adaptation_steps: int
    ) -> dict[str, float]:
        """Simulate model adaptation"""
        initial_accuracy = model.accuracy
        final_accuracy = min(0.99, initial_accuracy + np.random.uniform(0.01, 0.1))
        return {
            "accuracy": final_accuracy,
            "improvement": final_accuracy - initial_accuracy,
            "data_efficiency": np.random.uniform(0.8, 0.95),
            "adaptation_time": np.random.uniform(1.0, 10.0),
        }

    async def _simulate_model_optimization(self, model: LearningModel) -> dict[str, float]:
        """Simulate model optimization"""
        return {
            "accuracy": min(0.99, model.accuracy + np.random.uniform(0.01, 0.05)),
            "inference_time": model.inference_time * np.random.uniform(0.8, 0.95),
            "memory_usage": np.random.uniform(0.5, 2.0),
        }

    async def _prepare_meta_learning_data(self, tasks: list[MetaLearningTask]) -> dict[str, list[dict[str, Any]]]:
        """Prepare meta-learning data"""
        training_data = []
        validation_data = []
        for task in tasks:
            for _i in range(task.support_set_size):
                training_data.append(
                    {
                        "task_id": task.id,
                        "input": np.random.randn(10).tolist(),
                        "output": np.random.randn(5).tolist(),
                        "is_support": True,
                    }
                )
            for _i in range(task.query_set_size):
                validation_data.append(
                    {
                        "task_id": task.id,
                        "input": np.random.randn(10).tolist(),
                        "output": np.random.randn(5).tolist(),
                        "is_support": False,
                    }
                )
        return {"training": training_data, "validation": validation_data}

    async def _monitor_learning_sessions(self) -> None:
        """Monitor active learning sessions"""
        while True:
            try:
                current_time = datetime.now(UTC)
                for session_id, session in self.learning_sessions.items():
                    if session.status == LearningStatus.TRAINING:
                        if (current_time - session.start_time).total_seconds() > self.max_training_time:
                            session.status = LearningStatus.FAILED
                            session.end_time = current_time
                            logger.warning("Learning session %s timed out", session_id)
                await asyncio.sleep(60)
            except _OPS_ERRORS as e:
                logger.error("Error monitoring learning sessions: %s", e)
                await asyncio.sleep(60)

    async def _process_federated_learning(self) -> None:
        """Process federated learning aggregation"""
        while True:
            try:
                for _session_id, session in self.learning_sessions.items():
                    if session.learning_type == LearningType.FEDERATED and session.status == LearningStatus.TRAINING:
                        await asyncio.sleep(1)
                await asyncio.sleep(30)
            except _OPS_ERRORS as e:
                logger.error("Error processing federated learning: %s", e)
                await asyncio.sleep(30)

    async def _optimize_model_performance(self) -> None:
        """Optimize model performance periodically"""
        while True:
            try:
                for model_id, model in self.models.items():
                    if model.status == LearningStatus.ACTIVE:
                        await self.optimize_model(model_id)
                await asyncio.sleep(3600)
            except _OPS_ERRORS as e:
                logger.error("Error optimizing models: %s", e)
                await asyncio.sleep(3600)

    async def _cleanup_inactive_sessions(self) -> None:
        """Clean up inactive learning sessions"""
        while True:
            try:
                current_time = datetime.now(UTC)
                inactive_sessions = []
                for session_id, session in self.learning_sessions.items():
                    if session.status in [LearningStatus.COMPLETED, LearningStatus.FAILED]:
                        if session.end_time and (current_time - session.end_time).total_seconds() > 86400:
                            inactive_sessions.append(session_id)
                for session_id in inactive_sessions:
                    del self.learning_sessions[session_id]
                if inactive_sessions:
                    logger.info("Cleaned up %s inactive sessions", len(inactive_sessions))
                await asyncio.sleep(3600)
            except _OPS_ERRORS as e:
                logger.error("Error cleaning up sessions: %s", e)
                await asyncio.sleep(3600)

    async def _generate_model_id(self) -> str:
        """Generate unique model ID"""
        import uuid

        return str(uuid.uuid4())

    async def _generate_session_id(self) -> str:
        """Generate unique session ID"""
        import uuid

        return str(uuid.uuid4())

    async def _load_learning_data(self) -> None:
        """Load existing learning data"""
        pass

    async def export_learning_data(self, format: str = "json") -> str:
        """Export learning data"""
        data = {
            "models": {k: asdict(v) for k, v in self.models.items()},
            "sessions": {k: asdict(v) for k, v in self.learning_sessions.items()},
            "analytics": {k: asdict(v) for k, v in self.learning_analytics.items()},
            "export_timestamp": datetime.now(UTC).isoformat(),
        }
        if format.lower() == "json":
            return json.dumps(data, indent=2, default=str)
        else:
            raise ValueError(f"Unsupported format: {format}")

    async def import_learning_data(self, data: str, format: str = "json") -> None:
        """Import learning data"""
        if format.lower() == "json":
            parsed_data = json.loads(data)
            for model_id, model_data in parsed_data.get("models", {}).items():
                model_data["created_at"] = datetime.fromisoformat(model_data["created_at"])
                model_data["last_updated"] = datetime.fromisoformat(model_data["last_updated"])
                # #1370: enums arrive as plain strings — coerce or .value
                # accesses and status comparisons break downstream.
                model_data["model_type"] = ModelType(model_data["model_type"])
                model_data["learning_type"] = LearningType(model_data["learning_type"])
                model_data["status"] = LearningStatus(model_data["status"])
                self.models[model_id] = LearningModel(**model_data)
            for session_id, session_data in parsed_data.get("sessions", {}).items():
                session_data["start_time"] = datetime.fromisoformat(session_data["start_time"])
                if session_data.get("end_time"):
                    session_data["end_time"] = datetime.fromisoformat(session_data["end_time"])
                session_data["learning_type"] = LearningType(session_data["learning_type"])
                session_data["status"] = LearningStatus(session_data["status"])
                session_data.setdefault("early_stopping_patience", 10)
                self.learning_sessions[session_id] = LearningSession(**session_data)
            # #1370: the export carries analytics — restore them or every
            # imported model crashes get_model_performance with KeyError.
            for analytics_id, analytics_data in parsed_data.get("analytics", {}).items():
                analytics_data["last_evaluation"] = datetime.fromisoformat(analytics_data["last_evaluation"])
                self.learning_analytics[analytics_id] = LearningAnalytics(**analytics_data)
            self._enforce_registry_caps()
            logger.info("Learning data imported successfully")
        else:
            raise ValueError(f"Unsupported format: {format}")
