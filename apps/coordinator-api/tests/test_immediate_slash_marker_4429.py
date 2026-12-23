"""#4429 (AUDIT-SWE-BOND-SLASH-IMMEDIATE-AMBIGUOUS-UNRECORDED-1): the immediate
bond-slash path (``fraud``, ``BOND_SLASH_WINDOW_ENABLED=false``, 0s window)
recorded nothing before the chain submit — an ambiguous submit answer was
swallowed by ``except NetworkError`` and a re-run signed a SECOND slash the
chain applied (no per-violation dedup in ``_bond_slash_effect``).

The fix routes every immediate slash through the same durable
``pending_bond_slash`` marker the windowed executor uses: the row is written
and claimed to EXECUTING *before* the submit, carries the row id in the tx
payload, and ``_reclaim_stale_executing`` reconciles it from chain truth +
the mempool probe. These pins cover the marker's lifecycle on the immediate
path — ambiguous submit, re-run dedup, no suspension write, bounded retry,
and sweeper pickup after a crash between record and claim.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from aitbc_shared import JobPayment
from eth_account import Account
from sqlmodel import select

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    suspension_event_id,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    BondSlashingService,
    SlashingCondition,
)
from coordinator_api.schemas import JobCreate, MinerRegister

PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"
UNITS_PER_AIT = 36_000_000
SLASH_MODULE = "coordinator_api.contexts.market.services.bond_slashing"


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _chain_bond_listing(db_session, monkeypatch):
    """Mirror the local projection as chain truth for dispatch re-verifies."""

    def fake_list(self, provider_address: str) -> dict:
        provider_ids = {
            m.id
            for m in db_session.exec(select(Miner)).all()
            if str((m.capabilities or {}).get("wallet_address") or "") == provider_address
        }
        entries = [
            {
                "bond_id": bond.bond_id,
                "amount": int((bond.amount or Decimal("0")) * UNITS_PER_AIT),
                "status": "active",
                "locked_until": None,
            }
            for bond in db_session.exec(select(ProviderBond)).all()
            if bond.provider_id in provider_ids
            and bond.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}
        ]
        return {"success": True, "provider": provider_address, "bonds": entries}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


@pytest.fixture
def slash_env(monkeypatch):
    """Configured slashing with the appeal window DISABLED — every condition
    takes the immediate path this issue covers."""
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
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
        meta={"chain_provider": PROVIDER_WALLET},
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


def _pending_rows(db_session) -> list[PendingBondSlash]:
    return list(db_session.exec(select(PendingBondSlash)).all())


def _bonded_setup(db_session) -> tuple[Miner, Job, ProviderBond]:
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")
    return miner, job, bond


def _wire_nonce_get(mock_client) -> None:
    client = mock_client.return_value
    client.get.side_effect = lambda url, **kw: {"transactions": []} if "/mempool" in url else {"nonce": 0}


# ---------------------------------------------------------------------------
# The audit scenario: ambiguous immediate submit must leave a durable marker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fraud_ambiguous_submit_leaves_executing_marker(db_session, slash_env, monkeypatch):
    """#4429 core pin: FRAUD + post-send timeout → the marker row stays
    EXECUTING (never bounced to pending, never resubmitted), the tx payload
    carried the row's pending_id, and the stale-claim reclaim settles it from
    chain truth exactly like the windowed path."""
    from aitbc.exceptions import AmbiguousRequestError

    _, job, _ = _bonded_setup(db_session)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        _wire_nonce_get(mock_client)
        submitted: dict = {}

        def _post(url, json=None, **kw):
            submitted.update(json or {})
            raise AmbiguousRequestError("post-send timeout")

        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")

    assert result["slashed"] is False
    assert result["pending_id"]
    rows = _pending_rows(db_session)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == PendingBondSlashStatus.EXECUTING.value
    assert row.claimed_at is not None
    assert row.condition == SlashingCondition.FRAUD.value
    # Per-violation identity rides the payload so the reclaim's mempool probe
    # can tell THIS row's in-flight submit apart (#4207 machinery, #4429 scope).
    assert submitted["payload"]["pending_id"] == row.id

    # Reclaim after the stale window: chain shows the slash landed → EXECUTED,
    # never a second submit.
    row.claimed_at = _utcnow() - timedelta(seconds=3600)
    db_session.add(row)
    db_session.commit()
    chain_record = {
        "success": True,
        "bond_id": "bond-test",
        "provider": PROVIDER_WALLET,
        "amount": int(Decimal("5") * UNITS_PER_AIT),
        "status": "active",
        "slashed_tx_hash": "0xlanded",
    }
    monkeypatch.setattr(BlockchainService, "get_bond", lambda self, bond_id: chain_record)
    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client2:
        client2 = mock_client2.return_value
        # #4447: the reclaim proves the landing via this row's own sealed
        # BOND_SLASH (payload pending_id) — the tagged tx is that proof.
        client2.get_json.return_value = [
            {
                "tx_hash": "0xlanded",
                "type": "BOND_SLASH",
                "status": "confirmed",
                "block_height": 100,
                "payload": {"bond_id": "bond-test", "pending_id": row.id},
            }
        ]
        client2.get.return_value = {"transactions": []}
        counts = await BondSlashingService(db_session).execute_due_pending()
        client2.post.assert_not_called()
    assert counts["reconciled"] == 1
    row = _pending_rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value
    assert row.submitted_tx_hash == "0xlanded"


@pytest.mark.asyncio
async def test_fraud_rerun_while_executing_does_not_resubmit(db_session, slash_env):
    """#4429: the sweeper re-detects the same violation every pass — with the
    marker row open, a second slash() must NOT sign a second BOND_SLASH (the
    pre-fix double-slash: the chain applies both, no per-violation dedup)."""
    from aitbc.exceptions import AmbiguousRequestError

    _, job, _ = _bonded_setup(db_session)
    service = BondSlashingService(db_session)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        _wire_nonce_get(mock_client)
        client.post.side_effect = AmbiguousRequestError("post-send timeout")
        first = await service.slash(job, SlashingCondition.FRAUD, "fraud")
        assert first["slashed"] is False
        assert client.post.call_count == 1

        second = await service.slash(job, SlashingCondition.FRAUD, "fraud")
        assert second["slashed"] is False
        assert second["pending_id"] == first["pending_id"]
        # No second chain submit — the open EXECUTING row blocks re-entry.
        assert client.post.call_count == 1

    assert len(_pending_rows(db_session)) == 1


# ---------------------------------------------------------------------------
# Marker shape: pending_id in payload, no suspension write, bounded retry
# ---------------------------------------------------------------------------


async def _confirm_executing(db_session, client) -> dict[str, int]:
    """#5045: a submit only puts the slash in flight — EXECUTED plus the bond
    write arrive when the confirmation pass sees the tx sealed with effect.
    Drive that pass for every executing row by putting its own tagged
    BOND_SLASH, confirmed at a height, into the authority scan."""
    rows = [r for r in db_session.exec(select(PendingBondSlash)).all() if r.status == PendingBondSlashStatus.EXECUTING.value]
    assert rows, "no executing slash rows to confirm"
    client.get_json.return_value = [
        {
            "tx_hash": r.submitted_tx_hash,
            "type": "BOND_SLASH",
            "status": "confirmed",
            "block_height": 100,
            "payload": {"bond_id": r.bond_id, "pending_id": r.id, "amount": 1},
        }
        for r in rows
    ]
    # #5139: sealing alone no longer settles the row — the chain bond must
    # show the burn. Halve each row's pre-slash snapshot so the amount-drop
    # evidence arm fires for every executing row.
    halved = {r.bond_id: r.pre_slash_amount_units // 2 for r in rows}

    def _burned_bond(self, bond_id):
        return {
            "success": True,
            "bond_id": bond_id,
            "amount": halved.get(bond_id, 0),
            "status": "active",
        }

    with patch.object(BlockchainService, "get_bond", _burned_bond):
        return await BondSlashingService(db_session).execute_due_pending()


@pytest.mark.asyncio
async def test_immediate_marker_payload_and_no_suspension(db_session, slash_env):
    """A successful immediate slash leaves an EXECUTED marker whose id rode
    the tx payload — and writes NO eligibility suspension (the immediate path
    never froze it; only the windowed detector does)."""
    _, job, bond = _bonded_setup(db_session)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        _wire_nonce_get(mock_client)
        client.post.return_value = {"transaction_hash": "0xfraud"}
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")

        # #5045: success is an in-flight submit — EXECUTED arrives at chain
        # confirmation; the marker identity pinning is unchanged.
        assert result["slashed"] is False
        assert result["pending_id"]
        submitted = client.post.call_args.kwargs["json"]
        rows = _pending_rows(db_session)
        assert len(rows) == 1
        assert rows[0].id == result["pending_id"]
        assert rows[0].status == PendingBondSlashStatus.EXECUTING.value
        assert submitted["payload"]["pending_id"] == rows[0].id
        counts = await _confirm_executing(db_session, client)
        assert counts["reconciled"] == 1

    rows = _pending_rows(db_session)
    assert rows[0].status == PendingBondSlashStatus.EXECUTED.value
    db_session.refresh(bond)
    assert suspension_event_id(bond) is None
    assert (bond.meta or {}).get("suspended_by") != "bond-slash-window"


@pytest.mark.asyncio
async def test_kill_switch_definite_failure_retries_via_sweeper(db_session, slash_env):
    """A definite submit failure (NetworkError, not ambiguous) returns the
    marker to PENDING with last_error — the sweeper's execute_due_pending
    retries it bounded, instead of the failure being unrecorded."""
    from aitbc.exceptions import NetworkError

    _, job, _ = _bonded_setup(db_session)
    service = BondSlashingService(db_session)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        _wire_nonce_get(mock_client)
        client.post.side_effect = NetworkError("connection refused")
        result = await service.slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert result["pending_id"]
    row = _pending_rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.PENDING.value
    assert "connection refused" in row.last_error

    # The sweeper picks the due row up (window_ends_at == detection time) and
    # the retry submits the slash — #5045: EXECUTED arrives at confirmation.
    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client2:
        client2 = mock_client2.return_value
        _wire_nonce_get(mock_client2)
        client2.post.return_value = {"transaction_hash": "0xretry"}
        counts = await service.execute_due_pending()
        assert counts["submitted"] == 1
        row = _pending_rows(db_session)[0]
        assert row.status == PendingBondSlashStatus.EXECUTING.value
        assert row.submitted_tx_hash == "0xretry"
        counts = await _confirm_executing(db_session, client2)
    assert counts["reconciled"] == 1
    row = _pending_rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value
    assert row.submitted_tx_hash == "0xretry"


@pytest.mark.asyncio
async def test_crash_between_record_and_claim_self_heals(db_session, slash_env):
    """If the process dies after the marker commit but before the claim, the
    row sits PENDING with window_ends_at == now — the next sweeper pass
    executes it. No separate immediate-path bookkeeping needed."""
    _, job, bond = _bonded_setup(db_session)
    service = BondSlashingService(db_session)

    # Record only — simulate the crash by never calling _execute_pending_row.
    row, early = await service._record_immediate_pending(job, bond, SlashingCondition.FRAUD, "fraud")
    assert early is None
    assert row is not None
    assert row.status == PendingBondSlashStatus.PENDING.value
    assert row.window_ends_at <= _utcnow()

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        _wire_nonce_get(mock_client)
        client.post.return_value = {"transaction_hash": "0xhealed"}
        counts = await service.execute_due_pending()
        assert counts["submitted"] == 1  # #5045: in flight — confirm it
        counts = await _confirm_executing(db_session, client)
    assert counts["reconciled"] == 1
    row = _pending_rows(db_session)[0]
    assert row.status == PendingBondSlashStatus.EXECUTED.value
    assert row.submitted_tx_hash == "0xhealed"
