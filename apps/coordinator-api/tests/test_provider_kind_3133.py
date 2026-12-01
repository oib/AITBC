"""#3133 MKT-PROVTYPE-1 — provider_kind on Miner + MarketOffer.

The marketplace restructure needs the compute-vs-software provider
distinction queryable. Pins cover: explicit kind wins, capabilities-level
declaration, capability-marker derivation (gpu/service/both/neither),
invalid kind rejection, re-register refresh, sync-offers propagation to
MarketOffer, and the offer view exposing the field.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from aitbc.auth import create_access_token
from aitbc_shared import MarketOffer

from coordinator_api.contexts.infrastructure.domain import Miner

BASE = "/v1"


def _headers(sub: str = "miner-1", role: str = "miner") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"}


def _register(client: TestClient, capabilities: dict, sub: str = "miner-1", **extra) -> None:
    resp = client.post(
        f"{BASE}/miners/register",
        json={"capabilities": capabilities, "concurrency": 1, **extra},
        headers=_headers(sub),
    )
    assert resp.status_code == 200, resp.text


def _kind(db_session: Session, miner_id: str = "miner-1") -> str:
    miner = db_session.get(Miner, miner_id)
    assert miner is not None
    return miner.provider_kind


class TestProviderKindRegistration:
    def test_explicit_provider_kind_stored(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"gpu": "RTX 4090"}, provider_kind="software_service")
        assert _kind(db_session) == "software_service"

    def test_capabilities_declared_kind_wins_over_inference(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"gpu": "RTX 4090", "provider_kind": "hybrid"})
        assert _kind(db_session) == "hybrid"

    def test_gpu_capabilities_derive_compute_gpu(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"gpu": "RTX 4090", "gpu_memory_gb": 8192, "cuda_version": "12.0"})
        assert _kind(db_session) == "compute_gpu"

    def test_service_capabilities_derive_software_service(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"service_type": "whisper", "services": ["whisper", "ffmpeg"]})
        assert _kind(db_session) == "software_service"

    def test_gpu_and_service_capabilities_derive_hybrid(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"gpu": "A100", "gpu_memory_gb": 40960, "service_type": "ollama"})
        assert _kind(db_session) == "hybrid"

    def test_empty_capabilities_default_compute_gpu(self, client: TestClient, db_session: Session) -> None:
        _register(client, {})
        assert _kind(db_session) == "compute_gpu"

    def test_invalid_provider_kind_rejected(self, client: TestClient) -> None:
        resp = client.post(
            f"{BASE}/miners/register",
            json={"capabilities": {}, "provider_kind": "bogus"},
            headers=_headers(),
        )
        assert resp.status_code == 422

    def test_reregister_refreshes_kind(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"gpu": "RTX 4090"})
        assert _kind(db_session) == "compute_gpu"
        _register(client, {"service_type": "whisper"})
        assert _kind(db_session) == "software_service"


class TestOfferProviderKind:
    def test_sync_offers_propagates_miner_kind(self, client: TestClient, db_session: Session) -> None:
        _register(client, {"service_type": "whisper"}, sub="miner-svc")
        resp = client.post(f"{BASE}/market/sync-offers", headers=_admin())
        assert resp.status_code == 200, resp.text
        offer = db_session.execute(select(MarketOffer).where(MarketOffer.provider == "miner-svc")).scalar_one()
        assert offer.provider_kind == "software_service"

    def test_miner_offers_view_exposes_kind(self, client: TestClient, db_session: Session) -> None:
        # /market/miner-offers filters provider.startswith("miner_") — the
        # JWT sub becomes the provider id, so it must carry the prefix.
        _register(client, {"gpu": "RTX 4090", "gpu_memory_gb": 8192}, sub="miner_view")
        client.post(f"{BASE}/market/sync-offers", headers=_admin())
        resp = client.get(f"{BASE}/market/miner-offers")
        assert resp.status_code == 200, resp.text
        kinds = {o["provider"]: o.get("provider_kind") for o in resp.json()}
        assert kinds.get("miner_view") == "compute_gpu"
