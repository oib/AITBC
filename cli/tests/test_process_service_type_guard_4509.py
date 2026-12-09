"""Pins for #4509: dedicated market commands must reject wrong-type offers
BEFORE locking escrow.

`aitbc market process` accepted a whisper offer unchecked, printed the
misleading label `ffmpeg/base` (template string + the whisper offer's model),
derived `<shop>/whisper/process` (the whisper gate serves `/transcribe`),
locked 720k units of buyer escrow, and only then failed execution with HTTP
404 — buyer money locked for a job that could never execute. The service_type
is on the offer row; the guard reads it before any escrow work.
"""

from __future__ import annotations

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
def escrow_spy(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    creates: list[Any] = []
    monkeypatch.setattr(jobs_mod, "get_config", _config)
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")

    def _create(*a: Any, **kw: Any) -> str:
        creates.append((a, kw))
        return "contract-1"

    monkeypatch.setattr(jobs_mod, "_escrow_create", _create)
    return creates


def test_process_rejects_whisper_offer_before_escrow(escrow_spy: list[Any], tmp_path: Any) -> None:
    media = tmp_path / "in.mp4"
    media.write_bytes(b"x" * 16)
    with pytest.raises(click.Abort):
        jobs_mod._run_ffmpeg(_ctx(), _offer("whisper"), str(media), "0xB", "dead", "mp4", "h264", "1080p", "4M", "json")
    assert escrow_spy == []


def test_transcribe_rejects_ffmpeg_offer_before_escrow(escrow_spy: list[Any], tmp_path: Any) -> None:
    media = tmp_path / "in.wav"
    media.write_bytes(b"x" * 16)
    with pytest.raises(click.Abort):
        jobs_mod._run_whisper(
            _ctx(),
            _offer("ffmpeg", price_unit="per_processing_hour"),
            str(media),
            "0xB",
            "dead",
            None,
            "transcribe",
            "text",
            "json",
        )
    assert escrow_spy == []


def test_hermes_rejects_whisper_offer_before_escrow(escrow_spy: list[Any]) -> None:
    with pytest.raises(click.Abort):
        jobs_mod._run_hermes(_ctx(), _offer("whisper"), "prompt", 60, "0xB", "dead", "json")
    assert escrow_spy == []


def test_run_ollama_rejects_hermes_offer_before_escrow(escrow_spy: list[Any]) -> None:
    with pytest.raises(click.Abort):
        jobs_mod._run_ollama(_ctx(), _offer("hermes"), "prompt", "0xB", "dead", 512, False, "json")
    assert escrow_spy == []


def test_guard_message_points_at_transcribe_for_whisper_offer(capsys: Any) -> None:
    with pytest.raises(click.Abort):
        jobs_mod._require_offer_service_type(_offer("whisper"), "ffmpeg")
    assert "aitbc market transcribe" in capsys.readouterr().out


def test_guard_passes_matching_offer() -> None:
    jobs_mod._require_offer_service_type(_offer("ffmpeg"), "ffmpeg")  # no Abort


def test_guard_rejects_missing_service_type() -> None:
    offer = _offer("ffmpeg")
    offer["service_type"] = ""
    with pytest.raises(click.Abort):
        jobs_mod._require_offer_service_type(offer, "ffmpeg")
