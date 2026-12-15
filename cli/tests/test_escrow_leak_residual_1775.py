"""ESCROW-LEAK-RESIDUAL-1 (#1775): pre-escrow validation ordering and
post-lock failure coverage for the market CLI ``sw_job_*`` runners.

Every path that can fail between ``_escrow_create`` and escrow release must
either happen before the lock or attempt ``_refund_orphaned_escrow`` — these
escrows have no job row, so no sweeper ever reclaims them.
"""

import json
import urllib.request
from types import SimpleNamespace
from typing import Any, cast

import click
import pytest

import aitbc_cli.commands.market.jobs as jobs_mod


def _ctx() -> click.Context:
    return cast(click.Context, SimpleNamespace(obj={}))


def _config() -> Any:
    return SimpleNamespace(
        hub_proposer_id="0xPROP",
        blockchain_rpc_api_key=None,
        hub_discovery_url="https://hub.example.net",
        blockchain_rpc_url="http://127.0.0.1:8202",
        coordinator_api_url=None,
    )


def _offer(service_type: str = "hermes", **over: Any) -> dict[str, Any]:
    offer = {
        "service_type": service_type,
        "model": "m",
        "price": "1",
        "price_unit": "per_minute",
        "provider_address": "0xP",
        "offer_id": "o1",
        "public_endpoint": "http://127.0.0.1:8270",
    }
    offer.update(over)
    return offer


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._body = json.dumps(payload).encode()

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]


@pytest.fixture
def escrow_spy(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[tuple[str, str, str]]]:
    """Stub escrow create (recorded) + capture refund_escrow calls."""
    creates: list[Any] = []
    refunds: list[tuple[str, str, str]] = []
    monkeypatch.setattr(jobs_mod, "get_config", _config)
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")

    def _create(*a: Any, **kw: Any) -> str:
        creates.append((a, kw))
        return "contract-1"

    monkeypatch.setattr(jobs_mod, "_escrow_create", _create)
    monkeypatch.setattr(jobs_mod, "_wait_for_escrow_lock_sealed", lambda *a, **kw: True)
    monkeypatch.setattr(jobs_mod, "_refund_registered_market_job", lambda *a, **kw: False)
    monkeypatch.setattr(jobs_mod, "_paid_shop_headers", lambda *a, **kw: {})

    def _refund(ctx: Any, job_id: str, reason: str) -> dict[str, Any]:
        refunds.append((job_id, reason, "ok"))
        return {"refunded": True}

    monkeypatch.setattr(jobs_mod, "refund_escrow", _refund)
    return creates, refunds


# --- pre-lock ordering: failures must happen BEFORE _escrow_create ---------


def test_ollama_unsafe_scheme_never_locks_escrow(
    escrow_spy: tuple[list[Any], list[Any]],
) -> None:
    creates, refunds = escrow_spy
    offer = _offer("ollama", price_unit="per_1k_tokens", endpoint="file:///etc/passwd")
    offer.pop("public_endpoint")
    with pytest.raises(click.Abort):
        jobs_mod._run_ollama(_ctx(), offer, "prompt", "0xB", "dead", 512, False, "json")
    assert creates == []
    assert refunds == []


def test_whisper_missing_file_never_locks_escrow(
    escrow_spy: tuple[list[Any], list[Any]],
) -> None:
    creates, refunds = escrow_spy
    offer = _offer("whisper", price_unit="per_audio_min")
    with pytest.raises(FileNotFoundError):
        jobs_mod._run_whisper(_ctx(), offer, "/nonexistent/audio.wav", "0xB", "dead", None, "transcribe", "text", "json")
    assert creates == []
    assert refunds == []


def test_ffmpeg_missing_file_never_locks_escrow(
    escrow_spy: tuple[list[Any], list[Any]],
) -> None:
    creates, refunds = escrow_spy
    offer = _offer("ffmpeg", price_unit="per_processing_hour")
    with pytest.raises(FileNotFoundError):
        jobs_mod._run_ffmpeg(_ctx(), offer, "/nonexistent/video.mp4", "0xB", "dead", "mp4", "h264", "1080p", "4M", "json")
    assert creates == []
    assert refunds == []


# --- post-lock coverage: every failure refunds ----------------------------


def test_ollama_keyboard_interrupt_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    def _boom(req: Any, timeout: int = 0) -> Any:
        raise KeyboardInterrupt()

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    offer = _offer("ollama", price_unit="per_1k_tokens")
    with pytest.raises(KeyboardInterrupt):
        jobs_mod._run_ollama(_ctx(), offer, "prompt", "0xB", "dead", 512, False, "json")
    assert len(creates) == 1
    assert len(refunds) == 1
    assert refunds[0][1] == "job_failed"


def test_hermes_keyboard_interrupt_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def post(self, *a: Any, **kw: Any) -> Any:
            raise KeyboardInterrupt()

    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", _Client)
    with pytest.raises(KeyboardInterrupt):
        jobs_mod._run_hermes(_ctx(), _offer(), "hi", 60, "0xB", "dead", "json")
    assert len(creates) == 1
    assert len(refunds) == 1


def test_hermes_non_dict_response_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def post(self, *a: Any, **kw: Any) -> Any:
            return ["not", "a", "dict"]

    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", _Client)
    with pytest.raises(click.Abort):
        jobs_mod._run_hermes(_ctx(), _offer(), "hi", 60, "0xB", "dead", "json")
    assert len(creates) == 1
    assert len(refunds) == 1


def test_hermes_malformed_duration_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def post(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return {"status": "completed", "duration_minutes": "abc", "text": "hi"}

    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", _Client)
    with pytest.raises(click.Abort):
        jobs_mod._run_hermes(_ctx(), _offer(price_unit="per_processing_hour"), "hi", 60, "0xB", "dead", "json")
    assert len(creates) == 1
    assert creates[0][0][4] == jobs_mod.Decimal("1")
    assert len(refunds) == 1


def test_hermes_nan_duration_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def post(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return {"status": "completed", "duration_minutes": "NaN", "text": "hi"}

    monkeypatch.setattr(jobs_mod, "AITBCHTTPClient", _Client)
    with pytest.raises(click.Abort):
        jobs_mod._run_hermes(_ctx(), _offer(), "hi", 60, "0xB", "dead", "json")
    assert len(creates) == 1
    assert len(refunds) == 1


def test_ollama_non_dict_response_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp([1, 2, 3])

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("ollama", price_unit="per_1k_tokens")
    with pytest.raises(click.Abort):
        jobs_mod._run_ollama(_ctx(), offer, "prompt", "0xB", "dead", 512, False, "json")
    assert len(creates) == 1
    assert len(refunds) == 1


def test_ollama_malformed_eval_count_refunds(escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    creates, refunds = escrow_spy

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp({"response": "hi", "eval_count": "lots"})

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("ollama", price_unit="per_1k_tokens")
    with pytest.raises(click.Abort):
        jobs_mod._run_ollama(_ctx(), offer, "prompt", "0xB", "dead", 512, False, "json")
    assert len(creates) == 1
    assert len(refunds) == 1


def test_whisper_malformed_duration_refunds(
    escrow_spy: tuple[list[Any], list[Any]], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    creates, refunds = escrow_spy
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp({"text": "hi", "duration_minutes": "bogus"})

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("whisper", price_unit="per_audio_min")
    with pytest.raises(click.Abort):
        jobs_mod._run_whisper(_ctx(), offer, str(audio), "0xB", "dead", None, "transcribe", "text", "json")
    assert len(creates) == 1
    assert creates[0][0][4] == jobs_mod.Decimal("1")
    assert len(refunds) == 1


def test_ffmpeg_malformed_hours_refunds(
    escrow_spy: tuple[list[Any], list[Any]], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    creates, refunds = escrow_spy
    video = tmp_path / "v.mp4"
    video.write_bytes(b"ftyp")

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp({"processing_time_hours": {"bad": "shape"}})

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("ffmpeg", price_unit="per_processing_hour")
    with pytest.raises(click.Abort):
        jobs_mod._run_ffmpeg(_ctx(), offer, str(video), "0xB", "dead", "mp4", "h264", "1080p", "4M", "json")
    assert len(creates) == 1
    assert creates[0][0][4] == jobs_mod.Decimal("1")
    assert len(refunds) == 1


# --- MARKET-ESCROW-STRAND-1 (#2953): lock amount respects the offer floor ---


def test_ollama_subminimum_estimate_locks_offer_minimum(
    escrow_spy: tuple[list[Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproducer: 512 tokens at 0.001 AIT/1k estimates 0.000512, but the
    market floor is one billed unit. Registration and the on-chain lock must
    both use 0.001 — otherwise registration 400s and the raw lock proceeds."""
    creates, refunds = escrow_spy
    registered: list[Any] = []

    def _headers(*a: Any) -> dict[str, str]:
        registered.append(a)
        return {}

    monkeypatch.setattr(jobs_mod, "_paid_shop_headers", _headers)

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp({"response": "hi", "eval_count": 1})

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("ollama", price="0.001", price_unit="per_1k_tokens")
    jobs_mod._run_ollama(_ctx(), offer, "prompt", "0xB", "dead", 512, False, "json")
    assert len(creates) == 1
    assert creates[0][0][4] == jobs_mod.Decimal("0.001")
    assert registered[0][-1] == jobs_mod.Decimal("0.001")
    assert refunds == []


def test_offer_minimum_helper_only_raises_below_floor() -> None:
    offer = _offer("ollama", price="0.001", price_unit="per_1k_tokens")
    assert jobs_mod._lock_amount_respecting_offer_minimum(offer, jobs_mod.Decimal("0.000512")) == jobs_mod.Decimal("0.001")
    assert jobs_mod._lock_amount_respecting_offer_minimum(offer, jobs_mod.Decimal("0.002")) == jobs_mod.Decimal("0.002")


# --- MARKET-TRANSCRIBE-FFPROBE-SILENT-ZERO-1 (#4737): a failed duration
# probe must warn and fall back honestly, never print a silent 0.00 min ---


def _write_wav(path: Any, seconds: float = 1.0, rate: int = 8000) -> None:
    import wave as _wave

    with _wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(seconds * rate))


def _ffprobe_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _gone(*a: Any, **kw: Any) -> Any:
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(jobs_mod.subprocess, "run", _gone)


def test_audio_duration_ffprobe_missing_falls_back_to_wave(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """ffprobe absent + PCM wav -> the stdlib wave reader still prices the job."""
    _ffprobe_missing(monkeypatch)
    audio = tmp_path / "a.wav"
    _write_wav(audio, seconds=30.0, rate=8000)
    assert jobs_mod._audio_duration_seconds(str(audio)) == pytest.approx(30.0)


def test_audio_duration_both_probes_fail_returns_none(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _ffprobe_missing(monkeypatch)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"ID3\x04\x00not really audio")
    assert jobs_mod._audio_duration_seconds(str(audio)) is None


def test_audio_duration_ffprobe_success_unchanged(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Probe:
        stdout = "42.5\n"

    monkeypatch.setattr(jobs_mod.subprocess, "run", lambda *a, **kw: _Probe())
    audio = tmp_path / "a.bin"
    audio.write_bytes(b"whatever")
    assert jobs_mod._audio_duration_seconds(str(audio)) == pytest.approx(42.5)


def test_whisper_missing_ffprobe_warns_and_locks_offer_minimum(
    escrow_spy: tuple[list[Any], list[Any]],
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """ffprobe absent + file wave can't read -> warn once, estimate 0, and the
    lock still rises to the offer minimum — never a silent ``0.00 min``."""
    creates, refunds = escrow_spy
    _ffprobe_missing(monkeypatch)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"ID3\x04\x00not really audio")

    def _resp(req: Any, timeout: int = 0) -> Any:
        return _FakeResp({"text": "hi", "duration_minutes": 0.5})

    monkeypatch.setattr(urllib.request, "urlopen", _resp)
    offer = _offer("whisper", price="0.02", price_unit="per_audio_min")
    jobs_mod._run_whisper(_ctx(), offer, str(audio), "0xB", "dead", None, "transcribe", "text", "json")
    # No live click context in the harness -> status lines (warning/info)
    # land on stdout rather than stderr.
    out = capsys.readouterr().out
    assert "Could not probe audio duration" in out
    assert "Audio duration: unknown min" in out
    assert "Audio duration: 0.00 min" not in out
    assert len(creates) == 1
    assert creates[0][0][4] == jobs_mod.Decimal("0.02")
    assert refunds == []
