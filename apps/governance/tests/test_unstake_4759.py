"""Pin for #4759: ``POST /v1/governance/unstake`` and the stake→vote power path.

The S17 blocker was that the governance tally counts only service-recorded
stake-backed power (``calculate_voting_power``) and the service had a stake
route but no way to back out of a lock early. These pins cover the new
signed unstake route — same caller-signature + freshness gate as stake —
and the service semantics: ``is_active`` flips, ``voting_power`` recomputes
down, ``staked_tokens`` stays a lifetime counter (#3250), and a stake_id can
only reach the signer's own rows.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Annotated

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from governance_service.main import UnstakeRequest, app, get_governance_service, get_session_dep
from governance_service.services.governance_service import GovernanceService


def _sign(pk: keys.PrivateKey, payload: dict) -> str:
    return pk.sign_msg_hash(keccak(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())).to_hex()


class _Chain:
    """Reports a balance large enough to back every test stake (#2873)."""

    async def get_voting_power(self, address, chain_id=None):
        from decimal import Decimal

        from aitbc.utils.units import ait_to_units

        return Decimal(ait_to_units(Decimal("1000000")))

    async def get_block_height(self, chain_id=None):
        return 100


# One key per test keeps rows isolated in the shared test database.
_KEY_NAMES = [
    "stake_unstake",
    "unsigned",
    "wrong_signer",
    "scoped",
    "foreign",
    "empty",
    "lifetime",
]
KEYS = {name: keys.PrivateKey(bytes([i]) * 32) for i, name in enumerate(_KEY_NAMES, start=1)}
ADDRS = {name: pk.public_key.to_checksum_address() for name, pk in KEYS.items()}


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    marks = ",".join("?" for _ in ADDRS)
    con = sqlite3.connect(db)
    try:
        con.execute(f"DELETE FROM token_stakes WHERE staker_address IN ({marks})", list(ADDRS.values()))
        con.execute(f"DELETE FROM governance_tokens WHERE holder_address IN ({marks})", list(ADDRS.values()))
        con.commit()
    finally:
        con.close()


@pytest.fixture
def client() -> TestClient:
    async def _svc(session: Annotated[AsyncSession, Depends(get_session_dep)]):
        return GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]

    app.dependency_overrides[get_governance_service] = _svc
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_governance_service, None)


def _stake_body(staker: keys.PrivateKey, **over) -> dict:
    body = {
        "staker_address": staker.public_key.to_checksum_address(),
        "amount": 1000,
        "lock_period_days": 30,
        "timestamp": time.time(),
    }
    body.update(over)
    return body


def _signed_stake(staker: keys.PrivateKey, **over) -> dict:
    from governance_service.main import StakeRequest

    body = _stake_body(staker, **over)
    unsigned = {k: v for k, v in StakeRequest(**body).model_dump(mode="json").items() if k != "signature"}
    body["signature"] = _sign(staker, unsigned)
    return body


def _unstake_body(staker: keys.PrivateKey, **over) -> dict:
    body = {
        "staker_address": staker.public_key.to_checksum_address(),
        "stake_id": None,
        "timestamp": time.time(),
    }
    body.update(over)
    return body


def _signed_unstake(staker: keys.PrivateKey, **over) -> dict:
    body = _unstake_body(staker, **over)
    unsigned = {k: v for k, v in UnstakeRequest(**body).model_dump(mode="json").items() if k != "signature"}
    body["signature"] = _sign(staker, unsigned)
    return body


def test_stake_then_unstake_drops_voting_power(client: TestClient) -> None:
    """The S17 pin: stake lifts voting_power's backing; unstake removes it."""
    staker = KEYS["stake_unstake"]
    r = client.post("/v1/governance/stake", json=_signed_stake(staker))
    assert r.status_code == 200, r.text
    assert float(r.json()["voting_power"]) == pytest.approx(2000.0)

    power = client.get(f"/v1/governance/voting-power/{ADDRS['stake_unstake']}")
    assert float(power.json()["voting_power"]) == pytest.approx(2000.0)

    r = client.post("/v1/governance/unstake", json=_signed_unstake(staker))
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["unstaked"]) == 1
    assert float(data["unstaked"][0]["amount_staked"]) == pytest.approx(1000.0)
    assert float(data["voting_power"]) == pytest.approx(0.0)

    power = client.get(f"/v1/governance/voting-power/{ADDRS['stake_unstake']}")
    assert float(power.json()["voting_power"]) == pytest.approx(0.0)


def test_unstake_unsigned_refused(client: TestClient) -> None:
    r = client.post("/v1/governance/unstake", json=_unstake_body(KEYS["unsigned"]))
    assert r.status_code == 403


def test_unstake_wrong_signer_refused(client: TestClient) -> None:
    real = KEYS["wrong_signer"]
    forger = keys.PrivateKey(b"\xfe" * 32)
    body = _unstake_body(real)
    unsigned = {k: v for k, v in UnstakeRequest(**body).model_dump(mode="json").items() if k != "signature"}
    body["signature"] = _sign(forger, unsigned)
    r = client.post("/v1/governance/unstake", json=body)
    assert r.status_code == 403


def test_unstake_stake_id_scopes_to_one_row(client: TestClient) -> None:
    """Two active stakes: a stake_id unstake flips exactly one."""
    staker = KEYS["scoped"]
    first = client.post("/v1/governance/stake", json=_signed_stake(staker, amount=100)).json()
    second = client.post("/v1/governance/stake", json=_signed_stake(staker, amount=200)).json()
    assert first["stake_id"] != second["stake_id"]

    r = client.post("/v1/governance/unstake", json=_signed_unstake(staker, stake_id=first["stake_id"]))
    assert r.status_code == 200, r.text
    assert [s["stake_id"] for s in r.json()["unstaked"]] == [first["stake_id"]]
    # 200 AIT remains staked → power = 2 × 200.
    assert float(r.json()["voting_power"]) == pytest.approx(400.0)


def test_unstake_foreign_stake_id_refused(client: TestClient) -> None:
    """A stake_id belonging to another address is unreachable — the staker
    filter binds the unstake to the signer's own rows."""
    owner = KEYS["foreign"]
    other = keys.PrivateKey(b"\xfd" * 32)
    stake = client.post("/v1/governance/stake", json=_signed_stake(owner)).json()

    r = client.post("/v1/governance/unstake", json=_signed_unstake(other, stake_id=stake["stake_id"]))
    assert r.status_code == 400
    assert "no active stake" in r.json()["error"]

    # The owner's stake is untouched.
    power = client.get(f"/v1/governance/voting-power/{ADDRS['foreign']}")
    assert float(power.json()["voting_power"]) == pytest.approx(2000.0)


def test_unstake_without_active_stake_400(client: TestClient) -> None:
    r = client.post("/v1/governance/unstake", json=_signed_unstake(KEYS["empty"]))
    assert r.status_code == 400
    assert "no active stake" in r.json()["error"]


def test_unstake_does_not_touch_staked_tokens_lifetime(client: TestClient) -> None:
    """#3250: ``staked_tokens`` is a lifetime counter — unstake must not
    decrement it (active-power accounting reads ``token_stakes`` rows)."""
    import asyncio

    from sqlalchemy import select

    from governance_service.domain.governance import GovernanceToken
    from governance_service.storage import get_session

    staker = KEYS["lifetime"]
    addr = ADDRS["lifetime"]
    client.post("/v1/governance/stake", json=_signed_stake(staker))
    client.post("/v1/governance/unstake", json=_signed_unstake(staker))

    async def _recorded() -> float:
        async with get_session() as s:
            rec = (await s.execute(select(GovernanceToken).where(GovernanceToken.holder_address == addr))).scalars().first()
            return float(rec.staked_tokens) if rec else -1.0

    assert asyncio.run(_recorded()) == pytest.approx(1000.0)
