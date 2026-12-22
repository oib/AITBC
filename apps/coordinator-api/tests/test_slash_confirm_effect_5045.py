"""#5045 pins — a slash must not be recorded EXECUTED before the chain effect.

Pre-fix the execution path marked the pending row EXECUTED and decremented
the off-chain bond purely on mempool acceptance (a returned tx hash). A tx
that is evicted, expires, seals apply-rejected, or strands behind a nonce
gap burns nothing — yet the row was terminal EXECUTED with the bond book
already reduced: the chain and the coordinator disagree about the bond
forever, and the violator keeps the difference.

Post-fix design: the submit only moves the row to EXECUTING with the hash
recorded; a sweeper confirmation pass scans the chain (the same pending_id
scan the crash reclaim uses) and only then — own tx sealed AND the chain
bond state showing the effect — decrements the bond and finishes EXECUTED.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from eth_account import Account
from sqlmodel import select as sa_select

from aitbc.exceptions import NetworkError  # noqa: F401
from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.market.domain.pending_bond_slash import PendingBondSlash, PendingBondSlashStatus
from coordinator_api.contexts.market.domain.provider_bond import ProviderBond, ProviderBondStatus  # noqa: F401
from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService, SlashingCondition

# Job/Miner imported for table registration
from coordinator_api.contexts.infrastructure.domain import Job, Miner  # noqa: F401
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.payments.provider_binding import miner_wallet_address
from coordinator_api.schemas import JobCreate, MinerRegister
from aitbc_shared import JobPayment
from datetime import UTC, datetime

PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"
UNITS_PER_AIT = 36_000_000
SLASH_MODULE = "coordinator_api.contexts.market.services.bond_slashing"


@pytest.fixture(autouse=True)
def _chain_bond_listing(db_session, monkeypatch):
    def fake_list(self, provider_address: str) -> dict:
        provider_ids = {m.id for m in db_session.exec(sa_select(Miner)).all() if miner_wallet_address(m) == provider_address}
        entries = [
            {
                "bond_id": bond.bond_id,
                "amount": int((bond.amount or Decimal("0")) * UNITS_PER_AIT),
                "status": "active",
                "locked_until": None,
            }
            for bond in db_session.exec(sa_select(ProviderBond)).all()
            if bond.provider_id in provider_ids
            and bond.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}
        ]
        return {"success": True, "provider": provider_address, "bonds": entries}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


@pytest.fixture
def slash_env_5045(monkeypatch):
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    return account


def _miner(db_session, miner_id: str = "miner1", wallet: str = PROVIDER_WALLET) -> Miner:
    payload = MinerRegister(capabilities={}, concurrency=1, region=None, wallet_address=wallet)
    return MinerService(db_session).register(miner_id, payload)


def _bonded_job(db_session, *, state: str = "FAILED") -> Job:
    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        constraints={"bond_required": True, "min_bond_amount": "5"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id, amount=Decimal("5"), currency="AITBC", payment_method="aitbc_token", status="escrowed", meta_data={}
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.payment_id = payment.id
    job.state = state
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


def _setup(db_session):
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")
    return miner, job, bond


def _rows(db_session):
    return db_session.exec(sa_select(PendingBondSlash)).all()


def _bond(db_session, bond_id="bond-test"):
    return db_session.exec(sa_select(ProviderBond).where(ProviderBond.bond_id == bond_id)).first()


def _chain_get_with_mempool(mempool_txs):
    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {"transactions": mempool_txs, "raw_window_truncated": False}
        return {}

    return _get


@pytest.mark.asyncio
async def test_unsealed_tx_never_marks_executed_or_decrements(db_session, slash_env_5045):
    """The audit's case exactly: the submit returns a hash but the tx never
    seals. Pre-fix: EXECUTED + bond decremented on mempool acceptance alone.
    Post-fix: the row stays executing, the bond keeps its full amount, and
    the confirmation pass — scan empty, mempool empty — returns the row to
    PENDING for a fresh submit, still without touching the bond."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        return {"transaction_hash": "0xneverseals"}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get_with_mempool([])
        client.get_json.return_value = []  # sealed scan: nothing
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False, f"mempool acceptance recorded as a slash: {result}"
    db_session.expire_all()
    assert _bond(db_session).amount == Decimal("10"), "bond decremented before any chain effect"

    # confirmation pass: scan + mempool both empty → back to PENDING, never EXECUTED
    monkeypatch_chain = {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal("10") * UNITS_PER_AIT),
        "status": "active",
    }
    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: monkeypatch_chain):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _chain_get_with_mempool([])
            client.get_json.return_value = []
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].status != PendingBondSlashStatus.EXECUTED.value, "unsealed tx recorded EXECUTED"
    assert _bond(db_session).amount == Decimal("10")


@pytest.mark.asyncio
async def test_sealed_with_effect_confirms_and_decrements(db_session, slash_env_5045):
    """The happy path post-fix: own tagged tx sealed AND the chain bond
    shows the burn — the confirmation pass decrements and finishes EXECUTED.
    The bond must NOT be decremented before that pass."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        return {"transaction_hash": "0xsealed"}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get_with_mempool([])
        client.get_json.return_value = []
        client.post.side_effect = _post
        await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    db_session.expire_all()
    assert _bond(db_session).amount == Decimal("10"), "bond decremented before chain confirmation"

    row = _rows(db_session)[0]
    own_tx = {
        "tx_hash": "0xsealed",
        "type": "BOND_SLASH",
        "status": "confirmed",
        "block_height": 100,
        "payload": {"bond_id": "bond-test", "pending_id": row.id, "amount": int(Decimal("3") * UNITS_PER_AIT)},
    }
    # the chain bond projection now shows the burn: 10 - 3 = 7
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal("7") * UNITS_PER_AIT),
        "status": "active",
        "slashed_tx_hash": "0xsealed",
    }
    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: chain_record):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _chain_get_with_mempool([])
            client.get_json.return_value = [own_tx]
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    rows = _rows(db_session)
    assert rows[0].status == PendingBondSlashStatus.EXECUTED.value, f"confirmed slash not executed: {rows[0].status}"
    assert rows[0].submitted_tx_hash == "0xsealed"
    assert _bond(db_session).amount == Decimal("7"), "the confirmed burn never reached the bond book"


@pytest.mark.asyncio
async def test_sealed_without_effect_returns_to_pending(db_session, slash_env_5045):
    """The sharpest case: the row's own tagged tx sealed but the apply
    REVERTED (status 'failed' with a block height — the shape
    tx_sealed_for_money exists for). The slash must NOT be recorded
    executed — the row goes back to PENDING for a fresh submit and the bond
    keeps its full amount."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        return {"transaction_hash": "0xsealednoop"}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get_with_mempool([])
        client.get_json.return_value = []
        client.post.side_effect = _post
        await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    row = _rows(db_session)[0]
    # The apply-reverted shape: sync_block_import stores apply-failed txs as
    # status 'failed' WITH a block height — sealed, but no value moved
    # (tx_sealed_for_money exists precisely for this). A scan that treated
    # sealing alone as the effect would match it; the money bar must not.
    own_tx = {
        "tx_hash": "0xsealednoop",
        "type": "BOND_SLASH",
        "status": "failed",
        "block_height": 100,
        "payload": {"bond_id": "bond-test", "pending_id": row.id, "amount": int(Decimal("3") * UNITS_PER_AIT)},
    }
    # chain shows the full amount — nothing burned
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal("10") * UNITS_PER_AIT),
        "status": "active",
    }
    # the resubmission also fails its post (unmocked) — what matters is the
    # audit property: the effectless tx is never confirmed into EXECUTED and
    # the bond never moves. The pass first returns the row to PENDING (the
    # scan's failed-status tx is no effect proof) and the same pass's due-row
    # runner resubmits it — the bounded retry cycle working as designed.
    posts: list[dict] = []

    def _post2(url, json=None, **_kw):
        posts.append(json)
        return {"transaction_hash": "0xretryattempt"}

    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: chain_record):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _chain_get_with_mempool([])
            client.get_json.return_value = [own_tx]
            client.post.side_effect = _post2
            counts = await BondSlashingService(db_session).execute_due_pending()

    assert counts["reconciled"] == 0, f"effectless tx reconciled as executed: {counts}"
    assert counts["retried"] >= 1, f"effectless tx never returned for retry: {counts}"
    db_session.expire_all()
    rows = _rows(db_session)
    assert rows[0].status != PendingBondSlashStatus.EXECUTED.value, f"sealed-effectless slash recorded as {rows[0].status}"
    assert _bond(db_session).amount == Decimal("10"), "bond decremented though the chain burned nothing"


@pytest.mark.asyncio
async def test_immediate_path_reports_submitted_not_slashed(db_session, slash_env_5045):
    """The execution contract: a successful submit answers 'submitted —
    confirming', never 'slashed'. callers already handle this shape (the
    ambiguous outcome predates it)."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        return {"transaction_hash": "0xinflight"}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get_with_mempool([])
        client.get_json.return_value = []
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert result.get("pending_id"), f"no pending identity surfaced: {result}"
    rows = _rows(db_session)
    assert rows[0].status == PendingBondSlashStatus.EXECUTING.value
    assert rows[0].submitted_tx_hash == "0xinflight"
