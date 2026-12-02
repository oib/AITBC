"""#3135 REP-DERIVE-1: measurable provider subscores from ground-truth rows.

GET /v1/reputation/provider/{provider_key}/subscores derives five subscores
(success_rate, settlement_rate, exec_time, uptime, verified_hw) purely from
Job / JobPayment / Miner / GPURegistry rows — no star ratings, no trust_score
fold-in. These tests pin the formulas, the MIN_SAMPLES gate, the provider-key
resolution semantics (wallet address OR miner id, expanded over the G2
wallet binding) and the edge cases.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from aitbc.crypto.signature_recovery import canonical_address
from aitbc_shared import JobPayment
from fastapi.testclient import TestClient
from sqlmodel import Session

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.domain.miner_uptime_sample import MinerUptimeSample
from coordinator_api.contexts.market.domain.gpu_market import GPURegistry
from coordinator_api.contexts.reputation.services.reputation_derivation import (
    MIN_SAMPLES,
    ProviderSubscoreService,
    _exec_time,
    _miner_uptime_score,
    _uptime,
    _verified_hw,
)

pytestmark = pytest.mark.unit

BASE = "/v1/reputation"

WALLET = "0x" + "a1" * 20  # stored lowercase on job rows
WALLET_KEY = canonical_address(WALLET)  # EIP-55 spelling — proves case-insensitive match
OTHER_WALLET = "0x" + "b2" * 20
MINER = "prov-miner-1"
OTHER_MINER = "other-miner-1"
SMALL_MINER = "small-miner-1"
SMALL_WALLET = "0x" + "c3" * 20

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _job(
    job_id: str,
    *,
    state: str = "COMPLETED",
    miner: str | None = MINER,
    provider: str | None = WALLET,
    payload: dict | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
) -> Job:
    return Job(
        id=job_id,
        client_id="client1",
        state=state,
        payload=payload if payload is not None else {"type": "inference", "prompt": "x"},
        assigned_miner_id=miner,
        provider_address=provider,
        started_at=started_at,
        completed_at=completed_at,
    )


def _payment(payment_id: str, job_id: str, status: str) -> JobPayment:
    return JobPayment(id=payment_id, job_id=job_id, amount=Decimal("1"), status=status)


def _seed_provider(db_session: Session) -> None:
    """The main fixture provider: 18 matched jobs across every subscore."""
    now = datetime.now(UTC)
    db_session.add(
        Miner(
            id=MINER,
            capabilities={"wallet_address": WALLET},
            status="ONLINE",
            last_heartbeat=now,
        )
    )
    db_session.add(
        Miner(
            id=OTHER_MINER,
            capabilities={"wallet_address": OTHER_WALLET},
            status="ONLINE",
            last_heartbeat=now - timedelta(hours=2),
        )
    )
    db_session.add(GPURegistry(id="gpu-prov-1", miner_id=MINER, model="RTX-4090", resource_id="res-1"))
    db_session.add(GPURegistry(id="gpu-other-1", miner_id=OTHER_MINER, model="RTX-3090"))

    # j01-j07: completed inference, 100 s each, released payments.
    for i in range(1, 8):
        jid = f"j{i:02d}"
        job = _job(jid, started_at=T0, completed_at=T0 + timedelta(seconds=100))
        job.payment_id = f"pay-{jid}"
        db_session.add(job)
        db_session.add(_payment(f"pay-{jid}", jid, "released"))
    # j08-j09: completed, refunded payments.
    for i in (8, 9):
        jid = f"j{i:02d}"
        job = _job(jid, started_at=T0, completed_at=T0 + timedelta(seconds=100))
        job.payment_id = f"pay-{jid}"
        db_session.add(job)
        db_session.add(_payment(f"pay-{jid}", jid, "refunded"))
    # j10: completed gpu_compute rental — counts for success_rate, excluded
    # from exec_time (wall-clock is the purchased window).
    jid = "j10"
    job = _job(
        jid,
        payload={"type": "gpu_compute", "duration_seconds": 500},
        started_at=T0,
        completed_at=T0 + timedelta(seconds=500),
    )
    job.payment_id = "pay-j10"
    db_session.add(job)
    db_session.add(_payment("pay-j10", jid, "settlement_failed"))
    # j11: failed with a still-escrowed (non-terminal) payment.
    jid = "j11"
    job = _job(jid, state="FAILED")
    job.payment_id = "pay-j11"
    db_session.add(job)
    db_session.add(_payment("pay-j11", jid, "escrowed"))
    # j12: expired, never paid.
    db_session.add(_job("j12", state="EXPIRED", provider=None))
    # j13-j15: non-terminal but still provider-attributed — QUEUED/RUNNING match
    # via assigned_miner_id, CANCELED via provider_address (cancel clears the
    # miner assignment in the real flow). All excluded from success_rate.
    db_session.add(_job("j13", state="QUEUED"))
    db_session.add(_job("j14", state="RUNNING", started_at=T0))
    db_session.add(_job("j15", state="CANCELED", miner=None))
    # j16: completed but missing started_at — excluded from exec_time.
    db_session.add(_job("j16", started_at=None, completed_at=T0 + timedelta(seconds=5)))
    # j17: completed inference, 100 s, unpriced.
    db_session.add(_job("j17", started_at=T0, completed_at=T0 + timedelta(seconds=100), provider=None))
    # j18: OR-semantics edge — priced to our wallet but executed by another
    # miner id, and missing started_at.
    db_session.add(_job("j18", miner=OTHER_MINER, started_at=None, completed_at=T0))

    # Other provider's jobs — must never leak into our subscores.
    for i, (state, miner, provider) in enumerate(
        [
            ("COMPLETED", OTHER_MINER, OTHER_WALLET),
            ("FAILED", OTHER_MINER, OTHER_WALLET),
            ("COMPLETED", None, OTHER_WALLET),
        ],
        start=1,
    ):
        db_session.add(_job(f"o{i:02d}", state=state, miner=miner, provider=provider))

    # Small provider: exactly MIN_SAMPLES - 1 terminal jobs -> all event
    # subscores insufficient_data; uptime/verified_hw still report.
    db_session.add(
        Miner(
            id=SMALL_MINER,
            capabilities={"wallet_address": SMALL_WALLET},
            status="ONLINE",
            last_heartbeat=now,
        )
    )
    db_session.add(GPURegistry(id="gpu-small-1", miner_id=SMALL_MINER, model="RTX-3060"))
    for i in range(1, MIN_SAMPLES):
        jid = f"s{i:02d}"
        job = _job(jid, miner=SMALL_MINER, provider=SMALL_WALLET, started_at=T0, completed_at=T0 + timedelta(seconds=100))
        job.payment_id = f"pay-{jid}"
        db_session.add(job)
        db_session.add(_payment(f"pay-{jid}", jid, "released"))

    db_session.commit()


@pytest.fixture
def provider_data(db_session):
    _seed_provider(db_session)
    return db_session


def test_subscores_by_miner_id(client: TestClient, provider_data) -> None:
    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    body = response.json()

    assert body["provider_key"] == MINER
    assert body["provider_kind"] == "miner_id"
    assert body["resolved_miner_ids"] == [MINER]
    assert body["resolved_wallet_addresses"] == [WALLET.lower()]
    assert body["min_samples"] == MIN_SAMPLES
    assert body["jobs_evaluated"] == 18

    # success_rate: 13 completed / 15 terminal (QUEUED, RUNNING, CANCELED out).
    sr = body["success_rate"]
    assert sr["status"] == "ok"
    assert sr["samples"] == 15
    assert sr["score"] == pytest.approx(13 / 15 * 100, abs=0.01)
    assert sr["detail"]["completed"] == 13
    assert sr["detail"]["failed"] == 1
    assert sr["detail"]["expired"] == 1
    assert sr["detail"]["non_terminal_excluded"] == 3

    # settlement_rate: 7 released / 10 terminal payments; escrowed payment and
    # payment-less jobs excluded from both sides.
    st = body["settlement_rate"]
    assert st["status"] == "ok"
    assert st["samples"] == 10
    assert st["score"] == pytest.approx(70.0)
    assert st["detail"]["released"] == 7
    assert st["detail"]["refunded"] == 2
    assert st["detail"]["settlement_failed"] == 1
    assert st["detail"]["non_terminal_payments"] == 1
    assert st["detail"]["jobs_without_payment"] == 7

    # exec_time: 10 usable completed inference jobs at 100 s avg -> 80 band;
    # the gpu_compute rental and the two missing-started_at jobs are excluded.
    ex = body["exec_time"]
    assert ex["status"] == "ok"
    assert ex["samples"] == 10
    assert ex["score"] == pytest.approx(80.0)
    assert ex["detail"]["avg_duration_seconds"] == pytest.approx(100.0)
    assert ex["detail"]["rental_jobs_excluded"] == 1
    assert ex["detail"]["missing_timestamps"] == 2

    # uptime: ONLINE miner with a fresh heartbeat -> 100 (point-in-time).
    up = body["uptime"]
    assert up["status"] == "ok"
    assert up["samples"] == 1
    assert up["score"] == pytest.approx(100.0)
    assert up["detail"]["point_in_time"] is True

    # verified_hw: one resource-bound GPURegistry listing -> 100.
    vh = body["verified_hw"]
    assert vh["status"] == "ok"
    assert vh["samples"] == 1
    assert vh["score"] == pytest.approx(100.0)

    # Composite: weighted mean over all five ok subscores.
    expected = 0.40 * (13 / 15 * 100) + 0.25 * 70.0 + 0.20 * 80.0 + 0.10 * 100.0 + 0.05 * 100.0
    assert body["performance_score"] == pytest.approx(expected, abs=0.02)


def test_subscores_by_wallet_address_resolves_same_provider(client: TestClient, provider_data) -> None:
    """A wallet key expands over the G2 binding to the owning miner's jobs."""
    response = client.get(f"{BASE}/provider/{WALLET_KEY}/subscores")
    assert response.status_code == 200
    body = response.json()

    assert body["provider_kind"] == "wallet_address"
    assert body["resolved_miner_ids"] == [MINER]
    assert body["resolved_wallet_addresses"] == [WALLET.lower()]
    assert body["jobs_evaluated"] == 18
    assert body["success_rate"]["score"] == pytest.approx(13 / 15 * 100, abs=0.01)
    assert body["settlement_rate"]["score"] == pytest.approx(70.0)


def test_min_samples_boundary(client: TestClient, provider_data) -> None:
    """MIN_SAMPLES - 1 observations -> insufficient_data; the point-in-time
    subscores still report because a count cannot improve a snapshot."""
    response = client.get(f"{BASE}/provider/{SMALL_MINER}/subscores")
    assert response.status_code == 200
    body = response.json()

    for name in ("success_rate", "settlement_rate", "exec_time"):
        sub = body[name]
        assert sub["status"] == "insufficient_data", name
        assert sub["score"] is None, name
        assert sub["samples"] == MIN_SAMPLES - 1, name

    # uptime: miner exists and is ONLINE -> ok despite samples=1.
    assert body["uptime"]["status"] == "ok"
    assert body["uptime"]["score"] == pytest.approx(100.0)
    # verified_hw: unbound listing -> the weaker 60 tier.
    vh = body["verified_hw"]
    assert vh["status"] == "ok"
    assert vh["score"] == pytest.approx(60.0)
    assert vh["samples"] == 1

    # Composite renormalizes over the two ok subscores only:
    # (0.10*100 + 0.05*60) / 0.15
    assert body["performance_score"] == pytest.approx((0.10 * 100 + 0.05 * 60) / 0.15, abs=0.02)


def test_unknown_provider_key_is_all_insufficient(client: TestClient, provider_data) -> None:
    response = client.get(f"{BASE}/provider/no-such-provider/subscores")
    assert response.status_code == 200
    body = response.json()

    assert body["provider_kind"] == "unknown"
    assert body["jobs_evaluated"] == 0
    assert body["performance_score"] is None
    for name in ("success_rate", "settlement_rate", "exec_time", "uptime", "verified_hw"):
        sub = body[name]
        assert sub["status"] == "insufficient_data", name
        assert sub["score"] is None, name
        assert sub["samples"] == 0, name


def test_empty_database_all_insufficient(client: TestClient, db_session) -> None:
    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    body = response.json()
    assert body["provider_kind"] == "unknown"
    assert body["performance_score"] is None
    assert all(
        body[n]["status"] == "insufficient_data"
        for n in ("success_rate", "settlement_rate", "exec_time", "uptime", "verified_hw")
    )


def test_exec_time_bands() -> None:
    """Fixed documented bands on average wall-clock seconds."""

    def jobs_at(avg_seconds: float, n: int = MIN_SAMPLES) -> list[Job]:
        return [
            Job(
                id=f"t{i}",
                client_id="client1",
                state="COMPLETED",
                payload={"type": "inference"},
                started_at=T0,
                completed_at=T0 + timedelta(seconds=avg_seconds),
            )
            for i in range(n)
        ]

    assert _exec_time(jobs_at(30))["score"] == pytest.approx(100.0)  # <= 60 s
    assert _exec_time(jobs_at(200))["score"] == pytest.approx(80.0)  # <= 300 s
    assert _exec_time(jobs_at(700))["score"] == pytest.approx(60.0)  # <= 900 s (job TTL)
    assert _exec_time(jobs_at(1500))["score"] == pytest.approx(40.0)  # <= 1800 s
    assert _exec_time(jobs_at(3000))["score"] == pytest.approx(20.0)  # <= 3600 s (rental cap)
    assert _exec_time(jobs_at(5000))["score"] == pytest.approx(5.0)  # floor above bands
    assert _exec_time(jobs_at(30, n=MIN_SAMPLES - 1))["status"] == "insufficient_data"


def test_uptime_scoring_bands(db_session) -> None:
    now = datetime.now(UTC)

    def miner(status: str, age_seconds: float | None) -> Miner:
        m = Miner(id="m", status=status, last_heartbeat=now)
        if age_seconds is None:
            # last_heartbeat is non-nullable in the schema; bypass validation
            # to simulate a legacy row missing the column value.
            m.last_heartbeat = None  # type: ignore[assignment]
        else:
            m.last_heartbeat = now - timedelta(seconds=age_seconds)
        return m

    # ONLINE + heartbeat inside the dispatch-online bar -> 100.
    assert _miner_uptime_score(miner("ONLINE", 100), now)[0] == pytest.approx(100.0)
    assert _miner_uptime_score(miner("ONLINE", 500), now)[0] == pytest.approx(70.0)
    assert _miner_uptime_score(miner("ONLINE", 2000), now)[0] == pytest.approx(40.0)
    assert _miner_uptime_score(miner("ONLINE", 7200), now)[0] == pytest.approx(15.0)
    # Self-reported not-online floors low even with a fresh heartbeat.
    assert _miner_uptime_score(miner("OFFLINE", 10), now)[0] == pytest.approx(10.0)
    # Missing heartbeat on an ONLINE miner reads as stale.
    assert _miner_uptime_score(miner("ONLINE", None), now)[0] == pytest.approx(15.0)
    # No miners at all -> insufficient_data.
    assert _uptime(db_session, [], now)["status"] == "insufficient_data"
    # Best-of semantics: provider is reachable if any resolved miner is online.
    best = _uptime(db_session, [miner("OFFLINE", 10), miner("ONLINE", 100)], now)
    assert best["score"] == pytest.approx(100.0)
    assert best["samples"] == 2
    # No MinerUptimeSample rows -> the point-in-time basis is reported honestly.
    assert best["detail"]["point_in_time"] is True
    assert best["detail"]["accumulated_miners"] == 0
    assert best["detail"]["point_in_time_miners"] == 2
    assert best["detail"]["best_miner_basis"] == "point_in_time"
    assert best["detail"]["window_seconds"] == 86400


def _seed_uptime_samples(
    session: Session,
    miner_id: str,
    *,
    online: int,
    total: int,
    age: timedelta = timedelta(minutes=10),
) -> None:
    """Seed ``total`` MinerUptimeSample rows for ``miner_id`` inside the window.

    The first ``online`` rows are online, the rest offline; ``age`` backdates
    the whole block (use > 24 h to place it outside the derivation window).
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    for i in range(total):
        session.add(
            MinerUptimeSample(
                miner_id=miner_id,
                sampled_at=now - age - timedelta(minutes=i),
                online=i < online,
            )
        )
    session.commit()


def test_uptime_accumulated_samples_override_snapshot(client: TestClient, provider_data, db_session) -> None:
    """≥30 in-window samples → the measured online fraction, not the snapshot."""
    _seed_uptime_samples(db_session, MINER, online=21, total=30)

    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    up = response.json()["uptime"]

    # MINER is ONLINE with a fresh heartbeat (snapshot would score 100), but
    # the accumulated 21/30 = 70 % measured fraction is what gets reported.
    assert up["status"] == "ok"
    assert up["samples"] == 1
    assert up["score"] == pytest.approx(70.0)
    detail = up["detail"]
    assert detail["point_in_time"] is False
    assert detail["accumulated_miners"] == 1
    assert detail["point_in_time_miners"] == 0
    assert detail["best_miner_basis"] == "accumulated"
    assert detail["best_miner_id"] == MINER
    assert detail["window_seconds"] == 86400
    assert detail["min_window_samples"] == 30
    assert detail["best_miner_window_samples"] == 30
    assert detail["best_miner_window_online_samples"] == 21


def test_uptime_below_sample_gate_falls_back_to_snapshot(client: TestClient, provider_data, db_session) -> None:
    """29 in-window samples (< the 30-sample gate) → point-in-time still scores."""
    _seed_uptime_samples(db_session, MINER, online=0, total=29)

    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    up = response.json()["uptime"]

    # All-offline samples are below the gate and ignored: the miner is ONLINE
    # with a fresh heartbeat, so the snapshot scores 100.
    assert up["score"] == pytest.approx(100.0)
    assert up["detail"]["point_in_time"] is True
    assert up["detail"]["accumulated_miners"] == 0
    assert up["detail"]["point_in_time_miners"] == 1
    assert up["detail"]["best_miner_basis"] == "point_in_time"


def test_uptime_samples_outside_window_ignored(client: TestClient, provider_data, db_session) -> None:
    """Samples older than the trailing 24 h window do not count toward the gate."""
    _seed_uptime_samples(db_session, MINER, online=0, total=40, age=timedelta(hours=25))

    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    up = response.json()["uptime"]

    assert up["score"] == pytest.approx(100.0)
    assert up["detail"]["point_in_time"] is True
    assert up["detail"]["accumulated_miners"] == 0


def test_uptime_mixed_miners_best_of_across_bases(client: TestClient, provider_data, db_session) -> None:
    """Best-of semantics span both bases inside one provider cluster."""
    # A second miner sharing MINER's payout wallet joins the resolved cluster.
    db_session.add(
        Miner(
            id="cluster-mate-1",
            capabilities={"wallet_address": WALLET},
            status="ONLINE",
            last_heartbeat=datetime.now(UTC),
        )
    )
    _seed_uptime_samples(db_session, MINER, online=18, total=30)  # measured 60 %
    db_session.commit()

    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    body = response.json()
    up = body["uptime"]

    assert sorted(body["resolved_miner_ids"]) == sorted([MINER, "cluster-mate-1"])
    # cluster-mate's point-in-time 100 beats MINER's accumulated 60.
    assert up["score"] == pytest.approx(100.0)
    assert up["samples"] == 2
    detail = up["detail"]
    assert detail["point_in_time"] is False
    assert detail["accumulated_miners"] == 1
    assert detail["point_in_time_miners"] == 1
    assert detail["best_miner_basis"] == "point_in_time"
    assert detail["best_miner_id"] == "cluster-mate-1"


def test_uptime_accumulated_fraction_can_lose_to_snapshot(client: TestClient, provider_data, db_session) -> None:
    """The measured fraction is used as-is — it is not floored at the snapshot."""
    db_session.add(
        Miner(
            id="cluster-mate-2",
            capabilities={"wallet_address": WALLET},
            status="OFFLINE",
            last_heartbeat=datetime.now(UTC) - timedelta(hours=1),
        )
    )
    _seed_uptime_samples(db_session, MINER, online=27, total=30)  # measured 90 %
    db_session.commit()

    response = client.get(f"{BASE}/provider/{MINER}/subscores")
    assert response.status_code == 200
    up = response.json()["uptime"]

    # MINER's own snapshot would be 100, but the accumulated 90 % is the
    # reported score — and still beats the OFFLINE cluster-mate's 10.
    assert up["score"] == pytest.approx(90.0)
    detail = up["detail"]
    assert detail["point_in_time"] is False
    assert detail["accumulated_miners"] == 1
    assert detail["point_in_time_miners"] == 1
    assert detail["best_miner_basis"] == "accumulated"
    assert detail["best_miner_id"] == MINER


def test_verified_hw_tiers() -> None:
    assert _verified_hw([])["status"] == "insufficient_data"
    plain = GPURegistry(id="g1", miner_id="m", model="RTX-3060")
    assert _verified_hw([plain])["score"] == pytest.approx(60.0)
    bound = GPURegistry(id="g2", miner_id="m", model="RTX-4090", resource_id="res-1")
    assert _verified_hw([plain, bound])["score"] == pytest.approx(100.0)
    assert _verified_hw([plain, bound])["detail"]["resource_bound_listings"] == 1


def test_service_directly(db_session, provider_data) -> None:
    """The derivation service returns the same shape the route serializes."""
    result = ProviderSubscoreService(db_session).derive(MINER)
    assert result["provider_kind"] == "miner_id"
    assert set(result["subscores"]) == {
        "success_rate",
        "settlement_rate",
        "exec_time",
        "uptime",
        "verified_hw",
    }
    assert result["performance_score"] is not None
