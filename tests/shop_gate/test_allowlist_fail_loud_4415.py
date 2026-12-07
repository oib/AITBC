"""Pins for AUDIT-LAND-SHOP-GATE-EMPTY-ALLOWLIST-FAILS-SILENT-1 (#4415).

An empty ``SHOP_GATE_SERVICE_TYPES`` made every gated call return 403 while
the unit started and reported healthy — nothing signalled the misconfig
until node2's whisper/ffmpeg refused all paid work. The gate now fails
loud: an ERROR at import plus a ``service_types_allowlist()`` accessor the
unit health/readiness probes consult.
"""

from __future__ import annotations

import importlib
import logging
import os

import pytest

import aitbc.shop_gate as shop_gate


def test_allowlist_accessor_reflects_configured_types(monkeypatch) -> None:
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"whisper", "ffmpeg"}))
    assert shop_gate.service_types_allowlist() == frozenset({"whisper", "ffmpeg"})


def test_empty_allowlist_logs_startup_error(monkeypatch, caplog) -> None:
    """Reloading the module with the env unset must emit the loud startup
    error — this is the signal that was missing when #4384 shipped."""
    original = os.environ.get("SHOP_GATE_SERVICE_TYPES")
    original_types = shop_gate.SHOP_GATE_SERVICE_TYPES
    try:
        monkeypatch.setenv("SHOP_GATE_SERVICE_TYPES", "")
        with caplog.at_level(logging.ERROR, logger="aitbc.shop_gate"):
            importlib.reload(shop_gate)
        assert shop_gate.SHOP_GATE_SERVICE_TYPES == frozenset()
        assert any("SHOP_GATE_SERVICE_TYPES" in r.getMessage() for r in caplog.records)
    finally:
        if original is None:
            monkeypatch.delenv("SHOP_GATE_SERVICE_TYPES", raising=False)
        else:
            monkeypatch.setenv("SHOP_GATE_SERVICE_TYPES", original)
        importlib.reload(shop_gate)
    assert shop_gate.SHOP_GATE_SERVICE_TYPES == original_types


def test_configured_allowlist_stays_quiet_on_reload(monkeypatch, caplog) -> None:
    original = os.environ.get("SHOP_GATE_SERVICE_TYPES")
    original_types = shop_gate.SHOP_GATE_SERVICE_TYPES
    try:
        monkeypatch.setenv("SHOP_GATE_SERVICE_TYPES", "whisper")
        with caplog.at_level(logging.ERROR, logger="aitbc.shop_gate"):
            importlib.reload(shop_gate)
        assert shop_gate.SHOP_GATE_SERVICE_TYPES == frozenset({"whisper"})
        assert not any("SHOP_GATE_SERVICE_TYPES is empty" in r.getMessage() for r in caplog.records)
    finally:
        if original is None:
            monkeypatch.delenv("SHOP_GATE_SERVICE_TYPES", raising=False)
        else:
            monkeypatch.setenv("SHOP_GATE_SERVICE_TYPES", original)
        importlib.reload(shop_gate)
    assert shop_gate.SHOP_GATE_SERVICE_TYPES == original_types


@pytest.fixture(autouse=True)
def _restore_module_state():
    """Reload pins mutate the module global; guarantee a clean value after."""
    yield
    importlib.reload(shop_gate)
