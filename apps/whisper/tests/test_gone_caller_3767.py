"""Pins for AUDIT-WH-GONE-CALLER-STILL-BILLED-1 (#3767).

A caller that gave up was still transcribed to completion and the final
duration_minutes billing report still posted — every caller (miner 180s,
CLI 300s, A2A executor 600s, node2 nginx 600s) gives up long before the
service's own 3600s limit.

Desired behaviour: after the decode, a disconnected caller gets a
non-final billing report (metrics on record, escrow unsettled) and a 499;
a connected caller gets the normal final report. The decode timeout
default aligns with the caller/proxy envelope at 600s.
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_APP_ROOT = Path(__file__).resolve().parents[3]
_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

_spec = importlib.util.spec_from_file_location("aitbc_whisper_main_3767", _MAIN_PATH)
whisper = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_whisper_main_3767"] = whisper
_spec.loader.exec_module(whisper)


def _request(gone: bool):
    return SimpleNamespace(
        headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-1"},
        is_disconnected=AsyncMock(return_value=gone),
    )


@pytest.mark.asyncio
async def test_gone_caller_gets_nonfinal_report_and_499(monkeypatch):
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(whisper, "report_request_billing", report)
    resp = await whisper._billing_gate(  # noqa: SLF001
        _request(True), {"duration_minutes": 2.5}, "0xprovider"
    )
    assert resp is not None and resp.status_code == 499
    report.assert_awaited_once()
    _, kwargs = report.await_args
    assert kwargs.get("final") is False
    assert kwargs.get("provider_address") == "0xprovider"


@pytest.mark.asyncio
async def test_connected_caller_passes_gate_for_final_report(monkeypatch):
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(whisper, "report_request_billing", report)
    resp = await whisper._billing_gate(  # noqa: SLF001
        _request(False), {"duration_minutes": 2.5}, "0xprovider"
    )
    assert resp is None
    report.assert_not_awaited()  # the caller's own final report runs next


def test_timeout_default_aligns_with_callers_and_proxy():
    """3600s let decodes finish for callers that gave up at 180-600s;
    the default now matches the outermost bound (nginx proxy_read_timeout
    and the A2A executor, both 600s)."""
    assert whisper._TRANSCRIBE_TIMEOUT_SECONDS == 600.0  # noqa: SLF001
    conf = (_APP_ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text()
    start = conf.index("location /whisper/")
    block = conf[start : conf.index("\n    }", start)]
    assert "proxy_read_timeout 600s" in block


def test_source_order_gate_before_final_billing():
    src = _MAIN_PATH.read_text()
    gate = src.index("gated = await _billing_gate(request, metrics, provider_address)")
    final = src.index("await report_request_billing(request, metrics, provider_address=provider_address)")
    assert gate < final
