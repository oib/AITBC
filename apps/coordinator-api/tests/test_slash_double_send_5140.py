"""#5140 pins — a block between the two confirmation reads must not double the slash.

Each confirmation pass reads the sealed transactions first and the mempool
second. If the block carrying the slash is stored between the two reads,
the first read is too early and the second too late: the tx is in neither,
the row returns to PENDING, and the same pass sends the same slash again —
the chain does not dedupe on ``pending_id``, so both burns apply and the
provider pays double.

Post-fix: before any resubmit the pass scans the sealed transactions once
more after the mempool shows nothing (the audit's own first direction).
A second effect-evidence race closed with it: the chain bond point-read
must postdate the scan that finds the tx — a read taken before the scan
can predate the sealing block and false-moot a burn that really happened.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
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
def slash_env_5140(monkeypatch):
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    from eth_account import Account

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


def _own_tx(row_id: str, tx_hash: str = "0xfirst") -> dict:
    return {
        "tx_hash": tx_hash,
        "type": "BOND_SLASH",
        "status": "confirmed",
        "block_height": 100,
        "payload": {"bond_id": "bond-test", "pending_id": row_id, "amount": int(Decimal("3") * UNITS_PER_AIT)},
    }


async def _submit_slash(db_session, posts: list, tx_hash: str = "0xfirst"):
    """Drive the immediate-path submit; every post lands in ``posts`` so the
    test can count sends."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        posts.append(json)
        return {"transaction_hash": tx_hash if len(posts) == 1 else "0xsecond"}

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {"transactions": [], "raw_window_truncated": False}
        return {}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.get_json.return_value = []
        client.post.side_effect = _post
        await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")
    return miner, job, bond


def _burned_chain_record(amount_ait: str = "7") -> dict:
    return {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal(amount_ait) * UNITS_PER_AIT),
        "status": "active",
        "slashed_tx_hash": "0xfirst",
    }


def _mempool_get(url, params=None, **_kw):
    if "/rpc/account/" in url:
        return {"nonce": 5}
    if "/mempool" in url:
        return {"transactions": [], "raw_window_truncated": False}
    return {}


@pytest.mark.asyncio
async def test_block_between_the_reads_never_sends_twice(db_session, slash_env_5140):
    """The audit's attack exactly: the scan finds nothing (too early), the
    mempool shows nothing (too late — the tx left it when the block was
    stored). Pre-fix the row returns to PENDING and the same pass sends the
    slash again: two posts, two burns. Post-fix the pass scans the sealed
    transactions once more after the empty mempool, finds the tx there, and
    confirms it — exactly one send ever."""
    posts: list = []
    await _submit_slash(db_session, posts)
    assert len(posts) == 1
    row = _rows(db_session)[0]

    # scan1 empty, scan2 carries the sealed tx — the block landed between
    # the scan and the mempool read.
    scan_pages = iter([[], [_own_tx(row.id)]])

    def _get_json(url, params=None, **_kw):
        return next(scan_pages, [])

    def _post(url, json=None, **_kw):
        posts.append(json)
        return {"transaction_hash": "0xsecond"}

    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: _burned_chain_record()):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _mempool_get
            client.get_json.side_effect = _get_json
            client.post.side_effect = _post
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert len(posts) == 1, f"the same slash sent again — the audit's double-burn: {len(posts)} posts"
    assert row.status == PendingBondSlashStatus.EXECUTED.value, f"sealed slash not confirmed: {row.status}"
    assert _bond(db_session).amount == Decimal("7"), "the confirmed burn never reached the bond book"


@pytest.mark.asyncio
async def test_scan1_hit_confirms_without_rescan(db_session, slash_env_5140):
    """Control: the block is stored before the first read — one scan
    suffices, no resubmit, no second scan needed."""
    posts: list = []
    await _submit_slash(db_session, posts)
    row = _rows(db_session)[0]

    scan_calls: list = []

    def _get_json(url, params=None, **_kw):
        scan_calls.append(1)
        return [_own_tx(row.id)]

    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: _burned_chain_record()):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _mempool_get
            client.get_json.side_effect = _get_json
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value
    assert len(posts) == 1, "a confirmed slash must never resubmit"
    assert len(scan_calls) == 1, f"scan1 already found the tx — the extra scan is waste: {len(scan_calls)} scans"


@pytest.mark.asyncio
async def test_genuine_eviction_still_resubmits_once(db_session, slash_env_5140):
    """Control: the tx truly never landed — both scans empty, mempool empty.
    The bounded recovery resubmits exactly once. The rescue path survives."""
    posts: list = []
    await _submit_slash(db_session, posts)
    _rows(db_session)[0]

    def _post(url, json=None, **_kw):
        posts.append(json)
        return {"transaction_hash": "0xsecond"}

    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: _burned_chain_record("10")):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _mempool_get
            client.get_json.return_value = []
            client.post.side_effect = _post
            await BondSlashingService(db_session).execute_due_pending()

    assert len(posts) == 2, f"the eviction recovery must resubmit exactly once: {len(posts)} posts"


@pytest.mark.asyncio
async def test_mempool_alive_stays_executing_no_rescan_no_resubmit(db_session, slash_env_5140):
    """Control: the tx still sits in the mempool unsealed — the row waits;
    the extra scan is not even consulted."""
    posts: list = []
    await _submit_slash(db_session, posts)
    row = _rows(db_session)[0]

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {
                "transactions": [
                    {
                        "type": "BOND_SLASH",
                        "from": slash_env_5140.address,
                        "payload": {"bond_id": "bond-test", "pending_id": row.id},
                    }
                ],
                "raw_window_truncated": False,
            }
        return {}

    scan_calls: list = []

    def _get_json(url, params=None, **_kw):
        scan_calls.append(1)
        return []

    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: _burned_chain_record("10")):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _get
            client.get_json.side_effect = _get_json
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTING.value, f"mempool-alive row must wait: {row.status}"
    assert len(posts) == 1, "an in-flight slash must never resubmit"
    assert len(scan_calls) == 1, f"the rescan is only for the race window — mempool-alive skips it: {len(scan_calls)}"


@pytest.mark.asyncio
async def test_bond_read_postdates_the_scan_that_finds_the_tx(db_session, slash_env_5140):
    """The staleness half: the evidence read must happen AFTER the scan
    that finds the tx, or a block landing between the two reads makes the
    bond look unburned and a real slash ends moot. The ordering is the pin:
    first scan strictly before first bond read, and the row confirms."""
    posts: list = []
    await _submit_slash(db_session, posts)
    row = _rows(db_session)[0]

    order: list[str] = []

    def _get_json(url, params=None, **_kw):
        order.append("scan")
        return [_own_tx(row.id)]

    def _get_bond(self, bond_id):
        order.append("bond")
        return _burned_chain_record()

    with patch.object(BlockchainService, "get_bond", _get_bond):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _mempool_get
            client.get_json.side_effect = _get_json
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert "bond" in order and "scan" in order, f"expected both reads: {order}"
    assert order.index("scan") < order.index("bond"), (
        f"the bond read predates the scan — a block in between false-moots a real burn: {order}"
    )
    assert row.status == PendingBondSlashStatus.EXECUTED.value
