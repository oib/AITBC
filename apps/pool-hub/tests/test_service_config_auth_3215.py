"""Pins for #3215 (AUDIT-POOLHUB-SERVICE-CONFIG-WRITES-NEED-MINER-TOKEN-AND-OPERATOR-KEY-UI-CANNOT-SAVE-1).

Pre-fix, POST/PATCH/DELETE /v1/services/{service_type} and
POST /v1/services/validate/{service_type} required BOTH the miner bearer
token (get_miner_id) AND the operator X-PoolHub-Key (_governance_auth) — so
no miner could configure its own services and the bundled /services UI
(bearer only) failed every save.

Post-fix auth model (exactly one credential, two paths — see
``get_service_config_writer`` in app/deps.py):

- miner bearer token -> writes only its own miner_id (a ``miner_id`` query
  param naming another miner is a 403 privilege check, not just auth);
- operator ``X-PoolHub-Key`` -> writes any miner_id via the ``miner_id``
  query param (required, must exist);
- neither credential -> 401; a present-but-wrong operator key -> 401 (no
  silent downgrade to the miner path).

Also pins the validate route's non-dict ``config`` crash: ``{"config":
"not-a-dict"}`` used to 500 on ``.get()``; it is now a 422.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app.deps import get_session as get_session_dep
from poolhub.app.routers import services as services_module
from poolhub.database import get_session
from poolhub.models import Base, Miner, ServiceConfig
from poolhub.settings import settings

_OPERATOR_KEY = settings.coordinator_shared_secret or "test-secret"
_MINER_KEY = "miner-api-key-1"
_MINER2_KEY = "miner-api-key-2"


def _miner(miner_id: str, api_key: str, vram: float = 24.0) -> Miner:
    return Miner(
        miner_id=miner_id,
        api_key_hash=hashlib.sha256(api_key.encode()).hexdigest(),
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=vram,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=4,
        base_price=Decimal("0.01"),
        tags={"gpu": "nvidia"},
        capabilities=[],
    )


@pytest.fixture
async def client() -> Any:
    """TestClient over just the services router, backed by in-memory sqlite."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[Miner.__table__, ServiceConfig.__table__])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as s:
        s.add(_miner("m-1", _MINER_KEY))
        s.add(_miner("m-2", _MINER2_KEY, vram=4.0))
        await s.commit()

    app = FastAPI()
    app.include_router(services_module.router, prefix="/v1")

    async def _db() -> Any:
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = _db
    app.dependency_overrides[get_session_dep] = _db
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        await engine.dispose()


def _bearer(key: str = _MINER_KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


_PAYLOAD = {"enabled": True, "config": {}, "pricing": {}, "capabilities": [], "max_concurrent": 2}


# ---------------------------------------------------------- miner path pins


def test_miner_token_writes_own_config_without_operator_key(client: TestClient) -> None:
    """The defect: a miner bearer alone must be enough for its own configs."""
    resp = client.post("/v1/services/whisper", json=_PAYLOAD, headers=_bearer())
    assert resp.status_code == 200, resp.text
    assert resp.json()["service_type"] == "whisper"


def test_miner_token_with_matching_miner_id_param_succeeds(client: TestClient) -> None:
    resp = client.post("/v1/services/ffmpeg", json=_PAYLOAD, headers=_bearer(), params={"miner_id": "m-1"})
    assert resp.status_code == 200, resp.text


def test_miner_token_with_other_miner_id_is_403(client: TestClient) -> None:
    """Privilege check: miner m-1's token must not write m-2's configs."""
    resp = client.post("/v1/services/whisper", json=_PAYLOAD, headers=_bearer(), params={"miner_id": "m-2"})
    assert resp.status_code == 403


def test_miner_token_cannot_patch_other_miners_config(client: TestClient) -> None:
    # Seed m-2's config via the operator path first.
    seed = client.post(
        "/v1/services/whisper",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-2"},
    )
    assert seed.status_code == 200, seed.text
    resp = client.patch(
        "/v1/services/whisper",
        json={"enabled": False},
        headers=_bearer(),
        params={"miner_id": "m-2"},
    )
    assert resp.status_code == 403


def test_miner_token_cannot_delete_other_miners_config(client: TestClient) -> None:
    client.post(
        "/v1/services/ffmpeg",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-2"},
    )
    resp = client.delete("/v1/services/ffmpeg", headers=_bearer(), params={"miner_id": "m-2"})
    assert resp.status_code == 403


# -------------------------------------------------------- operator path pins


def test_operator_key_writes_any_miner_id(client: TestClient) -> None:
    resp = client.post(
        "/v1/services/blender",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-2"},
    )
    assert resp.status_code == 200, resp.text

    # And it landed on m-2, not on some default.
    listing = client.get("/v1/services/", headers=_bearer(_MINER2_KEY))
    assert listing.status_code == 200
    assert any(c["service_type"] == "blender" for c in listing.json())


def test_operator_key_patch_and_delete(client: TestClient) -> None:
    client.post(
        "/v1/services/llm_inference",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-1"},
    )
    patch = client.patch(
        "/v1/services/llm_inference",
        json={"max_concurrent": 5},
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-1"},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["max_concurrent"] == 5

    delete = client.delete(
        "/v1/services/llm_inference",
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-1"},
    )
    assert delete.status_code == 200, delete.text


def test_operator_key_without_miner_id_is_400(client: TestClient) -> None:
    resp = client.post("/v1/services/whisper", json=_PAYLOAD, headers={"X-PoolHub-Key": _OPERATOR_KEY})
    assert resp.status_code == 400


def test_operator_key_unknown_miner_is_404(client: TestClient) -> None:
    resp = client.post(
        "/v1/services/whisper",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "ghost"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------- rejection pins


def test_no_credential_is_401(client: TestClient) -> None:
    assert client.post("/v1/services/whisper", json=_PAYLOAD).status_code == 401
    assert client.patch("/v1/services/whisper", json={}).status_code == 401
    assert client.delete("/v1/services/whisper").status_code == 401


def test_bad_bearer_is_401(client: TestClient) -> None:
    resp = client.post("/v1/services/whisper", json=_PAYLOAD, headers=_bearer("wrong-key"))
    assert resp.status_code == 401


def test_wrong_operator_key_is_401_not_downgraded(client: TestClient) -> None:
    """A present-but-wrong X-PoolHub-Key asserts the operator path — it must
    not silently fall through to bearer auth."""
    resp = client.post(
        "/v1/services/whisper",
        json=_PAYLOAD,
        headers={"X-PoolHub-Key": "attacker-key"},
        params={"miner_id": "m-1"},
    )
    assert resp.status_code == 401


def test_bearer_plus_foreign_miner_id_via_validate_is_403(client: TestClient) -> None:
    resp = client.post(
        "/v1/services/validate/stable_diffusion",
        json={"config": {}},
        headers=_bearer(),
        params={"miner_id": "m-2"},
    )
    assert resp.status_code == 403


# ------------------------------------------------ validate-route pins (#3215 500)


def test_validate_accepts_miner_token_alone(client: TestClient) -> None:
    resp = client.post("/v1/services/validate/stable_diffusion", json={"config": {"max_resolution": "4K"}}, headers=_bearer())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is True  # m-1 has 24GB VRAM


def test_validate_operator_key_for_other_miner(client: TestClient) -> None:
    """m-2 has only 4GB VRAM — the operator path validates against m-2's row."""
    resp = client.post(
        "/v1/services/validate/stable_diffusion",
        json={"config": {}},
        headers={"X-PoolHub-Key": _OPERATOR_KEY},
        params={"miner_id": "m-2"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["valid"] is False  # <8GB VRAM -> invalid for stable_diffusion


def test_validate_non_dict_config_is_422_not_500(client: TestClient) -> None:
    for bad in ("not-a-dict", ["a", "list"], 42):
        resp = client.post(
            "/v1/services/validate/stable_diffusion",
            json={"config": bad},
            headers=_bearer(),
        )
        assert resp.status_code == 422, (bad, resp.status_code, resp.text)


def test_validate_non_dict_top_level_is_422(client: TestClient) -> None:
    resp = client.post("/v1/services/validate/stable_diffusion", json=["not", "a", "dict"], headers=_bearer())
    assert resp.status_code == 422


def test_validate_mistyped_fields_do_not_500(client: TestClient) -> None:
    """Scalar guards: wrong-typed leaf values are ignored, not crashed on."""
    resp = client.post(
        "/v1/services/validate/llm_inference",
        json={"config": {"models": "llama-70b", "max_resolution": 123}},
        headers=_bearer(),
    )
    assert resp.status_code == 200, resp.text

    resp = client.post(
        "/v1/services/validate/blender",
        json={"config": {"default_engine": "cycles"}},
        headers=_bearer(),
    )
    assert resp.status_code == 200, resp.text
