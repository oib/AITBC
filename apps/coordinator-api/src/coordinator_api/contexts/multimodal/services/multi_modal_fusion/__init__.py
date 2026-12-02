"""
Multi-Modal Fusion Service - Modular Implementation
Service facade for backward compatibility with the original monolithic file

This module provides a modular structure for multi-modal fusion:
- neural_modules.py: PyTorch neural network components (CrossModalAttention, MultiModalTransformer, AdaptiveModalityWeighting)
- fusion_engine.py: Main MultiModalFusionEngine class for fusion operations

The original multi_modal_fusion.py has been deprecated in favor of this modular structure.

Import structure (MEM-TORCH-LAZY-1 #3818): the fusion engine is import-time
cheap — its torch/numpy use sits behind deferred-import shims — so it is
statically re-exported here. The neural module classes are torch-bound at
their own module import time (they define torch.nn.Module subclasses), so
they resolve lazily through PEP 562 ``__getattr__`` on first access.
``from ...multi_modal_fusion import CrossModalAttention`` still works
unchanged, and importing this package never pulls torch/numpy/sklearn.
"""

import importlib
from typing import Any

from .fusion_engine import MultiModalFusionEngine

_LAZY_EXPORTS = {
    "AdaptiveModalityWeighting": ".neural_modules",
    "CrossModalAttention": ".neural_modules",
    "MultiModalTransformer": ".neural_modules",
}

__all__ = ["CrossModalAttention", "MultiModalTransformer", "AdaptiveModalityWeighting", "MultiModalFusionEngine"]


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name], __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
