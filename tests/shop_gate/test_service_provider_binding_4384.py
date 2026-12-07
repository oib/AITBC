"""Pins for AUDIT-VAR-LIB-SHOP-GATE-NO-SERVICE-OR-PROVIDER-BINDING-1 (#4384).

A market-verified job token used to buy work on ANY gated unit — the gate
checked only ``job_id == X-Job-Id``. A token minted for the cheapest offer
could spend ollama/whisper/ffmpeg/hermes compute (residual of #1597 item 6).

The gate now binds the verified job to this unit:

- ``service_type`` — the offer's type resolved market-side from the priced
  ``SoftwareService`` row (never the caller-writable job column) — must be
  in ``SHOP_GATE_SERVICE_TYPES``, the unit's declared allowlist. Unset or
  empty refuses every gated call.
- ``provider_address`` — must name a wallet this host signs for (the same
  ``_provider_signing_key`` lookup billing uses), so another provider's
  offer token cannot spend this unit's compute unbilled.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_KEY = "k0123456789abcdef"
_SECRET = "s3cr3t"
_JOB = "job-1"
_HEADERS = {"X-Access-Key": _KEY, "X-Access-Secret": _SECRET, "X-Job-Id": _JOB}
_PROVIDER = "0x" + "11" * 20
_OTHER_PROVIDER = "0x" + "22" * 20


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/paid", dependencies=[Depends(shop_gate.require_job_access)])
    async def paid() -> dict[str, bool]:
        return {"ok": True}

    return app


def _job(**over: object) -> dict[str, object]:
    return {"job_id": _JOB, "service_type": "whisper", "provider_address": _PROVIDER, **over}


@pytest.fixture
def bound_unit(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A unit configured for whisper jobs whose wallet dir holds the job's
    provider key — the happy-path configuration."""
    wallet_dir = tmp_path / "wallets"
    wallet_dir.mkdir()
    (wallet_dir / "provider.json").write_text(json.dumps({"address": _PROVIDER, "private_key": "0x" + "02" * 32}))
    monkeypatch.setenv("AITBC_WALLET_DIR", str(wallet_dir))
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"whisper"}))
    return wallet_dir


def _verify_returning(monkeypatch: pytest.MonkeyPatch, job: dict | None) -> None:
    monkeypatch.setattr(shop_gate, "_verify", AsyncMock(return_value=job))


def test_matching_service_and_provider_passes(bound_unit, monkeypatch) -> None:
    _verify_returning(monkeypatch, _job())
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 200


def test_foreign_service_type_is_403(bound_unit, monkeypatch) -> None:
    """The audit case: a whisper unit must refuse an ollama job's token."""
    _verify_returning(monkeypatch, _job(service_type="ollama"))
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_missing_service_type_is_403(bound_unit, monkeypatch) -> None:
    """An older market that does not emit service_type cannot prove the
    binding — fail closed."""
    job = _job()
    del job["service_type"]
    _verify_returning(monkeypatch, job)
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_empty_service_allowlist_refuses_everything(monkeypatch, tmp_path) -> None:
    """SHOP_GATE_SERVICE_TYPES unset -> the unit cannot name what it
    serves -> every gated call refused (fail closed)."""
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset())
    monkeypatch.setenv("AITBC_WALLET_DIR", str(tmp_path))
    _verify_returning(monkeypatch, _job())
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_foreign_provider_is_403(bound_unit, monkeypatch) -> None:
    """Same service_type but a provider this host cannot sign for — the
    work would go unbilled, so the gate refuses."""
    _verify_returning(monkeypatch, _job(provider_address=_OTHER_PROVIDER))
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_missing_provider_address_is_403(bound_unit, monkeypatch) -> None:
    job = _job()
    del job["provider_address"]
    _verify_returning(monkeypatch, job)
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_no_wallet_dir_match_is_403(bound_unit, monkeypatch) -> None:
    """Wallet dir exists but holds no key for the job's provider."""
    (bound_unit / "provider.json").unlink()
    _verify_returning(monkeypatch, _job())
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


def test_allowlist_accepts_any_listed_type(bound_unit, monkeypatch) -> None:
    """A multi-value allowlist (ollama,cloud_ollama) admits each member."""
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ollama", "cloud_ollama"}))
    _verify_returning(monkeypatch, _job(service_type="cloud_ollama"))
    resp = TestClient(_app(), raise_server_exceptions=False).get("/paid", headers=_HEADERS)
    assert resp.status_code == 200
