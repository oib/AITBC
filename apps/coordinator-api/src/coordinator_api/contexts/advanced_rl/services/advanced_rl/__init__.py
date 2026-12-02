"""
Advanced Reinforcement Learning Service - Modular Implementation
Service facade for backward compatibility with the original monolithic file

This module provides a modular structure for RL algorithms:
- agents/: Neural network agent implementations (PPO, SAC, Rainbow DQN)
- engine.py: Main AdvancedReinforcementLearningEngine class
- market_optimizer.py: Strategy optimization facade
- algorithms/: Algorithm-specific implementations (future enhancement)

The original advanced_reinforcement_learning.py has been deprecated in favor of this modular structure.

Import structure (MEM-TORCH-LAZY-1 #3818): the engine and market optimizer
are import-time cheap — their torch/numpy use sits behind deferred-import
shims — so they are statically re-exported here. The agent classes are
torch-bound at their own module import time (they define torch.nn.Module
subclasses), so they resolve lazily through PEP 562 ``__getattr__`` on
first access. ``from ...services.advanced_rl import PPOAgent`` still works
unchanged, and importing this package never pulls torch/numpy/sklearn.
"""

import importlib
from typing import Any

from .engine import AdvancedReinforcementLearningEngine
from .market_optimizer import MarketStrategyOptimizer

_LAZY_EXPORTS = {
    "PPOAgent": ".agents",
    "RainbowDQNAgent": ".agents",
    "SACAgent": ".agents",
}

__all__ = [
    "AdvancedReinforcementLearningEngine",
    "MarketStrategyOptimizer",
    "PPOAgent",
    "SACAgent",
    "RainbowDQNAgent",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name], __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
