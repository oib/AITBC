"""PLAYER-G3-PROCESS-EMPTY-ERROR-LINE-1 (#4921): ``aitbc market process``
(and its ``transcribe``/``hermes`` siblings) must print an inner refusal
once — not wrap it in a second, empty ``Error processing video: `` line.

Game 3 S96 step 1: ``market process --offer-id-or-plugin-id <whisper
offer>`` printed the correct service-type refusal (``error()`` +
``click.Abort`` inside ``_require_offer_service_type``), then the command's
bare ``except Exception`` caught the Abort — whose ``str()`` is empty —
and emitted ``Error processing video: `` with nothing after it. ``run_job``
already carries the #2438 pass-through (``except (click.Abort, CLIError):
raise``); the three job commands get the same guard.
"""

from typing import Any

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.jobs as jobs_mod
from aitbc_cli.commands.market import market


def _offer(service_type: str, **over: Any) -> dict[str, Any]:
    offer = {
        "service_type": service_type,
        "model": "base",
        "price": "1",
        "price_unit": "per_audio_min",
        "provider_address": "0xP",
        "offer_id": "sw_offer_x",
        "public_endpoint": "http://127.0.0.1:8110",
    }
    offer.update(over)
    return offer


@pytest.fixture
def runner():
    return CliRunner()


def _patch_command(monkeypatch: pytest.MonkeyPatch, offer: dict[str, Any]) -> None:
    monkeypatch.setattr(jobs_mod, "_resolve_offer", lambda ctx, oid: offer)
    monkeypatch.setattr(jobs_mod, "get_market_wallet", lambda *a, **kw: ("0xB", "dead", "test"))


def _all_output(result) -> str:
    return f"{result.output}{getattr(result, 'stderr', '') or ''}"


@pytest.mark.unit
def test_process_whisper_offer_refusal_prints_once(runner, monkeypatch, tmp_path):
    """The player's exact repro: whisper offer into `market process` — the
    service-type refusal prints once and no empty 'Error processing video'
    wrapper follows."""
    media = tmp_path / "in.mp4"
    media.write_bytes(b"x" * 16)
    _patch_command(monkeypatch, _offer("whisper"))

    result = runner.invoke(
        market,
        ["process", "--offer-id-or-plugin-id", "sw_offer_x", "--input-file", str(media)],
        obj={},
    )

    out = _all_output(result)
    assert result.exit_code != 0
    assert "not 'ffmpeg'" in out
    assert "Error processing video" not in out
    assert out.count("service_type 'whisper'") == 1


@pytest.mark.unit
def test_transcribe_ffmpeg_offer_refusal_prints_once(runner, monkeypatch, tmp_path):
    """Same-class sibling: ffmpeg offer into `market transcribe`."""
    media = tmp_path / "in.wav"
    media.write_bytes(b"x" * 16)
    _patch_command(
        monkeypatch,
        _offer("ffmpeg", price="1", price_unit="per_processing_hour", public_endpoint="http://127.0.0.1:8230"),
    )

    result = runner.invoke(
        market,
        [
            "transcribe",
            "--offer-id-or-plugin-id",
            "sw_offer_x",
            "--audio-file",
            str(media),
        ],
        obj={},
    )

    out = _all_output(result)
    assert result.exit_code != 0
    assert "not 'whisper'" in out
    assert "Error transcribing audio" not in out
    assert out.count("service_type 'ffmpeg'") == 1


@pytest.mark.unit
def test_hermes_whisper_offer_refusal_prints_once(runner, monkeypatch):
    """Same-class sibling: whisper offer into `market hermes`."""
    _patch_command(monkeypatch, _offer("whisper"))

    result = runner.invoke(
        market,
        [
            "hermes",
            "--offer-id-or-plugin-id",
            "sw_offer_x",
            "--prompt",
            "hello",
        ],
        obj={},
    )

    out = _all_output(result)
    assert result.exit_code != 0
    assert "not 'hermes'" in out
    assert "Error running Hermes job" not in out
    assert out.count("service_type 'whisper'") == 1


@pytest.mark.unit
def test_process_unexpected_error_still_wraps(runner, monkeypatch, tmp_path):
    """Control: a genuine unexpected exception still gets the wrapper — the
    pass-through only exempts refusal types (click.Abort/CLIError)."""
    media = tmp_path / "in.mp4"
    media.write_bytes(b"x" * 16)
    _patch_command(monkeypatch, _offer("ffmpeg"))

    def _boom(*a: Any, **kw: Any) -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(jobs_mod, "_run_ffmpeg", _boom)

    result = runner.invoke(
        market,
        ["process", "--offer-id-or-plugin-id", "sw_offer_x", "--input-file", str(media)],
        obj={},
    )

    out = _all_output(result)
    assert result.exit_code != 0
    assert "Error processing video: disk on fire" in out
