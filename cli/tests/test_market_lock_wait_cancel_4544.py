"""#4544: paid shop calls wait for the sealed lock and recover by market cancel."""

from types import SimpleNamespace
from typing import Any, cast

import click
import pytest

import aitbc_cli.commands.market.escrow as escrow_mod
import aitbc_cli.commands.market.jobs as jobs_mod


def _ctx() -> click.Context:
    return cast(click.Context, SimpleNamespace(obj={}))


def _config() -> Any:
    return SimpleNamespace(
        hub_proposer_id="0xPROP",
        blockchain_rpc_api_key=None,
        blockchain_rpc_settlement_api_key=None,
        hub_discovery_url="https://hub.example.net",
        blockchain_rpc_url="http://127.0.0.1:8202",
        coordinator_api_url=None,
    )


def _whisper_offer() -> dict[str, Any]:
    return {
        "service_type": "whisper",
        "model": "base",
        "price": "1",
        "price_unit": "per_audio_min",
        "provider_address": "0xP",
        "offer_id": "o1",
        "public_endpoint": "http://127.0.0.1:8110",
    }


def _stub_common(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs_mod, "get_config", _config)
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(jobs_mod, "_escrow_create", lambda *a, **kw: "contract-1")
    monkeypatch.setattr(jobs_mod, "_paid_shop_headers", lambda *a, **kw: {})
    monkeypatch.setattr(jobs_mod, "_audio_duration_seconds", lambda path: 1.0)
    monkeypatch.setattr(jobs_mod, "_software_job_tx_hash", lambda *a, **kw: None)
    monkeypatch.setattr(jobs_mod, "_refund_registered_market_job", lambda *a, **kw: False)


def test_whisper_waits_for_sealed_lock_before_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _stub_common(monkeypatch)
    events: list[str] = []

    def _wait(config: Any, job_id: str) -> bool:
        events.append("wait")
        return True

    def _post(*a: Any, **kw: Any) -> dict[str, Any]:
        events.append("upload")
        return {"duration_minutes": 1.0, "duration_seconds": 60, "text": "ok", "result_hash": ""}

    monkeypatch.setattr(jobs_mod, "_wait_for_escrow_lock_sealed", _wait)
    monkeypatch.setattr(jobs_mod, "_post_whisper_audio", _post)
    media = tmp_path / "in.wav"
    media.write_bytes(b"wav")

    jobs_mod._run_whisper(_ctx(), _whisper_offer(), str(media), "0xB", "dead", None, "transcribe", "text", "json")

    assert events == ["wait", "upload"]


def test_unsealed_lock_aborts_before_upload_and_attempts_refund(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _stub_common(monkeypatch)
    uploads: list[Any] = []
    refunds: list[str] = []
    monkeypatch.setattr(jobs_mod, "_wait_for_escrow_lock_sealed", lambda *a, **kw: False)

    def _upload(*a: Any, **kw: Any) -> dict[str, Any]:
        uploads.append(a)
        return {}

    def _refund(ctx: Any, job_id: str, reason: str) -> dict[str, Any]:
        refunds.append(job_id)
        return {}

    monkeypatch.setattr(jobs_mod, "_post_whisper_audio", _upload)
    monkeypatch.setattr(jobs_mod, "refund_escrow", _refund)
    media = tmp_path / "in.wav"
    media.write_bytes(b"wav")

    with pytest.raises(click.Abort):
        jobs_mod._run_whisper(_ctx(), _whisper_offer(), str(media), "0xB", "dead", None, "transcribe", "text", "json")

    assert uploads == []
    assert len(refunds) == 1


def test_orphan_refund_uses_market_cancel_then_chain_refund(monkeypatch: pytest.MonkeyPatch) -> None:
    import aitbc_cli.commands.ipfs as ipfs_mod

    monkeypatch.setattr(jobs_mod, "get_config", _config)
    monkeypatch.setattr(jobs_mod, "get_chain_id", lambda: "bc-2")
    monkeypatch.setattr(jobs_mod, "get_market_wallet", lambda *a, **kw: ("0xB", None, ""))
    calls: list[tuple[str, dict[str, Any]]] = []

    class _MarketClient:
        def post(self, route: str, json: dict[str, Any]) -> dict[str, Any]:
            calls.append((route, json))
            if route.endswith("/cancel"):
                return {"job_id": "sw_job_x", "state": "CANCELLED", "payload": {}}
            return {"ok": True}

    chain_refunds: list[tuple[str, dict[str, Any], bool]] = []

    def _chain_refund(config: Any, path: str, payload: dict[str, Any], **kw: Any) -> tuple[dict[str, Any], list[str]]:
        chain_refunds.append((path, payload, bool(kw.get("retry_seal"))))
        return {"refund_tx_hash": "0xtx", "refunded_amount": "1"}, []

    monkeypatch.setattr(ipfs_mod, "_hub_market_client", lambda **kw: _MarketClient())
    monkeypatch.setattr(jobs_mod, "_post_escrow_rpc", _chain_refund)
    monkeypatch.setattr(jobs_mod, "refund_escrow", lambda *a, **kw: pytest.fail("legacy relay refund must not run"))

    jobs_mod._refund_orphaned_escrow(_ctx(), "sw_job_x", "contract-1")

    assert calls[0][0] == "/v1/market/jobs/sw_job_x/cancel"
    assert chain_refunds == [("/rpc/escrow/sw_job_x/refund", {"reason": "job_failed"}, True)]
    assert calls[1][0] == "/v1/market/jobs/sw_job_x/refund"


def test_failed_orphan_refund_hint_names_market_cancel(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    def _abort(*a: Any, **kw: Any) -> None:
        raise click.Abort()

    monkeypatch.setattr(jobs_mod, "_refund_registered_market_job", _abort)
    monkeypatch.setattr(jobs_mod, "refund_escrow", _abort)
    jobs_mod._refund_orphaned_escrow(_ctx(), "sw_job_x", "contract-1")
    out = capsys.readouterr().out
    assert "aitbc market cancel --job-id sw_job_x" in out
    assert "aitbc market escrow refund --job-id sw_job_x" not in out


def test_sealed_lock_probe_reads_sealed_transaction_index(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _RPC:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def get_json(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            calls.append(params)
            return [{"payload": '{"job_id": "sw_job_x"}'}]

    monkeypatch.setattr(escrow_mod, "_get_rpc_client", lambda *a, **kw: _RPC())
    assert escrow_mod._sealed_escrow_lock_visible(_config(), "sw_job_x") is True
    assert calls[0]["transaction_type"] == "ESCROW_LOCK"
    assert calls[0]["job_id"] == "sw_job_x"
