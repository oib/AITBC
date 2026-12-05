"""AUDIT-EDGE pins for #3766 — whisper duration cap must bound decoded audio,
not the buyer-controlled container header.

The WebM/Matroska Duration element is an unchecksummed float: rewriting it to
60 s let a 30-minute upload pass the header probe, decode ~115 MB of PCM, and
get billed at the header's minute count because settlement clamps the
attested cost to the escrow lock the CLI sized from that same header.

Pinned here:

* ``_decode_audio_guarded`` stops decoding the moment resampler output
  exceeds ``_MAX_AUDIO_SECONDS`` of 16 kHz mono samples — a container whose
  header lies can no longer buy unbounded decode/memory;
* ``_transcribe_sync`` refuses decoded audio longer than the job's paid
  allowance (escrow lock / per-audio-minute unit price, carried on the
  market verify response) with ``_PaidAllowanceExceeded`` before the model
  runs;
* ``_transcribe_job`` maps that refusal to HTTP 402;
* ``_paid_audio_seconds`` returns None for non-per-audio-minute offers and
  unpriceable/missing fields (older market builds keep prior behaviour).
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as whisper_main  # noqa: E402


class _FakeFrame:
    """Stand-in for an av.AudioFrame — only ``to_ndarray`` is consumed."""

    def __init__(self, samples: int) -> None:
        self._samples = samples

    def to_ndarray(self):
        return np.zeros((1, self._samples), dtype=np.float32)


class _FakeResampler:
    def __init__(self, chunk: int) -> None:
        self._chunk = chunk

    def resample(self, frame):
        if frame is None:
            return []
        return [_FakeFrame(self._chunk)]


class _FakeContainer:
    def __init__(self, n_frames: int) -> None:
        self._n_frames = n_frames

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def streams(self):
        return [SimpleNamespace(type="audio")]

    def decode(self, stream):
        return iter([object()] * self._n_frames)


def _install_fake_av(monkeypatch, n_frames: int, chunk: int) -> None:
    """Feed ``_decode_audio_guarded`` synthetic PCM without needing PyAV.

    ``import av`` inside the function binds whatever sits in ``sys.modules``,
    so a namespace object is enough — the unfixed code drives the same fake.
    """
    fake = SimpleNamespace(
        open=lambda *a, **k: _FakeContainer(n_frames),
        AudioResampler=lambda **k: _FakeResampler(chunk),
    )
    monkeypatch.setitem(sys.modules, "av", fake)


def test_decode_aborts_past_sample_cap(monkeypatch) -> None:
    """#3766: a lying header must not buy unbounded decode — the resampler
    output itself is counted and the decode aborts past the cap."""
    monkeypatch.setattr(whisper_main, "_MAX_AUDIO_SAMPLES", 100, raising=False)
    _install_fake_av(monkeypatch, n_frames=5, chunk=30)  # 150 > 100
    try:
        result = whisper_main._decode_audio_guarded("lying.webm")
    # pin observes any refusal shape unfixed
    except Exception as exc:  # noqa: BLE001
        assert type(exc).__name__ == "_AudioTooLongError", f"unexpected refusal: {exc!r}"
    else:
        pytest.fail(f"decode returned {result.shape} samples past the cap")


def test_decode_under_cap_returns_pcm(monkeypatch) -> None:
    """Same fake under the cap still decodes — the bound is a ceiling, not a
    refusal of legitimate audio."""
    monkeypatch.setattr(whisper_main, "_MAX_AUDIO_SAMPLES", 200, raising=False)
    _install_fake_av(monkeypatch, n_frames=5, chunk=30)  # 150 <= 200
    result = whisper_main._decode_audio_guarded("honest.webm")
    assert result.shape == (150,)
    assert result.dtype == np.float32


def test_transcribe_sync_refuses_audio_beyond_paid_allowance(monkeypatch, tmp_path) -> None:
    """#3766: decoded length — not the header — decides affordability. A job
    whose escrow covers one minute must not transcribe thirty."""
    monkeypatch.setattr(whisper_main, "_decode_audio_guarded", lambda p: np.zeros(16000 * 120, dtype=np.float32))

    class _M:
        def transcribe(self, *a, **k):
            raise AssertionError("model must not run past the paid allowance")

    monkeypatch.setattr(whisper_main, "_model", _M())
    f = tmp_path / "a.wav"
    f.write_bytes(b"RIFF")
    try:
        whisper_main._transcribe_sync(str(f), None, "transcribe", 5, paid_seconds=60.0)
    # pin observes any refusal shape unfixed
    except Exception as exc:  # noqa: BLE001
        assert type(exc).__name__ == "_PaidAllowanceExceeded", f"unexpected refusal: {exc!r}"
    else:
        pytest.fail("transcribe ran on audio the escrow does not cover")


def test_transcribe_job_maps_paid_refusal_to_402(monkeypatch, tmp_path) -> None:
    """#3766: the refusal reaches the client as 402 Payment Required, not a
    500 and not silent underbilling."""
    monkeypatch.setattr(whisper_main, "_model", object())
    monkeypatch.setattr(whisper_main, "_probe_duration", lambda p: 30.0)
    monkeypatch.setattr(whisper_main, "_inflight", 0)
    monkeypatch.setattr(whisper_main, "_decode_audio_guarded", lambda p: np.zeros(16000 * 120, dtype=np.float32))
    f = tmp_path / "a.webm"
    f.write_bytes(b"x")
    job = {"price_unit": "per_audio_min", "escrow_amount": "1.0", "unit_price": "1.0"}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(whisper_main._transcribe_job(str(f), None, "transcribe", 5, job))
    assert ei.value.status_code == 402


def test_paid_audio_seconds_from_lock_and_unit_price() -> None:
    """escrow / unit price = covered minutes; 1.0 / 1.0 per_audio_min -> 60 s."""
    job = {"price_unit": "per_audio_min", "escrow_amount": "2.0", "unit_price": "1.0"}
    assert whisper_main._paid_audio_seconds(job) == pytest.approx(120.0)


def test_paid_audio_seconds_none_for_flat_price_and_missing_fields() -> None:
    """Flat-price offers have no underbilling vector; absent fields (older
    market builds) must degrade to the previous behaviour, not refuse."""
    assert whisper_main._paid_audio_seconds({"price_unit": "per_1k_tokens"}) is None
    assert whisper_main._paid_audio_seconds({"price_unit": "per_audio_min"}) is None
    assert whisper_main._paid_audio_seconds({"price_unit": "per_audio_min", "escrow_amount": "x", "unit_price": "1"}) is None
    assert whisper_main._paid_audio_seconds(None) is None
