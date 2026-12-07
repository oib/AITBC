"""Pins for AUDIT-LAND-SHOP-GATE-EMPTY-ALLOWLIST-FAILS-SILENT-1 (#4415).

/health must not report ready while SHOP_GATE_SERVICE_TYPES is empty —
every gated call would 403.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import aitbc.shop_gate as shop_gate

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_4415", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)


async def _hwaccel_ok() -> None:
    return None


def test_health_not_ready_when_allowlist_empty(monkeypatch) -> None:
    monkeypatch.setattr(ffmpeg_main, "_require_hwaccel", _hwaccel_ok)
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset())
    body = asyncio.run(ffmpeg_main.health())
    assert body["ready"] is False
    assert body["shop_gate_service_types"] == []


def test_health_ready_when_allowlist_configured(monkeypatch) -> None:
    monkeypatch.setattr(ffmpeg_main, "_require_hwaccel", _hwaccel_ok)
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ffmpeg"}))
    body = asyncio.run(ffmpeg_main.health())
    assert body["ready"] is True
    assert body["shop_gate_service_types"] == ["ffmpeg"]
