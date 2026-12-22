"""#5054 pins — coordinator submit nonce gap (slash + grant treasury).

The audit row: one failed submit leaves the slash/grant process nonce
counter ahead of the chain; the consumed-but-never-admitted nonce is a
permanent gap, so every later tx either sits in the mempool behind a gap
that never fills (recorded EXECUTED but never applies) or is refused
outright once the cache runs past the mempool lookahead window.

Two mechanical defects, pinned separately:

1. The cached counter never drops after a submit that produced no hash.
   Every hashless outcome — a definitive admission refusal, a transport
   failure, a 200 without a hash — means the allocated nonce possibly never
   entered the mempool; the next ``_get_nonce`` must re-read chain+mempool
   (which sees the tx when it WAS admitted) instead of marching forward
   past a phantom slot.

2. ``_is_nonce_refusal`` matches 'nonce slot' and 'invalid nonce' — but the
   node's actual nonce-refusal texts at admission are 'nonce slot (...)
   already occupied', 'stale nonce for sender', and 'nonce too far ahead
   for sender' (``_check_admission_account`` in the node's transactions
   RPC). 'invalid nonce' appears nowhere in the node's texts. The two live
   texts never trigger the reset+retry, so cross-worker drift is terminal.

Plus the slash-side amplifier: a 200-without-hash submit result is
recorded EXECUTED with tx hash 'unknown' — terminally wrong, since the
chain-truth reclaim only scans EXECUTING rows. The grant side already
treats the same shape as ambiguous; the slash side must too.

Each pin is verified honest (fails pre-fix) by stash-revert.
"""

from __future__ import annotations

import os
from decimal import Decimal
from unittest.mock import patch

import pytest
from eth_account import Account

from aitbc.exceptions import NetworkError
from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService, SlashingCondition
from coordinator_api.contexts.market.domain.provider_bond import ProviderBond, ProviderBondStatus

# Job/Miner imported for table registration
from coordinator_api.contexts.infrastructure.domain import Job, Miner  # noqa: F401
from coordinator_api.contexts.governance.services import grant_payout as grant_payout_module
from coordinator_api.contexts.governance.services.grant_payout import (
    GrantPayoutAmbiguousSubmit,
    GrantPayoutError,
    GrantPayoutService,
)


# --- helpers inlined from test_bond_slashing.py (cross-module imports do not
# resolve under the coordinator-api pytest rootdir) ----------------------------

from datetime import UTC, datetime  # noqa: E402

from aitbc_shared import JobPayment  # noqa: E402
from sqlmodel import select as _sa_select  # noqa: E402

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService  # noqa: E402
from coordinator_api.contexts.infrastructure.services.jobs import JobService  # noqa: E402
from coordinator_api.contexts.infrastructure.services.miners import MinerService  # noqa: E402
from coordinator_api.contexts.payments.provider_binding import miner_wallet_address  # noqa: E402
from coordinator_api.schemas import JobCreate, MinerRegister  # noqa: E402

PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"
UNITS_PER_AIT = 36_000_000


@pytest.fixture(autouse=True)
def _chain_bond_listing(db_session, monkeypatch):
    """#1926 mirror, same as test_bond_slashing: the local projection stands
    in for chain truth so slash eligibility re-verification passes."""

    def fake_list(self, provider_address: str) -> dict:
        provider_ids = {m.id for m in db_session.exec(_sa_select(Miner)).all() if miner_wallet_address(m) == provider_address}
        entries = [
            {
                "bond_id": bond.bond_id,
                "amount": int((bond.amount or Decimal("0")) * UNITS_PER_AIT),
                "status": "active",
                "locked_until": None,
            }
            for bond in db_session.exec(_sa_select(ProviderBond)).all()
            if bond.provider_id in provider_ids
            and bond.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}
        ]
        return {"success": True, "provider": provider_address, "bonds": entries}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


def _miner(db_session, miner_id: str = "miner1", wallet: str = PROVIDER_WALLET) -> Miner:
    payload = MinerRegister(capabilities={}, concurrency=1, region=None, wallet_address=wallet)
    return MinerService(db_session).register(miner_id, payload)


def _bonded_job(db_session, *, bond_required: bool = True, state: str = "FAILED") -> Job:
    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        constraints={"bond_required": bond_required, "min_bond_amount": "5"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("5"),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data={},
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.payment_id = payment.id
    job.state = state
    if state in {"FAILED", "COMPLETED", "RUNNING"}:
        job.completed_at = datetime.now(UTC)
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job


def _provider_bond(db_session, provider_id: str, amount: str = "10", bond_id: str = "bond-test") -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        bond_id=bond_id,
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        required_amount=Decimal("5"),
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


@pytest.fixture
def slash_env_5054(monkeypatch):
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    return account


@pytest.fixture
def grant_env_5054(monkeypatch):
    account = Account.create()
    monkeypatch.setenv("GRANT_TREASURY_ADDRESS", account.address)
    monkeypatch.setenv("GRANT_TREASURY_PRIVATE_KEY", account.key.hex())
    monkeypatch.setattr(grant_payout_module, "_payout_nonce", None)
    return account


def _rows(db_session):
    from coordinator_api.contexts.market.domain.pending_bond_slash import PendingBondSlash

    return list(db_session.exec(_sa_select(PendingBondSlash)).all())


def _chain_get(signer, submitted_nonces, account_nonce=5):
    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": account_nonce}
        if "/mempool" in url:
            return {
                "transactions": [{"from": signer, "nonce": n} for n in submitted_nonces],
                "raw_window_truncated": False,
            }
        return {}

    return _get


_miner_seq = 0


def _slashing_job(db_session, miner=None, bond_id="bond-test"):
    """One bonded job for a DISTINCT miner — two bonds on one provider make
    every slash ambiguous ('must name bond_id') and nothing ever submits."""
    global _miner_seq
    if miner is None:
        _miner_seq += 1
        miner = _miner(db_session, miner_id=f"miner-5054-{_miner_seq}", wallet=f"0x{_miner_seq:040x}")
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id, amount="10", bond_id=bond_id)
    return job


# ---------------------------------------------------------------------------
# Slash side
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slash_failed_submit_drops_cached_nonce(db_session, slash_env_5054, monkeypatch):
    """The audit scenario exactly: a definitive non-nonce refusal consumes
    the cached nonce without entering the mempool. The NEXT slash must
    re-read chain+mempool and sign the SAME chain nonce — pre-fix the cache
    marches to +1 and the gap never fills."""
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    job1 = _slashing_job(db_session, bond_id="bond-a")
    job2 = _slashing_job(db_session, bond_id="bond-b")

    mempool_nonces: list[int] = []
    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            # definitive admission refusal — never enters the mempool
            raise NetworkError(
                "POST request failed: 400 Failed to submit transaction: insufficient balance for sender on chain"
            )
        mempool_nonces.append(json["nonce"])
        return {"transaction_hash": f"0xslash{json['nonce']}"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, mempool_nonces)
        client.post.side_effect = _post
        r1 = await BondSlashingService(db_session).slash(job1, SlashingCondition.BAD_RESULT, "bad")
        assert r1["slashed"] is False  # the refusal itself
        r2 = await BondSlashingService(db_session).slash(job2, SlashingCondition.BAD_RESULT, "bad")

    # #5045: a successful submit reports in-flight, not slashed — the nonce
    # sequence is the pin here.
    assert r2["slashed"] is False
    assert "submitted" in r2["reason"]
    # the failed first submit consumed no chain slot — the retry must reuse 5
    assert posts == [5, 5], f"nonce gap opened: {posts}"


@pytest.mark.asyncio
async def test_slash_stale_nonce_refusal_triggers_retry(db_session, slash_env_5054, monkeypatch):
    """The node's real 'stale nonce for sender' refusal must drop the cache
    and re-read — pre-fix it does not match _is_nonce_refusal at all."""
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    job = _slashing_job(db_session)

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            raise NetworkError(
                f"POST request failed: 400 Failed to submit transaction: "
                f"stale nonce for sender '{signer}' on chain 'aitbc': account is at 5, got {json['nonce']}"
            )
        return {"transaction_hash": "0xretried"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    # #5045: success after the retry is an in-flight submit — the retry
    # itself (two posts) and the recorded hash are the pin.
    assert result["slashed"] is False, f"stale-nonce refusal never retried: {result}"
    assert "submitted" in result["reason"]
    rows = [r for r in _rows(db_session) if r.submitted_tx_hash == "0xretried"]
    assert len(rows) == 1
    assert len(posts) == 2


@pytest.mark.asyncio
async def test_slash_nonce_too_far_ahead_refusal_triggers_retry(db_session, slash_env_5054, monkeypatch):
    """The node's 'nonce too far ahead for sender' refusal — the lookahead
    window guard — must also reset+retry."""
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    job = _slashing_job(db_session)

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            raise NetworkError(
                f"POST request failed: 400 Failed to submit transaction: "
                f"nonce too far ahead for sender '{signer}' on chain 'aitbc': "
                f"account nonce 5 + lookahead 16, got {json['nonce']}"
            )
        return {"transaction_hash": "0xretried"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False, f"too-far-ahead refusal never retried: {result}"
    assert "submitted" in result["reason"]
    assert len(posts) == 2


@pytest.mark.asyncio
async def test_slash_hashless_result_left_for_reclaim_not_executed(db_session, slash_env_5054, monkeypatch):
    """A 200 without a transaction hash is post-send ambiguity (the grant
    side's own doctrine): the tx may be admitted. Pre-fix the row is
    recorded EXECUTED with tx hash 'unknown' — terminal, never reconciled.
    Post-fix it stays EXECUTING for the chain-truth reclaim, and the cache
    drops so the next submit re-reads."""
    from sqlmodel import select as sa_select

    from coordinator_api.contexts.market.domain.pending_bond_slash import PendingBondSlash

    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    job = _slashing_job(db_session)

    def _post(url, json=None, **_kw):
        return {"success": True}  # 200, but no transaction_hash

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False, f"hashless submit recorded as executed: {result}"
    rows = db_session.exec(sa_select(PendingBondSlash)).all()
    assert len(rows) == 1
    assert rows[0].status == "executing", f"row must stay executing for the chain-truth reclaim, got {rows[0].status}"
    assert rows[0].submitted_tx_hash in (None, ""), "no hash was ever observed — none may be recorded"


# ---------------------------------------------------------------------------
# Grant treasury side
# ---------------------------------------------------------------------------


def _grant_service():
    return GrantPayoutService()


@pytest.mark.asyncio
async def test_grant_failed_submit_drops_cached_nonce(grant_env_5054, monkeypatch):
    signer = os.environ["GRANT_TREASURY_ADDRESS"]
    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            raise NetworkError("POST request failed: 400 Failed to submit transaction: insufficient balance")
        return {"transaction_hash": f"0xgrant{json['nonce']}"}

    with patch("coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        svc = _grant_service()
        with pytest.raises(GrantPayoutError):
            await svc.submit_transfer(to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1")
        tx_hash = await svc.submit_transfer(
            to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1"
        )

    assert tx_hash == "0xgrant5"
    assert posts == [5, 5], f"nonce gap opened: {posts}"


@pytest.mark.asyncio
async def test_grant_hashless_submit_drops_cached_nonce(grant_env_5054, monkeypatch):
    """A 200 without a hash raises AmbiguousSubmit (unchanged) — but the
    cached nonce must drop so the re-read reconstructs truth. When the tx
    WAS admitted the mempool probe covers it; when it was not, the next
    submit must reuse the nonce rather than gap."""
    signer = os.environ["GRANT_TREASURY_ADDRESS"]
    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            return {"success": True}  # admitted? unknown — no hash either way
        return {"transaction_hash": f"0xgrant{json['nonce']}"}

    with patch("coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        svc = _grant_service()
        with pytest.raises(GrantPayoutAmbiguousSubmit):
            await svc.submit_transfer(to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1")
        tx_hash = await svc.submit_transfer(
            to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1"
        )

    assert posts == [5, 5], f"hashless submit left the cache ahead: {posts}"
    assert tx_hash == "0xgrant5"


@pytest.mark.asyncio
async def test_grant_stale_nonce_refusal_triggers_retry(grant_env_5054, monkeypatch):
    signer = os.environ["GRANT_TREASURY_ADDRESS"]
    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            raise NetworkError(
                f"POST request failed: 400 Failed to submit transaction: "
                f"stale nonce for sender '{signer}' on chain 'aitbc': account is at 5, got {json['nonce']}"
            )
        return {"transaction_hash": "0xretried"}

    with patch("coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        tx_hash = await _grant_service().submit_transfer(
            to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1"
        )

    assert tx_hash == "0xretried", "stale-nonce refusal never retried"
    assert len(posts) == 2


@pytest.mark.asyncio
async def test_grant_nonce_too_far_ahead_refusal_triggers_retry(grant_env_5054, monkeypatch):
    signer = os.environ["GRANT_TREASURY_ADDRESS"]
    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            raise NetworkError(
                f"POST request failed: 400 Failed to submit transaction: "
                f"nonce too far ahead for sender '{signer}' on chain 'aitbc': "
                f"account nonce 5 + lookahead 16, got {json['nonce']}"
            )
        return {"transaction_hash": "0xretried"}

    with patch("coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get(signer, [])
        client.post.side_effect = _post
        tx_hash = await _grant_service().submit_transfer(
            to_address="0x" + "ef" * 20, amount_ait=Decimal("1"), grant_id="g1", milestone_id="m1"
        )

    assert tx_hash == "0xretried", "too-far-ahead refusal never retried"
    assert len(posts) == 2
