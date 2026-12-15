"""Tests for the GPU market router endpoints (E1/G1/G4).

These exercise the full quote/buy path for fixed-duration GPU rentals:
- Registration defaults region/miner binding.
- Quote prepares a priced job that cannot be dispatched until it is bought.
- Buy clamps short-duration TTL and escrow timeout to the 300s minimum.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select
from aitbc.auth import create_access_token
from aitbc.market.energy_pricing import FIXED_POINT_SCALE

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.market.domain.energy import NativeEnergyProfile, NativeEnergyRate
from coordinator_api.contexts.market.domain.gpu_market import GPURegistry
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.main import app
from aitbc_shared import JobPayment

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
MODEL = "NVIDIA GeForce RTX 4060 Ti"
RESOURCE = "node2-rtx4060ti"


@pytest.fixture
def client_token() -> str:
    return create_access_token("client1", "client")


@pytest.fixture
def miner_token() -> str:
    return create_access_token("gpu_miner", "miner")


@pytest.fixture
def native_pricing(monkeypatch):
    """Use the native energy oracle instead of an EVM contract."""
    from coordinator_api.config import settings

    monkeypatch.setattr(settings, "native_energy_pricing", True)
    return settings


@pytest.fixture
def pricing_engine_override():
    """Make the dynamic-pricing dependency fail closed so it falls back to listing price."""
    from coordinator_api.contexts.market.routers.market_gpu import get_pricing_engine

    engine = type("FakeEngine", (), {"calculate_dynamic_price": AsyncMock(side_effect=RuntimeError("skip"))})()
    app.dependency_overrides[get_pricing_engine] = lambda: engine
    yield engine
    app.dependency_overrides.pop(get_pricing_engine, None)


def _seed_energy(db_session):
    """Create the native profile and rate records a fixed-duration quote needs."""
    db_session.add(
        NativeEnergyProfile(
            resource_id=RESOURCE,
            provider=PROVIDER,
            model_id=RESOURCE,
            tbp_watts=165,
            eur_per_kwh_scaled=int(Decimal("0.30") * FIXED_POINT_SCALE),
            enabled=True,
            revision=1,
        )
    )
    db_session.add(
        NativeEnergyRate(
            id=1,
            ait_per_eur_scaled=int(Decimal("1.5") * FIXED_POINT_SCALE),
            version=1,
            observed_at=int(time.time()),
            submitted_at=int(time.time()),
            source_kind="native_operator",
            enabled=True,
        )
    )
    db_session.commit()


def _register_gpu(client, token, **overrides) -> str:
    """Register a GPU and return its generated id."""
    payload = {
        "gpu": {
            "name": MODEL,
            "memory_gb": 16,
            "compute_capability": "8.9",
            "price_per_hour": "0.05",
            "resource_id": RESOURCE,
            **overrides,
        }
    }
    resp = client.post(
        "/v1/market/gpu/register",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert resp.status_code == 200
    return str(resp.json()["gpu_id"])


@pytest.fixture
def available_gpu(client, miner_token, db_session) -> str:
    """A registered, available GPU for tests that need one."""
    return _register_gpu(client, miner_token)


@pytest.mark.unit
def test_register_gpu_defaults_region_and_miner(client, miner_token, db_session):
    """An unqualified GPU registration is bound to the authenticated miner and localhost."""
    gpu_id = _register_gpu(client, miner_token)
    gpu = db_session.get(GPURegistry, gpu_id)
    assert gpu is not None
    assert gpu.region == "localhost"
    assert gpu.miner_id == "gpu_miner"
    assert gpu.resource_id == RESOURCE
    assert gpu.status == "available"


@pytest.mark.unit
def test_register_gpu_allows_explicit_region(client, miner_token, db_session):
    """A caller can still override the default region when needed."""
    gpu_id = _register_gpu(client, miner_token, region="eu-west")
    gpu = db_session.get(GPURegistry, gpu_id)
    assert gpu.region == "eu-west"


@pytest.mark.unit
def test_register_gpu_is_idempotent_per_miner_model_resource(client, miner_token, db_session):
    """#2291: re-registering the same GPU returns the same id and updates the price."""
    first = _register_gpu(client, miner_token)
    second = _register_gpu(client, miner_token, price_per_hour="0.07")
    assert first == second
    gpu = db_session.get(GPURegistry, first)
    assert str(gpu.price_per_hour).startswith("0.07")
    rows = db_session.execute(select(GPURegistry)).scalars().all()
    assert len(rows) == 1


@pytest.mark.unit
def test_register_gpu_reregister_corrects_model_id(client, miner_token, db_session):
    """A row first registered without model_id gets it on a repeat register."""
    first = _register_gpu(client, miner_token)
    assert db_session.get(GPURegistry, first).model_id is None
    second = _register_gpu(client, miner_token, model_id="rtx_4060_ti_16gb")
    assert second == first
    db_session.expire_all()
    assert db_session.get(GPURegistry, first).model_id == "rtx_4060_ti_16gb"


@pytest.mark.unit
def test_register_gpu_distinct_resources_get_distinct_rows(client, miner_token, db_session):
    first = _register_gpu(client, miner_token, resource_id="gpu-0")
    second = _register_gpu(client, miner_token, resource_id="gpu-1")
    assert first != second


@pytest.mark.unit
def test_register_gpu_other_miner_cannot_take_over_row(client, miner_token, miner_b_token, db_session):
    """The match key includes the authenticated miner; miner B gets its own row."""
    first = _register_gpu(client, miner_token)
    other = _register_gpu(client, miner_b_token, price_per_hour="9")
    assert first != other
    assert db_session.get(GPURegistry, first).miner_id == "gpu_miner"
    assert db_session.get(GPURegistry, other).miner_id == "miner_B"


@pytest.mark.unit
def test_quote_gpu_creates_priced_non_dispatchable_job(client, client_token, db_session, native_pricing, available_gpu):
    """A quote-only job carries a positive payment_amount so the dispatch gate blocks it."""
    _seed_energy(db_session)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "job_id" in data
    assert data["buyer_charge_ait"] is not None

    job = db_session.get(Job, data["job_id"])
    assert job is not None
    assert job.payment_amount is not None and job.payment_amount > 0
    assert job.payment_token == "AITBC"
    assert job.constraints.get("min_vram_gb") is None

    # Even a miner that matches the constraints may not run an unfunded quote.
    db_session.add(
        Miner(
            id="miner_test",
            region="localhost",
            capabilities={"gpus": [{"name": MODEL, "memory_mb": 16380}]},
            status="ONLINE",
            last_heartbeat=datetime.now(UTC),
        )
    )
    db_session.commit()
    assert JobService(db_session).acquire_next_job(db_session.get(Miner, "miner_test")) is None
    assert job.state == "QUEUED"


@pytest.mark.unit
def test_quote_gpu_requires_auth_and_buyer_binding(client, client_token, db_session, native_pricing, available_gpu):
    """#1848 pin: quoting creates a Job row + operator signature, so it is no
    longer public — unauthenticated callers get 401 and a body buyer_id that
    is not the token sub gets 403."""
    _seed_energy(db_session)
    payload = {
        "buyer_id": "client1",
        "gpu_id": available_gpu,
        "duration_hours": 0.05,
        "gpu_count": 1,
        "settlement_route": "native",
    }
    resp = client.post("/v1/market/gpu/quote", json=payload)
    assert resp.status_code == 401

    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={**payload, "buyer_id": "someone_else"},
    )
    assert resp.status_code == 403

    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json=payload,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "job_id" in data
    assert data.get("buyer_charge_ait")

    job = db_session.get(Job, data["job_id"])
    assert job is not None
    assert job.payment_amount is not None


_WALLET_A = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"


def _link_wallet(db_session, user_id: str, address: str) -> None:
    from coordinator_api.contexts.infrastructure.domain.user import User, Wallet

    if db_session.get(User, user_id) is None:
        db_session.add(User(id=user_id, email=f"{user_id}@t.local", username=user_id))
        db_session.commit()
    db_session.add(Wallet(user_id=user_id, address=address.lower()))
    db_session.commit()


def _quote_as(client, token, buyer_id, gpu_id):
    return client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {token}"},
        json={"buyer_id": buyer_id, "gpu_id": gpu_id, "duration_hours": 0.05, "gpu_count": 1, "settlement_route": "native"},
    )


@pytest.mark.unit
def test_quote_accepts_linked_wallet_address_as_buyer(client, client_token, db_session, native_pricing, available_gpu):
    """#2298: a wallet-login JWT's sub is a user id; the native quote binds the
    buyer to the paying wallet address, which that user owns."""
    _seed_energy(db_session)
    _link_wallet(db_session, "client1", _WALLET_A)
    resp = _quote_as(client, client_token, _WALLET_A, available_gpu)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["energy_quote"]["buyer"] == _WALLET_A
    job = db_session.get(Job, data["job_id"])
    assert job is not None and job.client_id == "client1"


@pytest.mark.unit
def test_quote_rejects_wallet_address_owned_by_someone_else(client, client_token, db_session, native_pricing, available_gpu):
    _seed_energy(db_session)
    _link_wallet(db_session, "other_user", _WALLET_A)
    assert _quote_as(client, client_token, _WALLET_A, available_gpu).status_code == 403


@pytest.mark.unit
def test_quote_rejects_unlinked_wallet_address(client, client_token, db_session, native_pricing, available_gpu):
    _seed_energy(db_session)
    assert _quote_as(client, client_token, _WALLET_A, available_gpu).status_code == 403


@pytest.mark.unit
def test_buy_gpu_short_duration_clamps_ttl_and_escrow_timeout(
    client,
    client_token,
    db_session,
    native_pricing,
    available_gpu,
    pricing_engine_override,
    monkeypatch,
):
    """A 0.05h buy clamps both the job TTL and the payment escrow timeout to 300s."""
    _seed_energy(db_session)

    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    quote = quote_resp.json()

    captured = {}

    async def fake_create_payment(self, client_id: str, job_id: str, payment_data) -> JobPayment:
        captured["payment_data"] = payment_data
        return JobPayment(
            id="pay_test",
            job_id=job_id,
            amount=payment_data.amount,
            status="escrowed",
            currency="AITBC",
            payment_method="aitbc_token",
        )

    monkeypatch.setattr(PaymentService, "create_payment", fake_create_payment)

    buy_resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "payment_method": "blockchain",
            "energy_quote": quote["energy_quote"],
            "protected": True,
        },
    )
    assert buy_resp.status_code == 200
    data = buy_resp.json()
    assert data["status"] == "purchased"
    assert data["job_id"] is not None

    assert captured["payment_data"].escrow_timeout_seconds == 300

    db_session.expire_all()
    job = db_session.get(Job, data["job_id"])
    assert job is not None
    assert job.ttl_seconds == 300
    assert job.constraints.get("min_vram_gb") is None


def _fake_payment_ok(monkeypatch):
    """Stub PaymentService.create_payment so a purchase reaches 'purchased'."""

    async def fake_create_payment(self, client_id: str, job_id: str, payment_data) -> JobPayment:
        return JobPayment(
            id="pay_test",
            job_id=job_id,
            amount=payment_data.amount,
            status="escrowed",
            currency="AITBC",
            payment_method="aitbc_token",
        )

    monkeypatch.setattr(PaymentService, "create_payment", fake_create_payment)


def _buy_payload(available_gpu: str, **overrides):
    payload = {
        "buyer_id": "client1",
        "gpu_id": available_gpu,
        "duration_hours": 0.05,
        "payment_method": "blockchain",
        "protected": True,
    }
    payload.update(overrides)
    return payload


@pytest.mark.unit
def test_buy_gpu_buyer_max_amount_below_quote_charge_is_422(
    client, client_token, db_session, native_pricing, available_gpu, pricing_engine_override, monkeypatch
):
    """#4392: buyer_max_amount now reaches the server — a cap below the quote's
    buyer charge refuses the purchase before any booking/payment side effects."""
    _seed_energy(db_session)
    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    _fake_payment_ok(monkeypatch)

    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_buy_payload(available_gpu, energy_quote=quote_resp.json()["energy_quote"], buyer_max_amount="0"),
    )
    assert resp.status_code == 422
    assert "buyer_max_amount" in resp.json()["detail"]


@pytest.mark.unit
def test_buy_gpu_buyer_max_amount_above_quote_charge_proceeds(
    client, client_token, db_session, native_pricing, available_gpu, pricing_engine_override, monkeypatch
):
    """#4392: a cap above the buyer charge does not block the purchase."""
    _seed_energy(db_session)
    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    _fake_payment_ok(monkeypatch)

    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_buy_payload(available_gpu, energy_quote=quote_resp.json()["energy_quote"], buyer_max_amount="1000"),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "purchased"


@pytest.mark.unit
def test_buy_gpu_buyer_max_amount_caps_dynamic_cost_without_quote(
    client, client_token, db_session, native_pricing, available_gpu, pricing_engine_override
):
    """#4392: without an energy quote the cap binds the dynamic price × hours."""
    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_buy_payload(available_gpu, duration_hours=1.0, buyer_max_amount="0.01"),
    )
    assert resp.status_code == 422
    assert "buyer_max_amount" in resp.json()["detail"]


def test_native_energy_profile_get(client, db_session, native_pricing):
    """Public read of a registered native energy profile."""
    _seed_energy(db_session)
    resp = client.get(f"/v1/market/native-energy/profile/{RESOURCE}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["resource_id"] == RESOURCE
    assert data["tbp_watts"] == 165
    assert data["eur_per_kwh_scaled"] == int(Decimal("0.30") * FIXED_POINT_SCALE)
    assert data["eur_per_kwh"] == "0.3"
    assert data["revision"] == 1


def test_native_energy_profile_get_404(client, native_pricing):
    resp = client.get("/v1/market/native-energy/profile/nope")
    assert resp.status_code == 404


def test_native_energy_rate_get(client, db_session, native_pricing, miner_token):
    _seed_energy(db_session)
    resp = client.get(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {miner_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ait_per_eur_scaled"] == int(Decimal("1.5") * FIXED_POINT_SCALE)
    assert data["ait_per_eur"] == "1.5"
    assert data["version"] == 1


def test_native_energy_rate_post_accepts_in_band(client, admin_token):
    """A plausible rate publishes and bumps the version."""
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"ait_per_eur": "4.0"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ait_per_eur_scaled"] == int(Decimal("4.0") * FIXED_POINT_SCALE)
    assert data["version"] == 1


def test_native_energy_rate_post_rejects_below_band(client, admin_token):
    """SD-7: the stub value 1 sat accepted for nine days — a clearly-absurd rate
    must now be refused at admission."""
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"ait_per_eur": "0.1"},
    )
    assert resp.status_code == 400
    assert "plausible band" in resp.json()["detail"]


def test_native_energy_rate_post_rejects_above_band(client, admin_token):
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"ait_per_eur_scaled": int(Decimal("9") * FIXED_POINT_SCALE)},
    )
    assert resp.status_code == 400
    assert "plausible band" in resp.json()["detail"]


def test_native_energy_rate_post_band_is_configurable(client, admin_token, monkeypatch):
    """The band bounds are config keys — an operator can widen them, and the
    POST honours the override."""
    from coordinator_api.config import settings

    monkeypatch.setattr(settings, "energy_rate_min_ait_per_eur", Decimal("0.1"))
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"ait_per_eur": "0.2"},
    )
    assert resp.status_code == 200


def test_native_energy_rate_post_band_boundaries(client, admin_token):
    """The configured bounds are inclusive and stay inside the int64 scaled range."""
    for rate in ("0.5", "8"):
        resp = client.post(
            "/v1/market/native-energy/rate",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"ait_per_eur": rate},
        )
        assert resp.status_code == 200, f"boundary {rate} refused: {resp.text}"


def test_native_energy_rate_post_rejects_int64_overflow(client, admin_token):
    """A scaled value above int64 must 400 at admission, not 500 on insert."""
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"ait_per_eur_scaled": 10_000_000_000_000_000_000},
    )
    assert resp.status_code == 400
    assert "int64" in resp.json()["detail"]


def test_native_energy_rate_post_always_bumps_version(client, admin_token, db_session, native_pricing):
    """SD-7 inventory: this endpoint is the only repository writer of the
    native_energy_rates row, and it must bump `version` on every write —
    an observed_at that moves under a fixed version (hub's protected escrow
    snapshots showed exactly that, pinned at 5) cannot come from this path.
    If this test fails, a version-preserving observed_at write exists and
    the out-of-band-writer conclusion no longer holds."""
    _seed_energy(db_session)  # seeds version=1, observed_at pinned
    for expected_version in (2, 3):
        resp = client.post(
            "/v1/market/native-energy/rate",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"ait_per_eur": "4.0"},
        )
        assert resp.status_code == 200
        assert resp.json()["version"] == expected_version


def test_native_energy_profile_post_requires_resource_ownership(client, miner_token, miner_b_token):
    """#2704: a miner cannot create an energy profile for a resource_id it does
    not own — the floor feeds protected-funding quotes."""
    _register_gpu(client, miner_token)
    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_b_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 200, "eur_per_kwh": "0.4"},
    )
    assert resp.status_code == 403


def test_native_energy_profile_create_and_foreign_update_403(client, miner_token, miner_b_token, db_session):
    """#2704: provider is the token sub, never a caller string; only the owner
    may update the profile (raise/lower the floor or disable it)."""
    _register_gpu(client, miner_token)
    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 200, "eur_per_kwh": "0.4", "provider": "0xattacker"},
    )
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    profile = db_session.get(NativeEnergyProfile, RESOURCE)
    assert profile.provider == "gpu_miner"

    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_b_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 1, "eur_per_kwh": "0.01", "enabled": False},
    )
    assert resp.status_code == 403
    db_session.expire_all()
    profile = db_session.get(NativeEnergyProfile, RESOURCE)
    assert profile.enabled is True
    assert profile.tbp_watts == 200

    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 210, "eur_per_kwh": "0.4"},
    )
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    assert db_session.get(NativeEnergyProfile, RESOURCE).tbp_watts == 210


def test_native_energy_profile_tbp_watts_validated(client, miner_token):
    """#2704: a non-numeric tbp_watts is a 400, not a 500."""
    _register_gpu(client, miner_token)
    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": "not-a-number", "eur_per_kwh": "0.4"},
    )
    assert resp.status_code == 400


def test_native_energy_rate_post_requires_admin(client, miner_token):
    """#2704: the single global rate row moves every floor on the node —
    miners can no longer publish it."""
    resp = client.post(
        "/v1/market/native-energy/rate",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"ait_per_eur": "4.0"},
    )
    assert resp.status_code in (401, 403)


def test_native_energy_floor_get(client, db_session, native_pricing):
    """Floor read matches the shared pricing arithmetic (165W, 0.30 EUR/kWh, 1.5 AIT/EUR)."""
    _seed_energy(db_session)
    resp = client.get(
        "/v1/market/native-energy/floor",
        params={"resource_id": RESOURCE, "gpu_count": 1, "duration_seconds": 3600},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["rail"] == "native"
    # 0.165 kW * 0.30 EUR/kWh * 1.5 AIT/EUR * 1h = 0.07425 AIT
    assert data["net_floor_units"] == int(Decimal("0.07425") * 36_000_000)
    assert Decimal(data["net_floor_ait"]) == Decimal("0.07425")


def test_native_energy_floor_get_unknown_resource(client, native_pricing):
    resp = client.get(
        "/v1/market/native-energy/floor",
        params={"resource_id": "ghost", "gpu_count": 1, "duration_seconds": 60},
    )
    assert resp.status_code == 404


@pytest.mark.unit
def test_quote_gpu_derives_chain_id_when_native_unset(
    client, client_token, db_session, native_pricing, available_gpu, monkeypatch
):
    """NATIVE_CHAIN_ID unset + CHAIN_ID=x → the quote binds x (#307)."""
    from coordinator_api.config import settings

    monkeypatch.setattr(settings, "native_chain_id", "")
    monkeypatch.setenv("CHAIN_ID", "derived-chain")
    _seed_energy(db_session)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 1,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["energy_quote"]["chain_id"] == "derived-chain"


@pytest.mark.unit
def test_quote_gpu_explicit_native_chain_id_wins(client, client_token, db_session, native_pricing, available_gpu, monkeypatch):
    """An explicit NATIVE_CHAIN_ID still wins over CHAIN_ID (#307)."""
    from coordinator_api.config import settings

    monkeypatch.setattr(settings, "native_chain_id", "explicit-chain")
    monkeypatch.setenv("CHAIN_ID", "derived-chain")
    _seed_energy(db_session)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 1,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["energy_quote"]["chain_id"] == "explicit-chain"


@pytest.mark.unit
def test_quote_gpu_unconfigured_chain_id_raises_named(
    client, client_token, db_session, native_pricing, available_gpu, monkeypatch, caplog
):
    """Neither NATIVE_CHAIN_ID nor CHAIN_ID → loud 500, env var named (#307)."""
    import logging

    from coordinator_api.config import settings

    monkeypatch.setattr(settings, "native_chain_id", "")
    monkeypatch.delenv("CHAIN_ID", raising=False)
    _seed_energy(db_session)
    with caplog.at_level(logging.ERROR):
        resp = client.post(
            "/v1/market/gpu/quote",
            headers={"Authorization": f"Bearer {client_token}"},
            json={
                "buyer_id": "client1",
                "gpu_id": available_gpu,
                "duration_hours": 1,
                "gpu_count": 1,
                "settlement_route": "native",
            },
        )
    assert resp.status_code == 500
    assert "CHAIN_ID" in caplog.text


@pytest.fixture
def miner_b_token() -> str:
    return create_access_token("miner_B", "miner")


def _booked_gpu(client, token, db_session, client_id: str = "client1", payment_status: str | None = None) -> str:
    """A registered GPU in 'booked' status with an active booking row.

    ``payment_status`` set → the booking carries a JobPayment in that state
    (purchase-path linkage, #1913)."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking

    gpu_id = _register_gpu(client, token)
    gpu = db_session.get(GPURegistry, gpu_id)
    gpu.status = "booked"
    payment_id = None
    if payment_status is not None:
        payment = JobPayment(job_id="job-paid-1", amount=Decimal("1.0"), status=payment_status)
        db_session.add(payment)
        db_session.flush()
        payment_id = payment.id
    db_session.add(
        GPUBooking(
            gpu_id=gpu_id,
            client_id=client_id,
            duration_hours=1.0,
            total_cost=Decimal("1.0"),
            start_time=datetime.now(UTC),
            status="active",
            payment_id=payment_id,
        )
    )
    db_session.commit()
    return gpu_id


@pytest.mark.unit
def test_register_gpu_ignores_body_miner_id(client, miner_token, db_session):
    """#1074: the body miner_id can no longer register a GPU under someone else."""
    gpu_id = _register_gpu(client, miner_token, miner_id="victim_miner")
    gpu = db_session.get(GPURegistry, gpu_id)
    assert gpu.miner_id == "gpu_miner"


@pytest.mark.unit
def test_sell_gpu_requires_owner(client, miner_token, miner_b_token, available_gpu):
    """#1074: another miner's token cannot reprice the GPU."""
    resp = client.post(
        "/v1/market/gpu/sell",
        headers={"Authorization": f"Bearer {miner_b_token}"},
        json={"seller_id": "miner_B", "gpu_id": available_gpu, "listing_price": "0.0001"},
    )
    assert resp.status_code == 403
    resp = client.post(
        "/v1/market/gpu/sell",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"seller_id": "gpu_miner", "gpu_id": available_gpu, "listing_price": "0.04"},
    )
    assert resp.status_code == 200


@pytest.mark.unit
def test_release_gpu_requires_owner_or_client(client, miner_token, miner_b_token, db_session):
    """#1074: another miner cannot cancel someone else's active booking."""
    gpu_id = _booked_gpu(client, miner_token, db_session)
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_b_token}"})
    assert resp.status_code == 403
    gpu = db_session.get(GPURegistry, gpu_id)
    assert gpu.status == "booked"
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 200


@pytest.mark.unit
@pytest.mark.parametrize("live_status", ["confirmed", "escrowed", "disputed"])
def test_release_gpu_blocked_while_payment_live(client, miner_token, db_session, live_status):
    """#1913: a paid booking with live money must not be released — the bound
    job/escrow would still settle after the GPU was freed (or strand the
    buyer with no refund path). #1974: "pending" is unverified, not live
    money — it moved to the releasable set (pinned below)."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status=live_status)
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 409
    assert "live payment" in resp.json()["detail"]
    assert db_session.get(GPURegistry, gpu_id).status == "booked"


@pytest.mark.unit
@pytest.mark.parametrize("settled_status", ["released", "refunded", "failed"])
def test_release_gpu_allowed_after_payment_settled(client, miner_token, db_session, settled_status):
    """#1913: once no live money remains, releasing the GPU is safe."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status=settled_status)
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id).status == "available"


@pytest.mark.unit
def test_release_gpu_allowed_with_pending_payment(client, miner_token, db_session):
    """#1974: a pending payment is unverified (EVM receipt never confirmed,
    or no RPC to check it) — it must not pin the hold. Owner release of a
    pending-payment booking is allowed."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status="pending")
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id).status == "available"


@pytest.mark.unit
def test_release_gpu_dangling_payment_id_fails_closed(client, miner_token, db_session):
    """#1913: a booking naming a payment row that doesn't exist is treated
    as live — fail closed rather than free the GPU over unknown money."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking

    gpu_id = _register_gpu(client, miner_token)
    gpu = db_session.get(GPURegistry, gpu_id)
    gpu.status = "booked"
    db_session.add(
        GPUBooking(
            gpu_id=gpu_id,
            client_id="client1",
            duration_hours=1.0,
            total_cost=Decimal("1.0"),
            start_time=datetime.now(UTC),
            status="active",
            payment_id="missing-payment-id",
        )
    )
    db_session.commit()
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 409


@pytest.mark.unit
def test_confirm_gpu_client_id_must_be_caller(client, miner_token, client_token, db_session):
    """#1074: a booking's client_id can only be set to the caller's own id."""
    gpu_id = _booked_gpu(client, miner_token, db_session, client_id="client1")
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/confirm",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"client_id": "attacker"},
    )
    assert resp.status_code == 403
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/confirm",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"client_id": "client1"},
    )
    assert resp.status_code == 200


def test_buy_gpu_rejects_body_buyer_id_mismatch(client, client_token, db_session, native_pricing, available_gpu):
    """#1075 pin: a purchase whose body buyer_id is not the token sub is 403."""
    _seed_energy(db_session)
    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "0x08aB801150eF3496344cFA78fe025c3B48Caf435",
            "gpu_id": available_gpu,
            "duration_hours": 1,
            "payment_method": "blockchain",
        },
    )
    assert resp.status_code == 403
    assert "buyer_id" in resp.text


def test_buy_gpu_unresolvable_buyer_id_is_400_not_500(client, db_session, native_pricing, available_gpu):
    """#1378: a JWT sub that resolves to no user/wallet/username must be a
    caller error (400), not an uncaught ValueError -> 500."""
    _seed_energy(db_session)
    ghost_token = create_access_token("ghostbuyer-9f3", "client")
    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {ghost_token}"},
        json={
            "buyer_id": "ghostbuyer-9f3",
            "gpu_id": available_gpu,
            "duration_hours": 1,
            "payment_method": "blockchain",
        },
    )
    assert resp.status_code == 400
    assert "not found" in resp.text.lower() or "client reference" in resp.text.lower()


# --- AGENT-SPEND-D-1: agent_id binding on GPU quote/purchase ---

BUYER_AGENT = "gpu-buyer-agent-1"
PROVIDER_AGENT = "gpu-provider-agent-1"


def _seed_agent_mappings(db_session, user_id: str = "client1") -> None:
    from sqlmodel import select

    from coordinator_api.contexts.agent_identity.domain.agent_identity import AgentIdentity, ChainType, CrossChainMapping
    from coordinator_api.contexts.infrastructure.domain.user import User, Wallet

    if db_session.get(User, user_id) is None:
        db_session.add(User(id=user_id, email=f"{user_id}@example.com", username=user_id))
    if not db_session.exec(select(Wallet).where(Wallet.user_id == user_id)).first():
        db_session.add(Wallet(user_id=user_id, address=BUYER.lower()))
    if db_session.exec(select(AgentIdentity).where(AgentIdentity.agent_id == BUYER_AGENT)).first() is None:
        db_session.add(AgentIdentity(agent_id=BUYER_AGENT, owner_address=BUYER.lower()))
    if db_session.exec(select(AgentIdentity).where(AgentIdentity.agent_id == PROVIDER_AGENT)).first() is None:
        db_session.add(AgentIdentity(agent_id=PROVIDER_AGENT, owner_address=PROVIDER.lower()))
    if not db_session.exec(
        select(CrossChainMapping).where(CrossChainMapping.agent_id == BUYER_AGENT, CrossChainMapping.chain_id == 1)
    ).first():
        db_session.add(
            CrossChainMapping(agent_id=BUYER_AGENT, chain_id=1, chain_type=ChainType.ETHEREUM, chain_address=BUYER.lower())
        )
    if not db_session.exec(
        select(CrossChainMapping).where(CrossChainMapping.agent_id == PROVIDER_AGENT, CrossChainMapping.chain_id == 1)
    ).first():
        db_session.add(
            CrossChainMapping(
                agent_id=PROVIDER_AGENT, chain_id=1, chain_type=ChainType.ETHEREUM, chain_address=PROVIDER.lower()
            )
        )
    db_session.commit()


@pytest.mark.unit
def test_gpu_quote_uses_resolved_buyer_in_energy_quote(
    client, client_token, db_session, native_pricing, available_gpu, pricing_engine_override
):
    _seed_energy(db_session)
    _seed_agent_mappings(db_session)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "buyer_agent_id": BUYER_AGENT,
            "gpu_id": available_gpu,
            "duration_hours": 1.0,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 200, resp.text
    quote = resp.json()["energy_quote"]
    assert quote["buyer"].lower() == BUYER.lower()


@pytest.mark.unit
def test_gpu_purchase_forwards_agent_ids_to_payment(
    client,
    client_token,
    db_session,
    native_pricing,
    available_gpu,
    pricing_engine_override,
    monkeypatch,
):
    _seed_energy(db_session)
    _seed_agent_mappings(db_session)
    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "buyer_agent_id": BUYER_AGENT,
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    quote = quote_resp.json()
    captured = {}

    async def fake_create_payment(self, client_id: str, job_id: str, payment_data):
        captured["payment_data"] = payment_data
        return JobPayment(
            id="pay_gpu_agent",
            job_id=job_id,
            amount=payment_data.amount,
            status="escrowed",
            currency="AITBC",
            payment_method="aitbc_token",
        )

    monkeypatch.setattr(PaymentService, "create_payment", fake_create_payment)

    buy_resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "payment_method": "blockchain",
            "energy_quote": quote["energy_quote"],
            "protected": True,
            "job_id": quote["job_id"],
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "buyer_agent_id": BUYER_AGENT,
            "provider_agent_id": PROVIDER_AGENT,
            "buyer_lock_signature": "0xdeadbeef",
            "buyer_lock_nonce": 1,
        },
    )
    assert buy_resp.status_code == 200, buy_resp.text
    pd = captured.get("payment_data")
    assert pd is not None
    assert pd.buyer_agent_id == BUYER_AGENT
    assert pd.provider_agent_id == PROVIDER_AGENT


@pytest.mark.unit
def test_gpu_quote_rejects_mismatching_buyer_address_with_agent_id(
    client, db_session, native_pricing, available_gpu, pricing_engine_override
):
    _seed_energy(db_session)
    _seed_agent_mappings(db_session)
    # #1848: the quote is buyer-bound, so the token sub must equal buyer_id for
    # the agent-binding mismatch check (400) to be reached.
    wallet_token = create_access_token("0x0000000000000000000000000000000000000001", "client")
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {wallet_token}"},
        json={
            "buyer_id": "0x0000000000000000000000000000000000000001",
            "buyer_agent_id": BUYER_AGENT,
            "gpu_id": available_gpu,
            "duration_hours": 1.0,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 400
    assert "buyer_id" in resp.text.lower()


@pytest.mark.unit
def test_gpu_purchase_resolves_buyer_address_from_agent_id(
    client,
    client_token,
    db_session,
    native_pricing,
    available_gpu,
    pricing_engine_override,
    monkeypatch,
):
    _seed_energy(db_session)
    _seed_agent_mappings(db_session)
    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "buyer_agent_id": BUYER_AGENT,
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    quote = quote_resp.json()
    captured = {}

    async def fake_create_payment(self, client_id: str, job_id: str, payment_data):
        captured["payment_data"] = payment_data
        return JobPayment(
            id="pay_gpu_agent2",
            job_id=job_id,
            amount=payment_data.amount,
            status="escrowed",
            currency="AITBC",
            payment_method="aitbc_token",
        )

    monkeypatch.setattr(PaymentService, "create_payment", fake_create_payment)

    buy_resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "payment_method": "blockchain",
            "energy_quote": quote["energy_quote"],
            "protected": True,
            "job_id": quote["job_id"],
            "provider_address": PROVIDER,
            "buyer_agent_id": BUYER_AGENT,
            "provider_agent_id": PROVIDER_AGENT,
            "buyer_lock_signature": "0xdeadbeef",
            "buyer_lock_nonce": 1,
        },
    )
    assert buy_resp.status_code == 200, buy_resp.text
    pd = captured["payment_data"]
    assert pd.buyer_address.lower() == BUYER.lower()
    assert pd.buyer_agent_id == BUYER_AGENT


@pytest.mark.unit
def test_buy_gpu_rejects_foreign_prepared_job(
    client, client_token, db_session, native_pricing, available_gpu, pricing_engine_override
):
    """#2676: a purchase naming another client's job_id must 403 before any
    state is touched — previously the payment ownership 403 cancelled the
    victim's QUEUED/RUNNING job in the failure handler."""
    _seed_energy(db_session)
    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200
    victim_job_id = quote_resp.json()["job_id"]
    db_session.expire_all()
    victim_state = db_session.get(Job, victim_job_id).state

    attacker_token = create_access_token("client-1", "client")
    buy_resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {attacker_token}"},
        json={
            "buyer_id": "client-1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "payment_method": "blockchain",
            "job_id": victim_job_id,
        },
    )
    assert buy_resp.status_code == 403

    db_session.expire_all()
    victim = db_session.get(Job, victim_job_id)
    assert victim.state == victim_state
    gpu = db_session.get(GPURegistry, available_gpu)
    assert gpu.status == "available"


# --- CE-004/CE-005: booking squatting expiry + delete_gpu IDOR ---


@pytest.fixture
def admin_token() -> str:
    return create_access_token("admin1", "admin")


@pytest.mark.unit
def test_book_gpu_binds_calling_client(client, client_token, available_gpu, pricing_engine_override, db_session):
    """CE-004: the booking row records who booked it, so they can release it."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/book",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"duration_hours": 1},
    )
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    assert booking.client_id == "client1"
    # The booker can now release their own hold.
    rel = client.post(f"/v1/market/gpu/{available_gpu}/release", headers={"Authorization": f"Bearer {client_token}"})
    assert rel.status_code == 200


@pytest.mark.unit
def test_book_gpu_stale_unpaid_hold_expires(
    client, client_token, miner_token, available_gpu, pricing_engine_override, db_session
):
    """CE-004: an unpaid hold older than the TTL frees the GPU for the next booker."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/book",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"duration_hours": 1},
    )
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    # Fresh hold still blocks a second booking.
    resp2 = client.post(
        f"/v1/market/gpu/{available_gpu}/book",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"duration_hours": 1},
    )
    assert resp2.status_code == 409
    # Age the hold past the TTL with no payment recorded.
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(booking)
    db_session.commit()
    # The next gated access expires it lazily and the GPU is bookable again.
    resp3 = client.post(
        f"/v1/market/gpu/{available_gpu}/book",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"duration_hours": 1},
    )
    assert resp3.status_code == 201, resp3.text
    db_session.refresh(booking)
    assert booking.status == "expired"
    gpu = db_session.get(GPURegistry, available_gpu)
    assert gpu.status == "booked"  # re-booked by the second caller


def _book_with_job(client, token, gpu_id, job_id=None):
    body = {"duration_hours": 1}
    if job_id is not None:
        body["job_id"] = job_id
    return client.post(
        f"/v1/market/gpu/{gpu_id}/book",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )


@pytest.mark.unit
def test_book_gpu_stale_hold_expires_despite_paid_job_link(
    client, client_token, available_gpu, pricing_engine_override, db_session
):
    """#1923/F12: an unpaid book_gpu hold expires strictly by TTL even when
    its caller-supplied job_id carries a same-client paid JobPayment — one
    paid purchase must not pin unlimited squatting holds. Only a payment
    bound via booking.payment_id protects a hold."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    job = Job(id="job_paid_1", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    assert booking.job_id == job.id
    assert booking.payment_id is None
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(booking)
    db_session.add(
        JobPayment(
            id="pay_" + booking.id,
            job_id=job.id,
            amount=Decimal("1.0"),
            status="escrowed",
        )
    )
    db_session.commit()
    # The paid payment is not bound to THIS booking → the hold expires.
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 201, resp2.text
    db_session.refresh(booking)
    assert booking.status == "expired"


@pytest.mark.unit
def test_book_gpu_stale_foreign_paid_job_does_not_pin_hold(
    client, client_token, miner_token, available_gpu, pricing_engine_override, db_session
):
    """#1199: a caller-supplied job_id pointing at someone else's paid job
    must not keep this booking alive past the TTL."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    victim_job = Job(id="job_victim_1", client_id="victim_user", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(victim_job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=victim_job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(booking)
    db_session.add(
        JobPayment(
            id="pay_victim_1",
            job_id=victim_job.id,
            amount=Decimal("1.0"),
            status="escrowed",
        )
    )
    db_session.commit()
    # The foreign paid job must not pin the hold: next gated call expires it.
    resp2 = _book_with_job(client, miner_token, available_gpu)
    assert resp2.status_code == 201, resp2.text
    db_session.refresh(booking)
    assert booking.status == "expired"


@pytest.mark.unit
@pytest.mark.parametrize("bad_duration", [0, -1, 8760.0001, float("nan"), float("inf"), float("-inf")])
def test_buy_request_rejects_out_of_range_duration(bad_duration):
    """#1923/F13: GPUBuyRequest.duration_hours carries the same bounds and
    finite checks as GPUQuoteRequest — NaN/inf previously reached
    timedelta/Decimal math unchecked."""
    from pydantic import ValidationError

    from coordinator_api.contexts.market.routers.market_gpu import GPUBuyRequest

    with pytest.raises(ValidationError):
        GPUBuyRequest(buyer_id="client1", gpu_id="gpu_x", duration_hours=bad_duration)


@pytest.mark.unit
def test_buy_request_accepts_boundary_durations():
    """#1923/F13: the quote/book bounds (0.0167h .. 8760h) stay purchasable."""
    from coordinator_api.contexts.market.routers.market_gpu import GPUBuyRequest

    for duration in (0.0167, 1.0, 8760):
        req = GPUBuyRequest(buyer_id="client1", gpu_id="gpu_x", duration_hours=duration)
        assert req.duration_hours == duration


@pytest.mark.unit
def test_buy_gpu_rejects_bad_duration_over_api(client, client_token):
    """#1923/F13: the bound is enforced at the edge — 422 before any lookup."""
    resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"buyer_id": "client1", "gpu_id": "gpu_nonexistent", "duration_hours": 0},
    )
    assert resp.status_code == 422


@pytest.mark.unit
@pytest.mark.parametrize("bad_duration", [0, -1, 8760.0001, float("nan"), float("inf"), float("-inf")])
def test_book_request_rejects_out_of_range_duration(bad_duration):
    """#1931: GPUBookRequest.duration_hours carries the same bounds and
    finite checks as GPUBuyRequest — NaN previously slipped past the
    manual <=0 / >8760 checks into timedelta(hours=nan)."""
    from pydantic import ValidationError

    from coordinator_api.contexts.market.routers.market_gpu import GPUBookRequest

    with pytest.raises(ValidationError):
        GPUBookRequest(duration_hours=bad_duration)


@pytest.mark.unit
def test_book_request_accepts_boundary_durations():
    """#1931: the quote/buy bounds (0.0167h .. 8760h) stay bookable."""
    from coordinator_api.contexts.market.routers.market_gpu import GPUBookRequest

    for duration in (0.0167, 1.0, 8760):
        req = GPUBookRequest(duration_hours=duration)
        assert req.duration_hours == duration


@pytest.mark.unit
def test_book_gpu_rejects_nan_duration_over_api(client, client_token, available_gpu):
    """#1931: a literal NaN in the request body is rejected with 422 before
    any GPU lookup (sent raw — strict JSON serializers refuse to emit NaN)."""
    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/book",
        headers={"Authorization": f"Bearer {client_token}", "Content-Type": "application/json"},
        content=b'{"duration_hours": NaN}',
    )
    assert resp.status_code == 422


@pytest.mark.unit
def test_delete_gpu_requires_owner_or_admin(client, miner_token, miner_b_token, admin_token, available_gpu, db_session):
    """CE-005: a non-owner non-admin cannot delete another miner's listing."""
    resp = client.delete(f"/v1/market/gpu/{available_gpu}", headers={"Authorization": f"Bearer {miner_b_token}"})
    assert resp.status_code == 403
    assert db_session.get(GPURegistry, available_gpu) is not None
    resp = client.delete(f"/v1/market/gpu/{available_gpu}", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, available_gpu) is None


@pytest.mark.unit
def test_delete_gpu_force_requires_admin(client, miner_token, admin_token, db_session):
    """CE-005: force-deleting a booked GPU is admin-only, even for the owner."""
    gpu_id = _booked_gpu(client, miner_token, db_session)
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {miner_token}"})
    assert resp.status_code == 403
    assert db_session.get(GPURegistry, gpu_id) is not None
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id) is None


@pytest.mark.unit
@pytest.mark.parametrize("live_status", ["pending_acceptance", "disputed", "settlement_failed"])
def test_book_gpu_stale_post_escrowed_hold_survives(
    client, client_token, available_gpu, pricing_engine_override, db_session, live_status
):
    """#1924: holds whose payment is past 'escrowed' but still backed by live
    money must not be TTL-expired — the paid-check now follows REFUNDABLE_STATES."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    job = Job(id=f"job_{live_status}_1", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    # #1923: only a payment BOUND via booking.payment_id protects a hold —
    # bind it explicitly (job-linkage no longer counts for book_gpu holds).
    booking.payment_id = "pay_" + booking.id
    db_session.add(booking)
    db_session.add(
        JobPayment(
            id="pay_" + booking.id,
            job_id=job.id,
            amount=Decimal("1.0"),
            status=live_status,
        )
    )
    db_session.commit()
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 409
    db_session.refresh(booking)
    assert booking.status == "active"


@pytest.mark.unit
def test_book_gpu_stale_pending_payment_hold_expires(client, client_token, available_gpu, pricing_engine_override, db_session):
    """#1974: a bound payment still 'pending' is UNVERIFIED — an EVM receipt
    that never mined (or no RPC to check it) must not shield the hold. The
    #1930 pending shield let a made-up evm_tx_hash squat a GPU for 24h at
    zero cost; pending now expires by the normal booking TTL like unpaid
    work, and owner/admin may still release it explicitly."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    job = Job(id="job_pending_1", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    booking.payment_id = "pay_" + booking.id
    db_session.add(booking)
    db_session.add(JobPayment(id="pay_" + booking.id, job_id=job.id, amount=Decimal("1.0"), status="pending"))
    db_session.commit()
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 201, resp2.text
    db_session.refresh(booking)
    assert booking.status == "expired"


@pytest.mark.unit
def test_book_gpu_stale_aged_pending_payment_hold_expires(
    client, client_token, available_gpu, pricing_engine_override, db_session, monkeypatch
):
    """#1974 respin: the mined+bound pending shield is age-bounded — even a
    receipt that verifies, a payment older than _PENDING_SHIELD_TTL must not
    pin the hold."""
    from datetime import timedelta

    import importlib

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")
    monkeypatch.setattr(market_gpu, "_pending_payment_mined", lambda payment: True)
    job = Job(id="job_pending_old", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=2)
    booking.payment_id = "pay_" + booking.id
    db_session.add(booking)
    payment = JobPayment(id="pay_" + booking.id, job_id=job.id, amount=Decimal("1.0"), status="pending")
    payment.created_at = datetime.now(UTC) - timedelta(hours=25)
    db_session.add(payment)
    db_session.commit()
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 201, resp2.text
    db_session.refresh(booking)
    assert booking.status == "expired"


@pytest.mark.unit
def test_book_gpu_stale_pending_mined_bound_hold_survives(
    client, client_token, available_gpu, pricing_engine_override, db_session, monkeypatch
):
    """#1974 respin: a fresh pending payment whose EVM receipt mined AND
    re-binds to the payment's contract/chain/agreement shields the hold —
    real money in flight must not lose its GPU to the TTL."""
    from datetime import timedelta

    import importlib

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")
    monkeypatch.setattr(market_gpu, "_pending_payment_mined", lambda payment: True)
    job = Job(id="job_pending_mined", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    booking.payment_id = "pay_" + booking.id
    db_session.add(booking)
    db_session.add(JobPayment(id="pay_" + booking.id, job_id=job.id, amount=Decimal("1.0"), status="pending"))
    db_session.commit()
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 409
    db_session.refresh(booking)
    assert booking.status == "active"


@pytest.mark.unit
def test_pending_payment_mined_requires_bound_receipt(monkeypatch):
    """#1974 respin: `_pending_payment_mined` fails closed on every missing
    or mismatched binding — a bare successful tx hash is not proof."""
    import importlib

    from coordinator_api.config import settings

    market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")
    contract = "0xAbC0000000000000000000000000000000000D"
    other = "0x1111111111111111111111111111111111111111"
    meta = {
        "evm_tx_hash": "0x" + "ab" * 32,
        "evm_contract": contract,
        "evm_chain_id": 1,
        "evm_agreement_id": 42,
    }

    def _payment(payment_meta=None):
        return JobPayment(
            job_id="j1",
            amount=Decimal("1.0"),
            status="pending",
            meta_data=dict(meta) if payment_meta is None else payment_meta,
        )

    def _receipt(**over):
        from aitbc.market.evm_rental_receipt import AGREEMENT_STARTED_TOPIC0

        topic1 = "0x" + (42).to_bytes(32, "big").hex()
        r = {
            "to": contract,
            "chainId": 1,
            "status": 1,
            "log_entries": [{"address": contract, "topics": [AGREEMENT_STARTED_TOPIC0, topic1], "data": "0x"}],
        }
        r.update(over)
        return r

    class _FakeRPC:
        receipt = _receipt()

        def __init__(self, *a, **kw):
            pass

        def get_transaction_receipt(self, tx_hash):
            return type(self).receipt

    monkeypatch.setattr(settings, "eth_rpc_url", "http://rpc.test")
    monkeypatch.setattr(market_gpu, "EthereumRPCClient", _FakeRPC)

    # Happy path: successful receipt bound to contract/chain/agreement.
    assert market_gpu._pending_payment_mined(_payment()) is True
    # No RPC configured.
    monkeypatch.setattr(settings, "eth_rpc_url", None)
    assert market_gpu._pending_payment_mined(_payment()) is False
    monkeypatch.setattr(settings, "eth_rpc_url", "http://rpc.test")
    # Missing binding fields each fail closed.
    for field in ("evm_tx_hash", "evm_contract", "evm_chain_id", "evm_agreement_id"):
        m = dict(meta)
        m.pop(field)
        assert market_gpu._pending_payment_mined(_payment(m)) is False, field
    # Unmined / failed / foreign receipts fail closed.
    _FakeRPC.receipt = None
    assert market_gpu._pending_payment_mined(_payment()) is False
    _FakeRPC.receipt = _receipt(status=0)
    assert market_gpu._pending_payment_mined(_payment()) is False
    _FakeRPC.receipt = _receipt(to=other)
    assert market_gpu._pending_payment_mined(_payment()) is False
    _FakeRPC.receipt = _receipt(chainId=2)
    assert market_gpu._pending_payment_mined(_payment()) is False
    # Right contract+chain but a different agreement id does not bind.
    from aitbc.market.evm_rental_receipt import AGREEMENT_STARTED_TOPIC0

    bad_topic = "0x" + (43).to_bytes(32, "big").hex()
    _FakeRPC.receipt = _receipt(
        log_entries=[{"address": contract, "topics": [AGREEMENT_STARTED_TOPIC0, bad_topic], "data": "0x"}]
    )
    assert market_gpu._pending_payment_mined(_payment()) is False
    _FakeRPC.receipt = _receipt(log_entries=[])
    assert market_gpu._pending_payment_mined(_payment()) is False


@pytest.mark.unit
def test_release_gpu_admin_allowed_with_pending_payment(client, miner_token, admin_token, db_session):
    """#1974 respin: card 4A says owner/ADMIN may release pending holds —
    release_gpu previously 403'd pure admins before the payment check."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status="pending")
    resp = client.post(f"/v1/market/gpu/{gpu_id}/release", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id).status == "available"


@pytest.mark.unit
def test_book_gpu_stale_skipped_payment_hold_expires(client, client_token, available_gpu, pricing_engine_override, db_session):
    """#1930: 'skipped' is terminal no-money (escrow unavailable) — it must
    NOT shield a stale hold from expiry."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    job = Job(id="job_skipped_1", client_id="client1", payload={"type": "gpu_compute"}, constraints={})
    db_session.add(job)
    db_session.commit()
    resp = _book_with_job(client, client_token, available_gpu, job_id=job.id)
    assert resp.status_code == 201, resp.text
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == available_gpu)).one()
    booking.created_at = datetime.now(UTC) - timedelta(hours=1)
    booking.payment_id = "pay_" + booking.id
    db_session.add(booking)
    db_session.add(JobPayment(id="pay_" + booking.id, job_id=job.id, amount=Decimal("1.0"), status="skipped"))
    db_session.commit()
    resp2 = _book_with_job(client, client_token, available_gpu)
    assert resp2.status_code == 201, resp2.text
    db_session.refresh(booking)
    assert booking.status == "expired"


@pytest.mark.unit
@pytest.mark.parametrize("live_status", ["escrowed", "pending_acceptance", "disputed", "settlement_failed"])
def test_delete_gpu_force_blocked_with_live_payment(client, miner_token, admin_token, db_session, live_status):
    """#1924: admin force-delete must not orphan a booking whose payment still
    has live money — same fail-closed rule as the #1913 release guard."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status=live_status)
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 409
    assert "live payment" in resp.json()["detail"]
    assert db_session.get(GPURegistry, gpu_id).status == "booked"


@pytest.mark.unit
def test_delete_gpu_force_cancels_unpaid_booking(client, miner_token, admin_token, db_session):
    """#1924: force-deleting a GPU with an unpaid hold cancels the booking row
    instead of leaving it active/orphaned."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    gpu_id = _booked_gpu(client, miner_token, db_session)
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id) is None
    booking = db_session.exec(select(GPUBooking).where(GPUBooking.gpu_id == gpu_id)).one()
    assert booking.status == "cancelled"


@pytest.mark.unit
@pytest.mark.parametrize("settled_status", ["released", "refunded", "failed"])
def test_delete_gpu_force_allowed_after_payment_settled(client, miner_token, admin_token, db_session, settled_status):
    """#1924: once no live money remains, admin force-delete proceeds."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status=settled_status)
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id) is None


@pytest.mark.unit
def test_delete_gpu_force_allowed_with_pending_payment(client, miner_token, admin_token, db_session):
    """#1974: admin force-delete may clear a pending-payment hold — pending
    is unverified, not committed money."""
    gpu_id = _booked_gpu(client, miner_token, db_session, payment_status="pending")
    resp = client.delete(f"/v1/market/gpu/{gpu_id}?force=true", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200
    assert db_session.get(GPURegistry, gpu_id) is None


@pytest.mark.unit
def test_purchase_sibling_bookings_share_the_job_payment(
    client, client_token, miner_token, db_session, native_pricing, pricing_engine_override, monkeypatch
):
    """#1231 post-F2 (#4521): two purchase bookings bound to ONE prepared
    job_id can only ever share the job's single JobPayment row —
    UNIQUE(job_id) makes a second payment unrepresentable and
    ``create_payment`` returns the live row to the sibling purchase. The
    paid-check keys on ``GPUBooking.payment_id``, so siblings judge
    identically by construction: a live payment shields both holds, a
    terminal no-money payment expires both."""
    from datetime import timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking
    from sqlmodel import select

    _seed_energy(db_session)
    gpu_a = _register_gpu(client, miner_token)
    gpu_b = _register_gpu(client, miner_token, resource_id="gpu-b")

    quote_resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": gpu_a,
            "duration_hours": 1,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert quote_resp.status_code == 200, quote_resp.text
    quote = quote_resp.json()
    job_id = quote["job_id"]

    shared: dict[str, JobPayment] = {}

    async def fake_create_payment(self, client_id: str, job_id: str, payment_data) -> JobPayment:
        # Post-F2 shape: UNIQUE(job_id) — the first purchase creates the
        # job's sole row; the sibling purchase gets that same row back
        # (live_payment_for_job / _payment_row_for_new_attempt), so both
        # bookings bind the same payment_id. Persist like the real service
        # does — the expiry check reads the job_payments table.
        row = shared.get("row")
        if row is None:
            row = JobPayment(
                id="pay_sib",
                job_id=job_id,
                amount=payment_data.amount,
                status="escrowed",
                currency="AITBC",
                payment_method="aitbc_token",
            )
            self.session.add(row)
            self.session.commit()
            shared["row"] = row
        return row

    monkeypatch.setattr(PaymentService, "create_payment", fake_create_payment)

    for gpu_id in (gpu_a, gpu_b):
        resp = client.post(
            "/v1/market/gpu/purchase",
            headers={"Authorization": f"Bearer {client_token}"},
            json={
                "buyer_id": "client1",
                "gpu_id": gpu_id,
                "duration_hours": 1,
                "payment_method": "blockchain",
                "job_id": job_id,
                "energy_quote": quote["energy_quote"],
                "protected": True,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "purchased"

    bookings = {b.gpu_id: b for b in db_session.exec(select(GPUBooking).where(GPUBooking.job_id == job_id)).all()}
    assert set(bookings) == {gpu_a, gpu_b}
    # F2: siblings can only share the one payment row — the divergent
    # paid/unpaid pair the #1231 test pinned is no longer representable.
    assert bookings[gpu_a].payment_id == bookings[gpu_b].payment_id == "pay_sib"

    # Age both holds past the TTL. The shared payment is escrowed (live
    # money covering the job's gpu_count) -> BOTH holds survive.
    for b in bookings.values():
        b.created_at = datetime.now(UTC) - timedelta(hours=1)
        db_session.add(b)
    db_session.commit()

    resp_b = _book_with_job(client, miner_token, gpu_b)
    assert resp_b.status_code == 409
    db_session.refresh(bookings[gpu_b])
    assert bookings[gpu_b].status == "active"

    # Payment goes terminal with no money left -> BOTH holds now expire.
    unpaid = db_session.get(JobPayment, "pay_sib")
    unpaid.status = "refunded"
    db_session.add(unpaid)
    db_session.commit()

    resp_b2 = _book_with_job(client, miner_token, gpu_b)
    assert resp_b2.status_code == 201, resp_b2.text
    db_session.refresh(bookings[gpu_b])
    assert bookings[gpu_b].status == "expired"

    resp_a2 = _book_with_job(client, miner_token, gpu_a)
    assert resp_a2.status_code == 201, resp_a2.text
    db_session.refresh(bookings[gpu_a])
    assert bookings[gpu_a].status == "expired"


@pytest.mark.unit
def test_pricing_endpoint_survives_zero_static_price(client, client_token, miner_token, db_session, pricing_engine_override):
    """#1373: zero-priced listings made avg_price_change_percent divide by
    zero -> unhandled 500 on GET /market/pricing/{model}."""
    from urllib.parse import quote

    _register_gpu(client, miner_token, price_per_hour="0")
    resp = client.get(
        f"/v1/market/pricing/{quote(MODEL)}",
        headers={"Authorization": f"Bearer {client_token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["price_comparison"]["avg_price_change_percent"] == 0


@pytest.mark.unit
def test_add_gpu_review_binds_authenticated_user(client, client_token, miner_token, db_session):
    """#1377: review user_id comes from the JWT sub, not a hardcoded placeholder.

    #3021: reviews are anchored to a real rental — the reviewer needs a
    non-cancelled GPUBooking on the listing (booking-proof, mirroring
    reputation.py's feedback eligibility).
    """
    from coordinator_api.contexts.market.domain.gpu_market import GPUReview

    gpu_id = _booked_gpu(client, miner_token, db_session)
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/reviews",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"rating": 5, "comment": "fast"},
    )
    assert resp.status_code == 201, resp.text
    review = db_session.query(GPUReview).filter_by(gpu_id=gpu_id).one()
    assert review.user_id == "client1"


@pytest.mark.unit
def test_add_gpu_review_requires_booking(client, client_token, db_session, available_gpu):
    """#3021 AUTHZ-GPU-REVIEW-BOOKING-PROOF-1: no rental, no review.

    A client with no GPUBooking on the listing gets 403, not a free rating
    write — same eligibility shape as reputation.py's community feedback.
    """
    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/reviews",
        headers={"Authorization": f"Bearer {client_token}"},
        json={"rating": 5, "comment": "never rented this"},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.unit
def test_add_gpu_review_dedupes_per_reviewer_and_gpu(client, client_token, miner_token, db_session):
    """#3021: one review per (reviewer, GPU) — the second POST is a 409."""
    gpu_id = _booked_gpu(client, miner_token, db_session)
    headers = {"Authorization": f"Bearer {client_token}"}
    first = client.post(f"/v1/market/gpu/{gpu_id}/reviews", headers=headers, json={"rating": 4, "comment": "ok"})
    assert first.status_code == 201, first.text
    second = client.post(f"/v1/market/gpu/{gpu_id}/reviews", headers=headers, json={"rating": 1, "comment": "changed my mind"})
    assert second.status_code == 409, second.text


@pytest.mark.unit
def test_add_gpu_review_admin_bypass(client, admin_token, db_session, available_gpu):
    """#3021: admins moderate without a booking, same as reputation feedback."""
    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/reviews",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"rating": 3, "comment": "mod"},
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.unit
def test_add_gpu_review_requires_auth(client, db_session, available_gpu):
    """#1377: the review write route must reject unauthenticated callers."""
    resp = client.post(
        f"/v1/market/gpu/{available_gpu}/reviews",
        json={"rating": 4, "comment": "x"},
    )
    assert resp.status_code in (401, 403)


@pytest.mark.unit
def test_get_gpu_reviews_respects_limit(client, db_session, available_gpu):
    """#1377: the limit query param was accepted but never applied."""
    from datetime import UTC, datetime, timedelta

    from coordinator_api.contexts.market.domain.gpu_market import GPUReview

    # Seed rows directly — POSTing three reviews as one user would now
    # (correctly) hit the #3021 one-review-per-(reviewer, GPU) dedup.
    base = datetime.now(UTC)
    for i, rating in enumerate((5, 4, 3)):
        db_session.add(
            GPUReview(
                gpu_id=available_gpu,
                user_id=f"reviewer-{i}",
                rating=rating,
                comment=f"r{rating}",
                created_at=base - timedelta(minutes=i),
            )
        )
    db_session.commit()
    resp = client.get(f"/v1/market/gpu/{available_gpu}/reviews?limit=2")
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["reviews"]) == 2


# --- #2000: a failed quote must not leave an unpriced dispatchable job ---


def _quote_payload(gpu_id: str, **extra) -> dict:
    return {
        "buyer_id": "client1",
        "gpu_id": gpu_id,
        "duration_hours": 8760,
        "gpu_count": 1,
        "settlement_route": "native",
        **extra,
    }


def _client_jobs(db_session) -> list[Job]:
    db_session.expire_all()
    return list(db_session.query(Job).all())


def _online_miner(db_session) -> Miner:
    miner = Miner(
        id="miner_2000",
        region="localhost",
        capabilities={"gpus": [{"name": MODEL, "memory_mb": 16380}]},
        status="ONLINE",
        last_heartbeat=datetime.now(UTC),
    )
    db_session.add(miner)
    db_session.commit()
    return miner


@pytest.mark.unit
def test_refused_quote_leaves_no_dispatchable_job(client, client_token, db_session, native_pricing, available_gpu):
    """A quote refused by evaluate_quote (cap below the minimum) is a 422 AND the
    already-committed job is cancelled: nothing a miner can pick up."""
    _seed_energy(db_session)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_quote_payload(available_gpu, buyer_max_amount=0.000001),
    )
    assert resp.status_code == 422
    jobs = _client_jobs(db_session)
    assert jobs and all(j.state == "CANCELED" for j in jobs)
    assert JobService(db_session).acquire_next_job(_online_miner(db_session)) is None


@pytest.mark.unit
def test_quote_build_failure_cancels_the_job(client, client_token, db_session, native_pricing, available_gpu, monkeypatch):
    from fastapi import HTTPException

    import importlib

    market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")

    def _boom(**_kwargs):
        raise HTTPException(status_code=502, detail="oracle down")

    _seed_energy(db_session)
    monkeypatch.setattr(market_gpu, "_build_energy_quote", _boom)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_quote_payload(available_gpu),
    )
    assert resp.status_code == 502
    jobs = _client_jobs(db_session)
    assert jobs and all(j.state == "CANCELED" for j in jobs)
    assert JobService(db_session).acquire_next_job(_online_miner(db_session)) is None


@pytest.mark.unit
def test_quote_job_is_held_while_unpriced(client, client_token, db_session, native_pricing, available_gpu, monkeypatch):
    """The success-path race: at the moment the quote is being priced the job is
    already committed — it must be non-dispatchable then, not only afterwards."""
    import importlib

    market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")

    seen: dict[str, object] = {}
    real = market_gpu._build_energy_quote

    def _spy(**kwargs):
        job = db_session.get(Job, kwargs["job_id"])
        seen["payment_status"] = job.payment_status
        seen["miner_pick"] = JobService(db_session).acquire_next_job(_online_miner(db_session))
        return real(**kwargs)

    _seed_energy(db_session)
    monkeypatch.setattr(market_gpu, "_build_energy_quote", _spy)
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json=_quote_payload(available_gpu, duration_hours=0.05),
    )
    assert resp.status_code == 200
    assert seen["payment_status"] == "pending"
    assert seen["miner_pick"] is None


@pytest.mark.unit
def test_create_job_default_is_unchanged_and_hold_is_opt_in(db_session):
    from coordinator_api.schemas import JobCreate

    svc = JobService(db_session)
    plain = svc.create_job("client1", JobCreate(payload={"type": "x"}, ttl_seconds=60))
    held = svc.create_job("client1", JobCreate(payload={"type": "x"}, ttl_seconds=60), payment_hold=True)
    assert plain.payment_status is None
    assert held.payment_status == "pending"


@pytest.mark.unit
def test_quote_binds_job_model_id_to_the_quote_profile(client, client_token, db_session, native_pricing, available_gpu):
    """#2300: a registry row without model_id must not leave the raw GPU name on the job.

    The purchase check compares quote.model_id with job.model_id, so the job is
    bound to the quote's own energy-profile id.
    """
    _seed_energy(db_session)
    gpu = db_session.get(GPURegistry, available_gpu)
    gpu.model_id = None
    db_session.add(gpu)
    db_session.commit()
    resp = client.post(
        "/v1/market/gpu/quote",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": available_gpu,
            "duration_hours": 0.05,
            "gpu_count": 1,
            "settlement_route": "native",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    job = db_session.get(Job, data["job_id"])
    assert job.model_id == data["energy_quote"]["model_id"]
    assert job.model_id != MODEL


@pytest.mark.unit
def test_confirm_gpu_cannot_takeover_booking(client, miner_token, db_session):
    """#2679: naming yourself in client_id is not owning the booking — an
    unrelated caller must not overwrite the active booking's client_id."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking

    gpu_id = _booked_gpu(client, miner_token, db_session, client_id="victim_client")
    attacker = create_access_token("attacker", "client")
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/confirm",
        headers={"Authorization": f"Bearer {attacker}"},
        json={"client_id": "attacker"},
    )
    assert resp.status_code == 403
    booking = db_session.execute(
        select(GPUBooking).where(GPUBooking.gpu_id == gpu_id, GPUBooking.status == "active")
    ).scalar_one()
    assert booking.client_id == "victim_client"


@pytest.mark.unit
def test_confirm_gpu_booking_client_confirms(client, miner_token, db_session):
    """#2679: the booking's own client may confirm (client_id == caller)."""
    gpu_id = _booked_gpu(client, miner_token, db_session, client_id="victim_client")
    victim = create_access_token("victim_client", "client")
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/confirm",
        headers={"Authorization": f"Bearer {victim}"},
        json={"client_id": "victim_client"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "confirmed"


@pytest.mark.unit
def test_confirm_gpu_admin_may_reassign(client, miner_token, db_session):
    """#2679: admin keeps the ops override, consistent with release."""
    from coordinator_api.contexts.market.domain.gpu_market import GPUBooking

    gpu_id = _booked_gpu(client, miner_token, db_session, client_id="victim_client")
    admin = create_access_token("admin-1", "admin")
    resp = client.post(
        f"/v1/market/gpu/{gpu_id}/confirm",
        headers={"Authorization": f"Bearer {admin}"},
        json={"client_id": "admin-1"},
    )
    assert resp.status_code == 200
    booking = db_session.execute(
        select(GPUBooking).where(GPUBooking.gpu_id == gpu_id, GPUBooking.status == "active")
    ).scalar_one()
    assert booking.client_id == "admin-1"


@pytest.mark.unit
def test_pricing_get_is_read_only_no_price_rows(client, client_token, miner_token, db_session):
    """#2707: the unauthenticated GET /market/pricing/{model} must not persist
    PricingHistory/PricingAuditLog rows — the engine is called with
    persist=False so the quote is computed read-only."""
    from types import SimpleNamespace
    from urllib.parse import quote

    from coordinator_api.contexts.market.routers.market_gpu import get_pricing_engine

    calls: list[dict] = []

    async def _fake_price(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            recommended_price=Decimal("1.5"),
            confidence_score=0.9,
            price_trend=SimpleNamespace(value="stable"),
            reasoning=["test"],
        )

    engine = type("FakeEngine", (), {"calculate_dynamic_price": staticmethod(_fake_price)})()
    app.dependency_overrides[get_pricing_engine] = lambda: engine
    try:
        _register_gpu(client, miner_token)
        resp = client.get(
            f"/v1/market/pricing/{quote(MODEL)}",
            headers={"Authorization": f"Bearer {client_token}"},
        )
        assert resp.status_code == 200, resp.text
    finally:
        app.dependency_overrides.pop(get_pricing_engine, None)

    assert calls, "dynamic pricer was not invoked"
    assert all(c.get("persist") is False for c in calls)


def test_native_energy_profile_rejects_implausible_tbp(client, miner_token):
    """#2820: tbp_watts is miner-writable and feeds the protected floor —
    an unbounded value must 400 at admission, not overflow int64 at insert."""
    _register_gpu(client, miner_token)
    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 100_000, "eur_per_kwh": "0.30"},
    )
    assert resp.status_code == 400
    assert "tbp_watts" in resp.json()["detail"]


def test_native_energy_profile_rejects_implausible_eur_per_kwh(client, miner_token):
    """#2820: eur_per_kwh gets the same plausibility banding as the global
    AIT/EUR rate — absurd magnitudes must not move the energy floor."""
    _register_gpu(client, miner_token)
    for bad in ("3", "0.0001"):
        resp = client.post(
            "/v1/market/native-energy/profile",
            headers={"Authorization": f"Bearer {miner_token}"},
            json={"resource_id": RESOURCE, "tbp_watts": 165, "eur_per_kwh": bad},
        )
        assert resp.status_code == 400, f"eur_per_kwh={bad}: {resp.text}"
        assert "plausible band" in resp.json()["detail"]


def test_native_energy_profile_rejects_int64_overflow(client, miner_token):
    """#2820: a scaled eur_per_kwh above int64 must 400, not 500 on insert."""
    _register_gpu(client, miner_token)
    resp = client.post(
        "/v1/market/native-energy/profile",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={"resource_id": RESOURCE, "tbp_watts": 165, "eur_per_kwh_scaled": 10_000_000_000_000_000_000},
    )
    assert resp.status_code == 400
    assert "int64" in resp.json()["detail"]
