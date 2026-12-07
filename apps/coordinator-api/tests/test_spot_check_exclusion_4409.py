"""#4409 pins: spot-check shadow jobs must not be claimable by the original
provider's or the client's own miners (AUDIT-VAR-COORD-SPOT-CHECK-SHADOW-
CLAIMABLE-BY-ANY-MINER-1).

A shadow re-run exists to catch a dishonest original result, but a
mismatching shadow output becomes dispute evidence for auto-adjudicate
(refund + FRAUD slash). The schedule path stamps the conflicting
identities onto the shadow's constraints — the provider's assigned miner
id + payout wallet, the client's login id + wallet addresses — and the
claim gate refuses those miners.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.domain.user import Wallet
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.spot_check import SpotCheckService

PROVIDER_WALLET = "0x" + "aa" * 20
CLIENT_WALLET = "0x" + "bb" * 20
OTHER_WALLET = "0x" + "cc" * 20


def _original(session, **overrides) -> Job:
    fields = {
        "client_id": "client-1",
        "state": "COMPLETED",
        "payload": {"type": "inference", "prompt": "hello", "model": "llama3.2:3b"},
        "constraints": {"deterministic_decoding": True},
        "ttl_seconds": 900,
        "requested_at": datetime.now(UTC),
        "expires_at": datetime.now(UTC) + timedelta(seconds=900),
        "result": {"result": {"status": "completed", "output": "world"}},
        "assigned_miner_id": "miner-provider-1",
        "provider_address": PROVIDER_WALLET,
    }
    fields.update(overrides)
    job = Job(**fields)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _miner(miner_id: str, wallet: str | None = None) -> Miner:
    capabilities = {"wallet_address": wallet} if wallet else {}
    return Miner(id=miner_id, capabilities=capabilities)


def test_shadow_constraints_carry_exclusions(db_session):
    db_session.add(Wallet(user_id="client-1", address=CLIENT_WALLET))
    db_session.commit()
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    assert shadow is not None
    constraints = shadow.constraints
    assert constraints["spot_check_exclude_miner_ids"] == ["client-1", "miner-provider-1"]
    assert constraints["spot_check_exclude_wallets"] == [PROVIDER_WALLET, CLIENT_WALLET]


def test_shadow_excludes_provider_miner_account(db_session):
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    svc = JobService(db_session)
    reason = svc._constraint_block_reason(shadow, _miner("miner-provider-1"))
    assert reason is not None and "spot-check" in reason


def test_shadow_excludes_client_miner_account(db_session):
    """The buyer running a miner under their own login cannot claim the
    shadow and force a mismatch."""
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    svc = JobService(db_session)
    reason = svc._constraint_block_reason(shadow, _miner("client-1"))
    assert reason is not None and "spot-check" in reason


def test_shadow_excludes_provider_payout_wallet(db_session):
    """A second miner account paying into the provider's wallet is still
    the provider — wallet binding, not just account id."""
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    svc = JobService(db_session)
    reason = svc._constraint_block_reason(shadow, _miner("miner-provider-2", PROVIDER_WALLET))
    assert reason is not None and "spot-check" in reason


def test_shadow_excludes_client_wallet(db_session):
    db_session.add(Wallet(user_id="client-1", address=CLIENT_WALLET))
    db_session.commit()
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    svc = JobService(db_session)
    reason = svc._constraint_block_reason(shadow, _miner("miner-buyer-2", CLIENT_WALLET))
    assert reason is not None and "spot-check" in reason


def test_shadow_allows_unrelated_miner(db_session):
    original = _original(db_session)
    shadow = SpotCheckService(db_session).schedule_if_eligible(original)
    svc = JobService(db_session)
    assert svc._constraint_block_reason(shadow, _miner("miner-independent", OTHER_WALLET)) is None
    # And a miner with no declared wallet and no excluded id is claimable too.
    assert svc._constraint_block_reason(shadow, _miner("miner-novalue")) is None


def test_non_shadow_job_unaffected(db_session):
    """The gate only binds spot-check shadows — ordinary jobs keep every
    miner eligible."""
    original = _original(db_session)
    svc = JobService(db_session)
    assert svc._constraint_block_reason(original, _miner("miner-provider-1")) is None
