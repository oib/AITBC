"""#5139 pins — a sealed-confirmed BOND_SLASH is not itself the burn.

When the bond is unknown, released, or already used up at apply time,
``_bond_slash_effect`` returns a skip reason: the node takes fee+nonce and
seals the tx as ``confirmed`` with nothing burned. Pre-fix the confirmation
pass in ``_reclaim_stale_executing`` booked EXECUTED purely on its own
tagged tx being sealed-for-money — the chain bond point-read it already
made was never consulted — so a slash that burned nothing was written on
the bond book and the row was terminal: a penalty shown as carried out
when nothing was burned.

Post-fix: EXECUTED requires effect evidence on the chain bond
(``slashed_tx_hash`` matching, ``status == "slashed"``, or an amount drop
that a release cannot explain). A sealed-confirmed tx whose readable bond
shows no effect ends the row moot (CANCELLED) with the hash preserved as
evidence — never executed, no bond write. An unreadable bond keeps the
row executing: 'cannot tell' must not guess either way.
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
def slash_env_5139(monkeypatch):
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


def _chain_get_with_mempool(mempool_txs, positions=None):
    """positions: {tx_hash: (block_height, transaction_id)} — the harness's
    chain state for the #5193 ordering point-reads. Production releases and
    slashes always carry tx hashes, so a production-reachable harness must
    answer these reads."""
    positions = positions or {}

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {"transactions": mempool_txs, "raw_window_truncated": False}
        if "/rpc/transaction/" in url:
            tx_hash = url.rsplit("/rpc/transaction/", 1)[1].split("?")[0]
            pos = positions.get(tx_hash)
            if pos is None:
                return {}
            return {"tx_hash": tx_hash, "block_height": pos[0], "transaction_id": pos[1]}
        return {}

    return _get


async def _submit_slash(db_session, tx_hash: str = "0xsealednoop"):
    """Drive the immediate-path submit, leaving one EXECUTING row whose tx
    hash is ``tx_hash``."""
    miner, job, bond = _setup(db_session)

    def _post(url, json=None, **_kw):
        return {"transaction_hash": tx_hash}

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _chain_get_with_mempool([])
        client.get_json.return_value = []
        client.post.side_effect = _post
        await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")
    return miner, job, bond


def _own_tx(row_id: str, tx_hash: str = "0xsealednoop") -> dict:
    return {
        "tx_hash": tx_hash,
        "type": "BOND_SLASH",
        "status": "confirmed",
        "block_height": 100,
        "payload": {"bond_id": "bond-test", "pending_id": row_id, "amount": int(Decimal("3") * UNITS_PER_AIT)},
    }


async def _confirmation_pass(db_session, chain_record, own_txs, positions=None):
    with patch.object(BlockchainService, "get_bond", lambda self, bond_id: chain_record):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _chain_get_with_mempool([], positions)
            client.get_json.return_value = own_txs
            await BondSlashingService(db_session).execute_due_pending()


@pytest.mark.asyncio
async def test_sealed_confirmed_released_bond_ends_moot_not_executed(db_session, slash_env_5139):
    """The audit's tested case exactly: the row's own tagged tx seals
    'confirmed', but the chain bond is RELEASED with 0 — the apply skipped
    (nothing to slash), the release zeroed the amount, no burn ever
    happened. Pre-fix: EXECUTED with a 3 AIT write on the bond book.
    Post-fix: the row ends moot (CANCELLED), the hash is preserved as
    evidence, and the bond book never moves."""
    await _submit_slash(db_session)
    row = _rows(db_session)[0]
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": 0,
        "status": "released",
        "released_tx_hash": "0xrelease",
    }
    positions = {"0xsealednoop": (100, 500), "0xrelease": (99, 490)}
    await _confirmation_pass(db_session, chain_record, [_own_tx(row.id)], positions)

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status != PendingBondSlashStatus.EXECUTED.value, f"a slash that burned nothing recorded EXECUTED: {row.status}"
    assert row.status == PendingBondSlashStatus.CANCELLED.value, (
        f"a sealed-without-effect slash must end moot, got: {row.status}"
    )
    assert row.submitted_tx_hash == "0xsealednoop", "the effectless tx hash must survive as evidence"
    assert _bond(db_session).amount == Decimal("10"), "a burn that never happened written on the bond book"


@pytest.mark.asyncio
async def test_sealed_confirmed_unchanged_bond_ends_moot(db_session, slash_env_5139):
    """Second no-effect shape: the chain bond is still active with its full
    amount and no slash hash — the apply skipped without burning (the
    zero-clamp/inactive-at-apply family). No effect evidence anywhere:
    moot, not executed."""
    await _submit_slash(db_session)
    row = _rows(db_session)[0]
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal("10") * UNITS_PER_AIT),
        "status": "active",
    }
    await _confirmation_pass(db_session, chain_record, [_own_tx(row.id)])

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.CANCELLED.value, (
        f"a sealed-without-effect slash must end moot, got: {row.status}"
    )
    assert _bond(db_session).amount == Decimal("10"), "a burn that never happened written on the bond book"


@pytest.mark.asyncio
async def test_sealed_confirmed_with_effect_still_executes(db_session, slash_env_5139):
    """Control: own tagged tx sealed AND the chain bond shows the burn
    (amount 10 → 7 plus the slash hash) — the confirmation pass decrements
    and finishes EXECUTED exactly as before."""
    await _submit_slash(db_session, tx_hash="0xsealed")
    row = _rows(db_session)[0]
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": int(Decimal("7") * UNITS_PER_AIT),
        "status": "active",
        "slashed_tx_hash": "0xsealed",
    }
    await _confirmation_pass(db_session, chain_record, [_own_tx(row.id, "0xsealed")])

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value, f"confirmed slash not executed: {row.status}"
    assert _bond(db_session).amount == Decimal("7"), "the confirmed burn never reached the bond book"


@pytest.mark.asyncio
async def test_unreadable_bond_neither_executes_nor_moots(db_session, slash_env_5139):
    """Fail-safe control: the point-read fails outright — 'cannot tell'
    must not guess in either direction. The row stays EXECUTING for the
    next pass: a false moot loses a real penalty exactly as a false
    execution invents one."""
    await _submit_slash(db_session)
    row = _rows(db_session)[0]

    def _raise(self, bond_id):
        raise NetworkError("node unreachable")

    with patch.object(BlockchainService, "get_bond", _raise):
        with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
            client = mock_client.return_value
            client.get.side_effect = _chain_get_with_mempool([])
            client.get_json.return_value = [_own_tx(row.id)]
            await BondSlashingService(db_session).execute_due_pending()

    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTING.value, f"unreadable chain must keep the row executing: {row.status}"
    assert _bond(db_session).amount == Decimal("10")


@pytest.mark.asyncio
async def test_case1_sibling_zeroed_before_ours_ends_moot_5193(db_session, slash_env_5139):
    """#5193 integration — the audit's case 1 exactly: another slash used
    the bond up BEFORE ours applied. The bond record shows status slashed,
    amount 0 and the SIBLING's hash. Pre-fix the blanket slashed-status
    evidence booked our row EXECUTED although nothing of ours burned."""
    await _submit_slash(db_session)
    row = _rows(db_session)[0]
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": 0,
        "status": "slashed",
        "slashed_tx_hash": "0xsibling",
    }
    positions = {"0xsealednoop": (100, 500), "0xsibling": (99, 490)}
    await _confirmation_pass(db_session, chain_record, [_own_tx(row.id)], positions)
    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.CANCELLED.value, f"a slash that burned nothing recorded as: {row.status}"
    assert _bond(db_session).amount == Decimal("10"), "a burn that never happened written on the bond book"


@pytest.mark.asyncio
async def test_case2_overwritten_then_released_still_executes_5193(db_session, slash_env_5139):
    """#5193 integration — the audit's case 2 exactly: ours burned, a later
    slash overwrote the record, then the rest was released. The release
    sealing AFTER ours proves the bond was active at our apply — the row
    must execute, not end moot."""
    await _submit_slash(db_session)
    row = _rows(db_session)[0]
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "amount": 0,
        "status": "released",
        "slashed_tx_hash": "0xsibling",
        "released_tx_hash": "0xrelease",
    }
    positions = {"0xsealednoop": (100, 500), "0xsibling": (101, 510), "0xrelease": (102, 520)}
    await _confirmation_pass(db_session, chain_record, [_own_tx(row.id)], positions)
    db_session.expire_all()
    row = _rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value, f"a slash that truly burned recorded as: {row.status}"
