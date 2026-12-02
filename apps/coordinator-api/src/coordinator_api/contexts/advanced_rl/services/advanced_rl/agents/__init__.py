"""
RL Agent implementations for Advanced Reinforcement Learning

Lazy re-exports (PEP 562, MEM-TORCH-LAZY-1 #3818): the agent modules define
``torch.nn.Module`` subclasses, so importing them is inherently torch-bound.
Resolving them lazily keeps ``import``-ing this package — or any parent
package on the coordinator-api startup chain — from pulling torch into
memory when no RL endpoint is ever hit. ``from .agents import PPOAgent``
still resolves through ``__getattr__``.
"""

import importlib
from typing import Any

_LAZY_EXPORTS = {
    "PPOAgent": ".ppo_agent",
    "RainbowDQNAgent": ".rainbow_dqn_agent",
    "SACAgent": ".sac_agent",
}

__all__ = ["PPOAgent", "SACAgent", "RainbowDQNAgent"]


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name], __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
