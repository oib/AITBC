"""
Advanced Agent Performance Service
Implements meta-learning, resource optimization, and performance enhancement for agent agents
"""

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

from coordinator_api.storage.db import detached_session_factory
from coordinator_api.contexts.agent_coordination.domain.agent_performance import (
    AgentCapability,
    AgentPerformanceProfile,
    LearningStrategy,
    MetaLearningModel,
    OptimizationTarget,
    PerformanceMetric,
    PerformanceOptimization,
    ResourceAllocation,
    ResourceType,
)
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)

# #3882: bound the per-profile performance_history JSON column — every
# metrics POST appended via whole-column rewrite and grew forever.
# calculate_improvement_trends only reads the last two entries; 500 keeps
# ample trend history while capping the row. Same pattern as the sibling
# AgentTrustScore._MAX_VIOLATION_HISTORY=50 cap.
_MAX_PERFORMANCE_HISTORY = 500

# Explicit numeric requirements a caller may send in task_requirements (the
# CLI's `resource allocate` flags). Each is validated (finite, > 0) and
# clamped to the documented maximum in ResourceManager.resource_constraints;
# explicit values override task_type presets and are not rescaled by
# workload_factor (#4723 — they were silently ignored before).
_EXPLICIT_REQUIREMENT_TYPES: dict[str, ResourceType] = {
    "cpu_cores": ResourceType.CPU,
    "memory_gb": ResourceType.MEMORY,
    "gpu_count": ResourceType.GPU,
    "gpu_memory_gb": ResourceType.GPU_MEMORY_GB,
    "storage_gb": ResourceType.STORAGE,
    "network_bandwidth": ResourceType.NETWORK,
}


class MetaLearningEngine:
    """Advanced meta-learning system for rapid skill acquisition"""

    def __init__(self) -> None:
        self.meta_algorithms = {
            "model_agnostic_meta_learning": self.maml_algorithm,
            "reptile": self.reptile_algorithm,
            "meta_sgd": self.meta_sgd_algorithm,
            "prototypical_networks": self.prototypical_algorithm,
        }
        self.adaptation_strategies = {
            "fast_adaptation": self.fast_adaptation,
            "gradual_adaptation": self.gradual_adaptation,
            "transfer_adaptation": self.transfer_adaptation,
            "multi_task_adaptation": self.multi_task_adaptation,
        }
        self.performance_metrics = [
            PerformanceMetric.ACCURACY,
            PerformanceMetric.ADAPTATION_SPEED,
            PerformanceMetric.GENERALIZATION,
            PerformanceMetric.RESOURCE_EFFICIENCY,
        ]

    async def create_meta_learning_model(
        self,
        session: Session,
        model_name: str,
        base_algorithms: list[str],
        meta_strategy: LearningStrategy,
        adaptation_targets: list[str],
    ) -> MetaLearningModel:
        """Create a new meta-learning model"""
        model_id = f"meta_{uuid4().hex[:8]}"
        meta_features = self.generate_meta_features(adaptation_targets)
        task_distributions = self.setup_task_distributions(adaptation_targets)
        model = MetaLearningModel(
            model_id=model_id,
            model_name=model_name,
            base_algorithms=base_algorithms,
            meta_strategy=meta_strategy,
            adaptation_targets=adaptation_targets,
            meta_features=meta_features,
            task_distributions=task_distributions,
            status="training",
        )
        session.add(model)
        (await run_in_threadpool(session.commit))
        (await run_in_threadpool(session.refresh, model))
        create_task_with_logging(
            self._train_meta_model_detached(model_id, detached_session_factory(session)), name="train_meta_model"
        )
        logger.info("Created meta-learning model %s with strategy %s", model_id, meta_strategy.value)
        return model

    async def _train_meta_model_detached(self, model_id: str, session_factory: Callable[[], Session]) -> None:
        """Train in a session owned by the background task."""
        with session_factory() as session:
            await self.train_meta_model(session, model_id)

    async def train_meta_model(self, session: Session, model_id: str) -> dict[str, Any]:
        """Train a meta-learning model"""
        model = (
            (await run_in_threadpool(session.execute, select(MetaLearningModel).where(MetaLearningModel.model_id == model_id)))
            .scalars()
            .first()
        )
        if not model:
            raise ValueError(f"Meta-learning model {model_id} not found")
        try:
            training_results = await self.simulate_meta_training(model)
            model.meta_accuracy = training_results["accuracy"]
            model.adaptation_speed = training_results["adaptation_speed"]
            model.generalization_ability = training_results["generalization"]
            model.training_time = training_results["training_time"]
            model.computational_cost = training_results["computational_cost"]
            model.status = "ready"
            model.trained_at = datetime.now(UTC)
            (await run_in_threadpool(session.commit))
            logger.info("Meta-learning model %s training completed", model_id)
            return training_results
        except Exception as e:
            logger.error("Error training meta-model %s: %s", model_id, str(e))
            model.status = "failed"
            (await run_in_threadpool(session.commit))
            raise

    async def simulate_meta_training(self, model: MetaLearningModel) -> dict[str, Any]:
        """Simulate meta-training process"""
        base_time = 2.0
        complexity_multiplier = len(model.base_algorithms) * 0.5
        training_time = base_time * complexity_multiplier
        computational_cost = training_time * 10.0  # not-money: strategy/score computation, not a settled amount
        meta_accuracy = 0.75 + len(model.adaptation_targets) * 0.05
        adaptation_speed = 0.8 + len(model.meta_features) * 0.02
        generalization = 0.7 + len(model.task_distributions) * 0.03
        meta_accuracy = min(1.0, meta_accuracy)
        adaptation_speed = min(1.0, adaptation_speed)
        generalization = min(1.0, generalization)
        return {
            "accuracy": meta_accuracy,
            "adaptation_speed": adaptation_speed,
            "generalization": generalization,
            "training_time": training_time,
            "computational_cost": computational_cost,
            "convergence_epoch": int(training_time * 10),
        }

    def generate_meta_features(self, adaptation_targets: list[str]) -> list[str]:
        """Generate meta-features for adaptation targets"""
        meta_features = []
        for target in adaptation_targets:
            if target == "text_generation":
                meta_features.extend(["text_length", "complexity", "domain", "style"])
            elif target == "image_generation":
                meta_features.extend(["resolution", "style", "content_type", "complexity"])
            elif target == "reasoning":
                meta_features.extend(["logic_type", "complexity", "domain", "step_count"])
            elif target == "classification":
                meta_features.extend(["feature_count", "class_count", "data_type", "imbalance"])
            else:
                meta_features.extend(["complexity", "domain", "data_size", "quality"])
        return list(set(meta_features))

    def setup_task_distributions(self, adaptation_targets: list[str]) -> dict[str, float]:
        """Set up task distributions for meta-training"""
        distributions = {}
        total_targets = len(adaptation_targets)
        for i, target in enumerate(adaptation_targets):
            base_weight = 1.0 / total_targets
            variation = (i - total_targets / 2) * 0.1
            distributions[target] = max(0.1, base_weight + variation)
        return distributions

    async def adapt_to_new_task(
        self, session: Session, model_id: str, task_data: dict[str, Any], adaptation_steps: int = 10
    ) -> dict[str, Any]:
        """Adapt meta-learning model to new task"""
        model = (
            (await run_in_threadpool(session.execute, select(MetaLearningModel).where(MetaLearningModel.model_id == model_id)))
            .scalars()
            .first()
        )
        if not model:
            raise ValueError(f"Meta-learning model {model_id} not found")
        if model.status != "ready":
            raise ValueError(f"Model {model_id} is not ready for adaptation")
        try:
            adaptation_results = await self.simulate_adaptation(model, task_data, adaptation_steps)
            model.deployment_count += 1
            model.success_rate = (
                model.success_rate * (model.deployment_count - 1) + adaptation_results["success"]
            ) / model.deployment_count
            (await run_in_threadpool(session.commit))
            logger.info("Model %s adapted to new task with success rate %s", model_id, adaptation_results["success"])
            return adaptation_results
        except Exception as e:
            logger.error("Error adapting model %s: %s", model_id, str(e))
            raise

    async def simulate_adaptation(self, model: MetaLearningModel, task_data: dict[str, Any], steps: int) -> dict[str, Any]:
        """Simulate adaptation to new task"""
        base_success = model.meta_accuracy * model.adaptation_speed
        task_similarity = 0.8
        adaptation_success = base_success * task_similarity * (1.0 - 0.1 / steps)
        adaptation_time = steps * 0.1
        return {
            "success": adaptation_success,
            "adaptation_time": adaptation_time,
            "steps_used": steps,
            "final_performance": adaptation_success * 0.9,
            "convergence_achieved": adaptation_success > 0.7,
        }

    def maml_algorithm(self, task_data: dict[str, Any]) -> dict[str, Any]:
        """Model-Agnostic Meta-Learning algorithm"""
        return {
            "algorithm": "MAML",
            "inner_learning_rate": 0.01,
            "outer_learning_rate": 0.001,
            "inner_steps": 5,
            "meta_batch_size": 32,
        }

    def reptile_algorithm(self, task_data: dict[str, Any]) -> dict[str, Any]:
        """Reptile algorithm implementation"""
        return {"algorithm": "Reptile", "inner_learning_rate": 0.1, "meta_batch_size": 20, "inner_steps": 1, "epsilon": 1.0}

    def meta_sgd_algorithm(self, task_data: dict[str, Any]) -> dict[str, Any]:
        """Meta-SGD algorithm implementation"""
        return {"algorithm": "Meta-SGD", "learning_rate": 0.01, "momentum": 0.9, "weight_decay": 0.0001}

    def prototypical_algorithm(self, task_data: dict[str, Any]) -> dict[str, Any]:
        """Prototypical Networks algorithm"""
        return {
            "algorithm": "Prototypical",
            "embedding_size": 128,
            "distance_metric": "euclidean",
            "support_shots": 5,
            "query_shots": 10,
        }

    def fast_adaptation(self, model: MetaLearningModel, task_data: dict[str, Any]) -> dict[str, Any]:
        """Fast adaptation strategy"""
        return {"strategy": "fast_adaptation", "learning_rate": 0.01, "steps": 5, "adaptation_speed": 0.9}

    def gradual_adaptation(self, model: MetaLearningModel, task_data: dict[str, Any]) -> dict[str, Any]:
        """Gradual adaptation strategy"""
        return {"strategy": "gradual_adaptation", "learning_rate": 0.005, "steps": 20, "adaptation_speed": 0.7}

    def transfer_adaptation(self, model: MetaLearningModel, task_data: dict[str, Any]) -> dict[str, Any]:
        """Transfer learning adaptation"""
        return {
            "strategy": "transfer_adaptation",
            "source_tasks": model.adaptation_targets,
            "transfer_rate": 0.8,
            "fine_tuning_steps": 10,
        }

    def multi_task_adaptation(self, model: MetaLearningModel, task_data: dict[str, Any]) -> dict[str, Any]:
        """Multi-task adaptation"""
        return {
            "strategy": "multi_task_adaptation",
            "task_weights": model.task_distributions,
            "shared_layers": 3,
            "task_specific_layers": 2,
        }


class ResourceManager:
    """Self-optimizing resource management system"""

    def __init__(self) -> None:
        self.optimization_algorithms = {
            "genetic_algorithm": self.genetic_optimization,
            "simulated_annealing": self.simulated_annealing,
            "gradient_descent": self.gradient_optimization,
            "bayesian_optimization": self.bayesian_optimization,
        }
        self.resource_constraints = {
            ResourceType.CPU: {"min": 0.5, "max": 16.0, "step": 0.5},
            ResourceType.MEMORY: {"min": 1.0, "max": 64.0, "step": 1.0},
            ResourceType.GPU: {"min": 0.0, "max": 8.0, "step": 1.0},
            ResourceType.GPU_MEMORY_GB: {"min": 0.0, "max": 64.0, "step": 1.0},
            ResourceType.STORAGE: {"min": 10.0, "max": 1000.0, "step": 10.0},
            ResourceType.NETWORK: {"min": 10.0, "max": 1000.0, "step": 10.0},
        }

    async def allocate_resources(
        self,
        session: Session,
        agent_id: str,
        task_requirements: dict[str, Any],
        optimization_target: OptimizationTarget = OptimizationTarget.EFFICIENCY,
    ) -> ResourceAllocation:
        """Allocate and optimize resources for agent task"""
        allocation_id = f"alloc_{uuid4().hex[:8]}"
        initial_allocation = self.calculate_initial_allocation(task_requirements)
        optimized_allocation = await self.optimize_allocation(initial_allocation, task_requirements, optimization_target)
        allocation = ResourceAllocation(
            allocation_id=allocation_id,
            agent_id=agent_id,
            cpu_cores=optimized_allocation[ResourceType.CPU],
            memory_gb=optimized_allocation[ResourceType.MEMORY],
            gpu_count=optimized_allocation[ResourceType.GPU],
            gpu_memory_gb=optimized_allocation.get(ResourceType.GPU_MEMORY_GB, 0.0),
            storage_gb=optimized_allocation[ResourceType.STORAGE],
            network_bandwidth=optimized_allocation[ResourceType.NETWORK],
            optimization_target=optimization_target,
            status="allocated",
            allocated_at=datetime.now(UTC),
        )
        session.add(allocation)
        (await run_in_threadpool(session.commit))
        (await run_in_threadpool(session.refresh, allocation))
        logger.info("Allocated resources for agent %s with target %s", agent_id, optimization_target.value)
        return allocation

    def _explicit_requirement(self, task_requirements: dict[str, Any], key: str) -> float | None:
        """Validated explicit requirement value, or None when the key is absent."""
        if key not in task_requirements:
            return None
        raw = task_requirements[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"task_requirements.{key} must be a number, got {raw!r}")
        value = float(raw)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"task_requirements.{key} must be a finite number > 0, got {raw!r}")
        return min(value, self.resource_constraints[_EXPLICIT_REQUIREMENT_TYPES[key]]["max"])

    def calculate_initial_allocation(self, task_requirements: dict[str, Any]) -> dict[ResourceType, float]:
        """Calculate initial resource allocation based on task requirements.

        Explicit numeric requirements (``cpu_cores``, ``memory_gb``,
        ``gpu_count``, ``gpu_memory_gb``, ``storage_gb``,
        ``network_bandwidth``) are honoured verbatim: validated finite and
        > 0, clamped to the documented maximum, applied after the task_type
        presets so they win, and exempt from ``workload_factor`` scaling.
        """
        allocation = {
            ResourceType.CPU: 2.0,
            ResourceType.MEMORY: 4.0,
            ResourceType.GPU: 0.0,
            ResourceType.STORAGE: 50.0,
            ResourceType.NETWORK: 100.0,
        }
        task_type = task_requirements.get("task_type", "general")
        if task_type == "inference":
            allocation[ResourceType.CPU] = 4.0
            allocation[ResourceType.MEMORY] = 8.0
            allocation[ResourceType.GPU] = 1.0 if task_requirements.get("model_size") == "large" else 0.0
            allocation[ResourceType.NETWORK] = 200.0
        elif task_type == "training":
            allocation[ResourceType.CPU] = 8.0
            allocation[ResourceType.MEMORY] = 16.0
            allocation[ResourceType.GPU] = 2.0
            allocation[ResourceType.STORAGE] = 200.0
            allocation[ResourceType.NETWORK] = 500.0
        elif task_type == "text_generation":
            allocation[ResourceType.CPU] = 2.0
            allocation[ResourceType.MEMORY] = 6.0
            allocation[ResourceType.GPU] = 0.0
            allocation[ResourceType.NETWORK] = 50.0
        elif task_type == "image_generation":
            allocation[ResourceType.CPU] = 4.0
            allocation[ResourceType.MEMORY] = 12.0
            allocation[ResourceType.GPU] = 1.0
            allocation[ResourceType.STORAGE] = 100.0
            allocation[ResourceType.NETWORK] = 100.0
        workload_factor = task_requirements.get("workload_factor", 1.0)
        for resource_type in allocation:
            allocation[resource_type] *= workload_factor
        for key, resource_type in _EXPLICIT_REQUIREMENT_TYPES.items():
            value = self._explicit_requirement(task_requirements, key)
            if value is not None:
                allocation[resource_type] = value
        return allocation

    async def optimize_allocation(
        self, initial_allocation: dict[ResourceType, float], task_requirements: dict[str, Any], target: OptimizationTarget
    ) -> dict[ResourceType, float]:
        """Optimize resource allocation based on target"""
        if target == OptimizationTarget.SPEED:
            return await self.optimize_for_speed(initial_allocation, task_requirements)
        elif target == OptimizationTarget.ACCURACY:
            return await self.optimize_for_accuracy(initial_allocation, task_requirements)
        elif target == OptimizationTarget.EFFICIENCY:
            return await self.optimize_for_efficiency(initial_allocation, task_requirements)
        elif target == OptimizationTarget.COST:
            return await self.optimize_for_cost(initial_allocation, task_requirements)
        else:
            return initial_allocation

    async def optimize_for_speed(
        self, allocation: dict[ResourceType, float], task_requirements: dict[str, Any]
    ) -> dict[ResourceType, float]:
        """Optimize allocation for speed"""
        optimized = allocation.copy()
        optimized[ResourceType.CPU] = min(
            self.resource_constraints[ResourceType.CPU]["max"], optimized[ResourceType.CPU] * 1.5
        )
        optimized[ResourceType.MEMORY] = min(
            self.resource_constraints[ResourceType.MEMORY]["max"], optimized[ResourceType.MEMORY] * 1.3
        )
        if task_requirements.get("task_type") in ["inference", "image_generation"]:
            optimized[ResourceType.GPU] = min(
                self.resource_constraints[ResourceType.GPU]["max"], max(optimized[ResourceType.GPU], 1.0)
            )
        return optimized

    async def optimize_for_accuracy(
        self, allocation: dict[ResourceType, float], task_requirements: dict[str, Any]
    ) -> dict[ResourceType, float]:
        """Optimize allocation for accuracy"""
        optimized = allocation.copy()
        optimized[ResourceType.MEMORY] = min(
            self.resource_constraints[ResourceType.MEMORY]["max"], optimized[ResourceType.MEMORY] * 2.0
        )
        if task_requirements.get("task_type") in ["training", "inference"]:
            optimized[ResourceType.GPU] = min(
                self.resource_constraints[ResourceType.GPU]["max"], max(optimized[ResourceType.GPU], 2.0)
            )
            optimized[ResourceType.GPU_MEMORY_GB] = optimized[ResourceType.GPU] * 8.0
        return optimized

    async def optimize_for_efficiency(
        self, allocation: dict[ResourceType, float], task_requirements: dict[str, Any]
    ) -> dict[ResourceType, float]:
        """Optimize allocation for efficiency"""
        optimized = allocation.copy()
        task_type = task_requirements.get("task_type", "general")
        if task_type == "text_generation":
            optimized[ResourceType.CPU] = max(
                self.resource_constraints[ResourceType.CPU]["min"], optimized[ResourceType.CPU] * 0.8
            )
            optimized[ResourceType.GPU] = 0.0
        elif task_type == "inference":
            optimized[ResourceType.GPU] = min(
                self.resource_constraints[ResourceType.GPU]["max"], max(0.5, optimized[ResourceType.GPU] * 0.7)
            )
        return optimized

    async def optimize_for_cost(
        self, allocation: dict[ResourceType, float], task_requirements: dict[str, Any]
    ) -> dict[ResourceType, float]:
        """Optimize allocation for cost"""
        optimized = allocation.copy()
        optimized[ResourceType.GPU] = 0.0
        optimized[ResourceType.CPU] = max(
            self.resource_constraints[ResourceType.CPU]["min"], optimized[ResourceType.CPU] * 0.5
        )
        optimized[ResourceType.MEMORY] = max(
            self.resource_constraints[ResourceType.MEMORY]["min"], optimized[ResourceType.MEMORY] * 0.7
        )
        return optimized

    def genetic_optimization(self, allocation: dict[ResourceType, float]) -> dict[str, Any]:
        """Genetic algorithm for resource optimization"""
        return {
            "algorithm": "genetic_algorithm",
            "population_size": 50,
            "generations": 100,
            "mutation_rate": 0.1,
            "crossover_rate": 0.8,
        }

    def simulated_annealing(self, allocation: dict[ResourceType, float]) -> dict[str, Any]:
        """Simulated annealing optimization"""
        return {"algorithm": "simulated_annealing", "initial_temperature": 100.0, "cooling_rate": 0.95, "iterations": 1000}

    def gradient_optimization(self, allocation: dict[ResourceType, float]) -> dict[str, Any]:
        """Gradient descent optimization"""
        return {"algorithm": "gradient_descent", "learning_rate": 0.01, "iterations": 500, "momentum": 0.9}

    def bayesian_optimization(self, allocation: dict[ResourceType, float]) -> dict[str, Any]:
        """Bayesian optimization"""
        return {
            "algorithm": "bayesian_optimization",
            "acquisition_function": "expected_improvement",
            "iterations": 50,
            "exploration_weight": 0.1,
        }


class PerformanceOptimizer:
    """Advanced performance optimization system"""

    def __init__(self) -> None:
        self.optimization_techniques = {
            "hyperparameter_tuning": self.tune_hyperparameters,
            "architecture_optimization": self.optimize_architecture,
            "algorithm_selection": self.select_algorithm,
            "data_optimization": self.optimize_data_pipeline,
        }
        self.performance_targets = {
            PerformanceMetric.ACCURACY: {"weight": 0.3, "target": 0.95},
            PerformanceMetric.LATENCY: {"weight": 0.25, "target": 100.0},
            PerformanceMetric.THROUGHPUT: {"weight": 0.2, "target": 100.0},
            PerformanceMetric.RESOURCE_EFFICIENCY: {"weight": 0.15, "target": 0.8},
            PerformanceMetric.COST_EFFICIENCY: {"weight": 0.1, "target": 0.9},
        }

    async def optimize_agent_performance(
        self, session: Session, agent_id: str, target_metric: PerformanceMetric, current_performance: dict[str, float]
    ) -> PerformanceOptimization:
        """Optimize agent performance for specific metric"""
        optimization_id = f"opt_{uuid4().hex[:8]}"
        optimization = PerformanceOptimization(
            optimization_id=optimization_id,
            agent_id=agent_id,
            optimization_type="comprehensive",
            target_metric=target_metric,
            baseline_performance=current_performance,
            baseline_cost=self.calculate_cost(current_performance),
            status="running",
        )
        session.add(optimization)
        (await run_in_threadpool(session.commit))
        (await run_in_threadpool(session.refresh, optimization))
        try:
            optimization_results = await self.run_optimization_process(agent_id, target_metric, current_performance)
            optimization.optimized_performance = optimization_results["performance"]
            optimization.optimized_resources = optimization_results["resources"]
            optimization.optimized_cost = optimization_results["cost"]
            optimization.performance_improvement = optimization_results["improvement"]
            optimization.resource_savings = optimization_results["savings"]
            optimization.cost_savings = optimization_results["cost_savings"]
            optimization.overall_efficiency_gain = optimization_results["efficiency_gain"]
            optimization.optimization_duration = optimization_results["duration"]
            optimization.iterations_required = optimization_results["iterations"]
            optimization.convergence_achieved = optimization_results["converged"]
            optimization.applied_at = datetime.now(UTC)
            optimization.status = "completed"
            optimization.completed_at = datetime.now(UTC)
            (await run_in_threadpool(session.commit))
            logger.info("Performance optimization %s completed for agent %s", optimization_id, agent_id)
            return optimization
        except Exception as e:
            logger.error("Error optimizing performance for agent %s: %s", agent_id, str(e))
            optimization.status = "failed"
            (await run_in_threadpool(session.commit))
            raise

    async def run_optimization_process(
        self, agent_id: str, target_metric: PerformanceMetric, current_performance: dict[str, float]
    ) -> dict[str, Any]:
        """Run comprehensive optimization process"""
        start_time = datetime.now(UTC)
        analysis_results = self.analyze_current_performance(current_performance, target_metric)
        candidates = await self.generate_optimization_candidates(target_metric, analysis_results)
        best_candidate = await self.evaluate_candidates(candidates, target_metric)
        # canned technique candidates carry no baseline — supply the real
        # one so apply_optimization produces an actual result instead of {}
        best_candidate["base_performance"] = current_performance
        best_candidate["target_metric"] = target_metric.value
        applied_performance = await self.apply_optimization(best_candidate)
        improvements = self.calculate_improvements(current_performance, applied_performance)
        end_time = datetime.now(UTC)
        duration = (end_time - start_time).total_seconds()
        return {
            "performance": applied_performance,
            "resources": best_candidate.get("resources", {}),
            "cost": self.calculate_cost(applied_performance),
            "improvement": improvements["overall"],
            "savings": improvements["resource"],
            "cost_savings": improvements["cost"],
            "efficiency_gain": improvements["efficiency"],
            "duration": duration,
            "iterations": len(candidates),
            "converged": improvements["overall"] > 0.05,
        }

    def analyze_current_performance(
        self, current_performance: dict[str, float], target_metric: PerformanceMetric
    ) -> dict[str, Any]:
        """Analyze current performance to identify bottlenecks"""
        analysis = {
            "current_value": current_performance.get(target_metric.value, 0.0),
            "target_value": self.performance_targets[target_metric]["target"],
            "gap": 0.0,
            "bottlenecks": [],
            "improvement_potential": 0.0,
        }
        current_value = analysis["current_value"]
        target_value = analysis["target_value"]
        if target_metric == PerformanceMetric.ACCURACY:
            analysis["gap"] = target_value - current_value  # type: ignore[operator]
            analysis["improvement_potential"] = min(1.0, analysis["gap"] / target_value)  # type: ignore[operator]
        elif target_metric == PerformanceMetric.LATENCY:
            analysis["gap"] = current_value - target_value  # type: ignore[operator]
            analysis["improvement_potential"] = (
                min(1.0, analysis["gap"] / current_value) if current_value else 0.0  # type: ignore[operator]
            )
        else:
            analysis["gap"] = target_value - current_value  # type: ignore[operator]
            analysis["improvement_potential"] = min(1.0, analysis["gap"] / target_value)  # type: ignore[operator]
        if current_performance.get("cpu_utilization", 0) > 0.9:
            analysis["bottlenecks"].append("cpu")  # type: ignore[attr-defined]
        if current_performance.get("memory_utilization", 0) > 0.9:
            analysis["bottlenecks"].append("memory")  # type: ignore[attr-defined]
        if current_performance.get("gpu_utilization", 0) > 0.9:
            analysis["bottlenecks"].append("gpu")  # type: ignore[attr-defined]
        return analysis

    async def generate_optimization_candidates(
        self, target_metric: PerformanceMetric, analysis: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Generate optimization candidates"""
        candidates = []
        hp_candidate = await self.tune_hyperparameters(target_metric, analysis)
        candidates.append(hp_candidate)
        arch_candidate = await self.optimize_architecture(target_metric, analysis)
        candidates.append(arch_candidate)
        algo_candidate = await self.select_algorithm(target_metric, analysis)
        candidates.append(algo_candidate)
        data_candidate = await self.optimize_data_pipeline(target_metric, analysis)
        candidates.append(data_candidate)
        return candidates

    async def evaluate_candidates(self, candidates: list[dict[str, Any]], target_metric: PerformanceMetric) -> dict[str, Any]:
        """Evaluate optimization candidates and select best"""
        best_candidate = None
        best_score = 0.0
        for candidate in candidates:
            expected_improvement = candidate.get("expected_improvement", 0.0)
            resource_cost = candidate.get("resource_cost", 1.0)  # not-money: strategy/score computation, not a settled amount
            implementation_complexity = candidate.get("complexity", 0.5)
            score = expected_improvement * 0.6 - resource_cost * 0.2 - implementation_complexity * 0.2
            if score > best_score:
                best_score = score
                best_candidate = candidate
        return best_candidate or {}

    async def apply_optimization(self, candidate: dict[str, Any]) -> dict[str, float]:
        """Apply optimization and return expected performance"""
        base_performance = candidate.get("base_performance", {})
        improvement_factor = candidate.get("expected_improvement", 0.0)
        applied_performance = {}
        for metric, value in base_performance.items():
            if metric == candidate.get("target_metric"):
                applied_performance[metric] = value * (1.0 + improvement_factor)
            else:
                applied_performance[metric] = value * (1.0 + improvement_factor * 0.1)
        return applied_performance

    def calculate_improvements(self, baseline: dict[str, float], optimized: dict[str, float]) -> dict[str, float]:
        """Calculate performance improvements"""
        improvements = {
            "overall": 0.0,
            "resource": 0.0,
            "cost": 0.0,
            "efficiency": 0.0,
        }  # not-money: strategy/score computation, not a settled amount
        baseline_total = sum(baseline.values())
        optimized_total = sum(optimized.values())
        improvements["overall"] = (optimized_total - baseline_total) / baseline_total if baseline_total > 0 else 0.0
        baseline_resources = baseline.get("cpu_cores", 1.0) + baseline.get("memory_gb", 2.0)
        optimized_resources = optimized.get("cpu_cores", 1.0) + optimized.get("memory_gb", 2.0)
        improvements["resource"] = (
            (baseline_resources - optimized_resources) / baseline_resources if baseline_resources > 0 else 0.0
        )
        baseline_cost = self.calculate_cost(baseline)
        optimized_cost = self.calculate_cost(optimized)
        improvements["cost"] = (
            (baseline_cost - optimized_cost) / baseline_cost if baseline_cost > 0 else 0.0
        )  # not-money: strategy/score computation, not a settled amount
        improvements["efficiency"] = improvements["overall"] + improvements["resource"] + improvements["cost"]
        return improvements

    def calculate_cost(self, performance: dict[str, float]) -> float:
        """Calculate cost based on resource usage"""
        cpu_cost = performance.get("cpu_cores", 1.0) * 10.0  # not-money: strategy/score computation, not a settled amount
        memory_cost = performance.get("memory_gb", 2.0) * 2.0  # not-money: strategy/score computation, not a settled amount
        gpu_cost = performance.get("gpu_count", 0.0) * 100.0  # not-money: strategy/score computation, not a settled amount
        storage_cost = performance.get("storage_gb", 50.0) * 0.1  # not-money: strategy/score computation, not a settled amount
        return cpu_cost + memory_cost + gpu_cost + storage_cost

    async def tune_hyperparameters(self, target_metric: PerformanceMetric, analysis: dict[str, Any]) -> dict[str, Any]:
        """Tune hyperparameters for performance optimization"""
        return {  # not-money: strategy/score computation, not a settled amount
            "technique": "hyperparameter_tuning",
            "target_metric": target_metric.value,
            "parameters": {"learning_rate": 0.001, "batch_size": 64, "dropout_rate": 0.1, "weight_decay": 0.0001},
            "expected_improvement": 0.15,
            "resource_cost": 0.1,
            "complexity": 0.3,
        }

    async def optimize_architecture(self, target_metric: PerformanceMetric, analysis: dict[str, Any]) -> dict[str, Any]:
        """Optimize model architecture"""
        return {  # not-money: strategy/score computation, not a settled amount
            "technique": "architecture_optimization",
            "target_metric": target_metric.value,
            "architecture": {"layers": [256, 128, 64], "activations": ["relu", "relu", "tanh"], "normalization": "batch_norm"},
            "expected_improvement": 0.25,
            "resource_cost": 0.2,
            "complexity": 0.7,
        }

    async def select_algorithm(self, target_metric: PerformanceMetric, analysis: dict[str, Any]) -> dict[str, Any]:
        """Select optimal algorithm"""
        return {  # not-money: strategy/score computation, not a settled amount
            "technique": "algorithm_selection",
            "target_metric": target_metric.value,
            "algorithm": "transformer",
            "expected_improvement": 0.2,
            "resource_cost": 0.3,
            "complexity": 0.5,
        }

    async def optimize_data_pipeline(self, target_metric: PerformanceMetric, analysis: dict[str, Any]) -> dict[str, Any]:
        """Optimize data processing pipeline"""
        return {  # not-money: strategy/score computation, not a settled amount
            "technique": "data_optimization",
            "target_metric": target_metric.value,
            "optimizations": {"data_augmentation": True, "batch_normalization": True, "early_stopping": True},
            "expected_improvement": 0.1,
            "resource_cost": 0.05,
            "complexity": 0.2,
        }


class AgentPerformanceService:
    """Main service for advanced agent performance management"""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.meta_learning_engine = MetaLearningEngine()
        self.resource_manager = ResourceManager()
        self.performance_optimizer = PerformanceOptimizer()

    async def create_performance_profile(
        self, agent_id: str, agent_type: str = "agent", initial_metrics: dict[str, float] | None = None
    ) -> AgentPerformanceProfile:
        """Create comprehensive agent performance profile"""
        profile_id = f"perf_{uuid4().hex[:8]}"
        profile = AgentPerformanceProfile(
            profile_id=profile_id,
            agent_id=agent_id,
            agent_type=agent_type,
            performance_metrics=initial_metrics or {},
            learning_strategies=["meta_learning", "transfer_learning"],
            specialization_areas=["general"],
            expertise_levels={},
            performance_history=[],
            benchmark_scores={},
            created_at=datetime.now(UTC),
        )
        self.session.add(profile)
        (await run_in_threadpool(self.session.commit))
        (await run_in_threadpool(self.session.refresh, profile))
        logger.info("Created performance profile %s for agent %s", profile_id, agent_id)
        return profile

    async def update_performance_metrics(
        self, agent_id: str, new_metrics: dict[str, float], task_context: dict[str, Any] | None = None
    ) -> AgentPerformanceProfile:
        """Update agent performance metrics"""
        profile = (
            (
                await run_in_threadpool(
                    self.session.execute, select(AgentPerformanceProfile).where(AgentPerformanceProfile.agent_id == agent_id)
                )
            )
            .scalars()
            .first()
        )
        if not profile:
            profile = await self.create_performance_profile(agent_id, "agent", new_metrics)
        else:
            # rebind copies: in-place .update()/.append() on plain JSON
            # columns is not change-tracked and would silently not persist
            profile.performance_metrics = {**profile.performance_metrics, **new_metrics}
            history_entry = {"timestamp": datetime.now(UTC).isoformat(), "metrics": new_metrics, "context": task_context or {}}
            profile.performance_history = [*profile.performance_history, history_entry][-_MAX_PERFORMANCE_HISTORY:]
            profile.overall_score = self.calculate_overall_score(profile.performance_metrics)
            profile.improvement_trends = self.calculate_improvement_trends(profile.performance_history)
            profile.updated_at = datetime.now(UTC)
            profile.last_assessed = datetime.now(UTC)
            (await run_in_threadpool(self.session.commit))
        return profile

    def calculate_overall_score(self, metrics: dict[str, float]) -> float:
        """Calculate overall performance score"""
        if not metrics:
            return 0.0
        weights = {"accuracy": 0.3, "latency": -0.2, "throughput": 0.2, "efficiency": 0.15, "cost_efficiency": 0.15}
        score = 0.0
        total_weight = 0.0
        for metric, value in metrics.items():
            weight = weights.get(metric, 0.1)
            score += value * weight
            total_weight += weight
        return score / total_weight if total_weight > 0 else 0.0

    def calculate_improvement_trends(self, history: list[dict[str, Any]]) -> dict[str, float]:
        """Calculate performance improvement trends"""
        if len(history) < 2:
            return {}
        trends = {}
        latest_metrics = history[-1]["metrics"]
        previous_metrics = history[-2]["metrics"]
        for metric in latest_metrics:
            if metric in previous_metrics:
                latest_value = latest_metrics[metric]
                previous_value = previous_metrics[metric]
                if previous_value != 0:
                    change = (latest_value - previous_value) / abs(previous_value)
                    trends[metric] = change
        return trends

    async def get_comprehensive_profile(self, agent_id: str) -> dict[str, Any]:
        """Get comprehensive agent performance profile"""
        profile = (
            (
                await run_in_threadpool(
                    self.session.execute, select(AgentPerformanceProfile).where(AgentPerformanceProfile.agent_id == agent_id)
                )
            )
            .scalars()
            .first()
        )
        if not profile:
            return {"error": "Profile not found"}
        return {
            "profile_id": profile.profile_id,
            "agent_id": profile.agent_id,
            "agent_type": profile.agent_type,
            "overall_score": profile.overall_score,
            "performance_metrics": profile.performance_metrics,
            "learning_strategies": profile.learning_strategies,
            "specialization_areas": profile.specialization_areas,
            "expertise_levels": profile.expertise_levels,
            "resource_efficiency": profile.resource_efficiency,
            "cost_per_task": profile.cost_per_task,
            "throughput": profile.throughput,
            "average_latency": profile.average_latency,
            "performance_history": profile.performance_history,
            "improvement_trends": profile.improvement_trends,
            "benchmark_scores": profile.benchmark_scores,
            "ranking_position": profile.ranking_position,
            "percentile_rank": profile.percentile_rank,
            "last_assessed": profile.last_assessed.isoformat() if profile.last_assessed else None,
        }

    async def create_capability(
        self,
        *,
        session: Session,
        agent_id: str,
        capability_name: str,
        capability_type: str,
        domain_area: str,
        skill_level: float,
        specialization_areas: list[str],
    ) -> AgentCapability:
        """Create an agent capability record."""
        capability_id = f"cap_{uuid4().hex[:8]}"
        capability = AgentCapability(
            capability_id=capability_id,
            agent_id=agent_id,
            capability_name=capability_name,
            capability_type=capability_type,
            domain_area=domain_area,
            skill_level=skill_level,
            proficiency_score=min(skill_level / 10.0, 1.0),
            specializations=specialization_areas,
        )
        session.add(capability)
        (await run_in_threadpool(session.commit))
        (await run_in_threadpool(session.refresh, capability))
        logger.info("Created capability %s for agent %s", capability_id, agent_id)
        return capability

    async def list_capabilities(self, agent_id: str) -> list[AgentCapability]:
        """List all capabilities for an agent."""
        return list(
            (
                await run_in_threadpool(
                    self.session.execute, select(AgentCapability).where(AgentCapability.agent_id == agent_id)
                )
            )
            .scalars()
            .all()
        )

    async def get_performance_analytics(self, agent_id: str, period_days: int = 30) -> dict[str, Any]:
        """Get performance analytics for an agent over a time period."""
        profile = (
            (
                await run_in_threadpool(
                    self.session.execute, select(AgentPerformanceProfile).where(AgentPerformanceProfile.agent_id == agent_id)
                )
            )
            .scalars()
            .first()
        )
        capabilities = (
            (
                await run_in_threadpool(
                    self.session.execute, select(AgentCapability).where(AgentCapability.agent_id == agent_id)
                )
            )
            .scalars()
            .all()
        )
        return {
            "agent_id": agent_id,
            "period_days": period_days,
            "overall_score": profile.overall_score if profile else 0.0,
            "performance_metrics": profile.performance_metrics if profile else {},
            "improvement_trends": profile.improvement_trends if profile else {},
            "capability_count": len(capabilities),
            "top_capabilities": [
                {"name": c.capability_name, "skill_level": c.skill_level, "proficiency": c.proficiency_score}
                for c in sorted(capabilities, key=lambda x: x.skill_level, reverse=True)[:5]
            ],
        }
