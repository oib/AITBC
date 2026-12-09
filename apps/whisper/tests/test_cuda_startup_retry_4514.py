"""#4514: CUDA device visibility is racy across host/boot restarts — the incus
unix-char devices arrive with the container but the shared host driver may
still be reinitializing, and nvidia-persistenced cannot manage persistence
inside an unprivileged container (deliberately masked fleet-wide). The
service must retry a CUDA-absence-shaped startup failure inside a bounded
window instead of hard-failing once — and must NOT retry genuine config
errors, which would burn the window before surfacing.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as whisper_main  # noqa: E402


def _stub_av(monkeypatch):
    av = types.ModuleType("av")
    av.__version__ = "12.0"
    monkeypatch.setitem(sys.modules, "av", av)


def _stub_whisper(monkeypatch, behavior):
    """Install a fake faster_whisper whose WhisperModel follows `behavior`.

    behavior: list of outcomes consumed in order — "ok" or an exception
    instance to raise. The last entry repeats when exhausted.
    """
    calls = {"n": 0}

    class FakeWhisperModel:
        def __init__(self, *args, **kwargs):
            idx = min(calls["n"], len(behavior) - 1)
            outcome = behavior[idx]
            calls["n"] += 1
            if isinstance(outcome, BaseException):
                raise outcome

    fw = types.ModuleType("faster_whisper")
    fw.WhisperModel = FakeWhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", fw)
    return calls


async def _run_lifespan_startup():
    """Drive the lifespan up to (but not through) the yield."""
    cm = whisper_main.lifespan(whisper_main.app)
    agen = cm.__aenter__()
    return await agen


@pytest.mark.asyncio
async def test_cuda_absence_retries_until_device_appears(monkeypatch):
    _stub_av(monkeypatch)
    calls = _stub_whisper(
        monkeypatch,
        [
            RuntimeError("CUDA failed with error no CUDA-capable device is detected"),
            RuntimeError("CUDA failed with error no CUDA-capable device is detected"),
            "ok",
        ],
    )
    monkeypatch.setattr(whisper_main, "_device", "cuda")
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_WINDOW", 30.0)
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_INTERVAL", 0.01)
    await _run_lifespan_startup()
    assert calls["n"] == 3  # two transient failures, then success


@pytest.mark.asyncio
async def test_cuda_absence_gives_up_after_the_window(monkeypatch):
    _stub_av(monkeypatch)
    _stub_whisper(monkeypatch, [RuntimeError("no CUDA-capable device is detected")])
    monkeypatch.setattr(whisper_main, "_device", "cuda")
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_WINDOW", 0.02)
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_INTERVAL", 0.01)

    # force monotonic forward so the window expires fast regardless of sleep granularity
    clock = {"t": 1000.0}
    real_monotonic = whisper_main.time.monotonic

    def advancing():
        clock["t"] += 0.02
        return clock["t"]

    monkeypatch.setattr(whisper_main.time, "monotonic", advancing)
    try:
        with pytest.raises(RuntimeError, match="no CUDA-capable device"):
            await _run_lifespan_startup()
    finally:
        monkeypatch.setattr(whisper_main.time, "monotonic", real_monotonic)


@pytest.mark.asyncio
async def test_non_cuda_errors_never_retry(monkeypatch):
    _stub_av(monkeypatch)
    calls = _stub_whisper(monkeypatch, [RuntimeError("model revision not found on the hub")])
    monkeypatch.setattr(whisper_main, "_device", "cuda")
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_WINDOW", 30.0)
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_INTERVAL", 0.01)
    with pytest.raises(RuntimeError, match="model revision"):
        await _run_lifespan_startup()
    assert calls["n"] == 1  # no retry — surfaced immediately


@pytest.mark.asyncio
async def test_cpu_device_never_retries_cuda_errors(monkeypatch):
    _stub_av(monkeypatch)
    calls = _stub_whisper(monkeypatch, [RuntimeError("no CUDA-capable device is detected")])
    monkeypatch.setattr(whisper_main, "_device", "cpu")
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_WINDOW", 30.0)
    monkeypatch.setattr(whisper_main, "_CUDA_STARTUP_RETRY_INTERVAL", 0.01)
    with pytest.raises(RuntimeError):
        await _run_lifespan_startup()
    assert calls["n"] == 1


def test_absence_classifier_is_narrow():
    assert whisper_main._is_cuda_absence(RuntimeError("CUDA failed with error no CUDA-capable device is detected"))
    assert not whisper_main._is_cuda_absence(RuntimeError("model revision not found"))
    assert not whisper_main._is_cuda_absence(RuntimeError("out of memory"))
