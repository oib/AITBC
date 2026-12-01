"""Pins for #3729: no stale "ait-hub" chain default; timestamps are UTC-aware."""

from __future__ import annotations

import inspect

from gpu_service.config import settings
from gpu_service.domain.gpu_market import GPURegistry


def test_gpu_registry_has_no_stale_chain_default() -> None:
    """The model must not stamp rows with the retired 'ait-hub' chain."""
    assert GPURegistry(id="g1", miner_id="m1").chain_id == ""
    assert '"ait-hub"' not in inspect.getsource(GPURegistry)


def test_settings_default_chain_is_current() -> None:
    assert settings.default_chain_id != "ait-hub"


def test_domain_module_has_no_ait_hub_literal() -> None:
    import gpu_service.domain.gpu_market as mod

    assert '"ait-hub"' not in inspect.getsource(mod)


def test_registry_timestamp_is_utc_aware() -> None:
    gpu = GPURegistry(id="g1", miner_id="m1")
    assert gpu.created_at.tzinfo is not None
