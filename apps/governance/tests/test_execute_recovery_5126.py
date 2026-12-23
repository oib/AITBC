"""AUDIT-GOV-EXECUTING-STRANDED-1 (#5126): a hard stop mid-execute must not strand the row.

The #2874 claim flips SUCCEEDED -> EXECUTING before any side effect; only the
in-flight exception path reverts. A kill/crash/cancel never reaches it, and
close, execute and the expiry sweep all leave EXECUTING alone. Done-when:
after a hard stop during execute, the proposal reaches executed or succeeded
without a database edit.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, select
from sqlalchemy import update

from governance_service.config import settings
from governance_service.domain.governance import Proposal, ProposalExecutionLog, ProposalStatus
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PROPOSER = "0x" + "aa" * 20
NOW = datetime.now(UTC)
OLD_CLAIM = NOW - timedelta(hours=3)
YOUNG_CLAIM = NOW - timedelta(minutes=2)
HASH = "0x" + "cd" * 32

pytestmark = pytest.mark.asyncio


class _Chain:
    """Probe-answer stub: sealed view + per-hash transaction lookup."""

    def __init__(self, *, sealed=None, tx=None, raise_on_probe=False):
        self.sealed = sealed
        self.tx = tx
        self.raise_on_probe = raise_on_probe

    async def get_sealed_governance_proposal(self, proposal_id, chain_id=None):
        if self.raise_on_probe:
            raise ConnectionError("node unreachable")
        return self.sealed

    async def get_transaction(self, tx_hash, chain_id=None):
        if self.raise_on_probe:
            raise ConnectionError("node unreachable")
        return self.tx

    async def get_block(self, height, chain_id=None):
        return {"timestamp": "2026-01-01T00:00:00"}

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": 42}


async def _seed_executing(proposal_id: str, *, claimed_at, tx_hash=None) -> None:
    """A row exactly as a mid-execute crash leaves it: EXECUTING, tally done."""
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=_Chain())
        await svc.create_proposal(
            {
                "proposal_id": proposal_id,
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "proposal_value": {},
            }
        )
        await session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == proposal_id)
            .values(
                status=ProposalStatus.EXECUTING,
                voting_ends=datetime.now(UTC) - timedelta(hours=1),
                execution_claimed_at=claimed_at,
                execution_tx_hash=tx_hash,
            )
        )
        await session.commit()


async def _status(proposal_id: str) -> str:
    async with get_session() as session:
        row = (await session.execute(select(Proposal).where(col(Proposal.proposal_id) == proposal_id))).scalars().first()
        status = row.status
        return getattr(status, "value", status)


async def _recover(chain) -> dict[str, int]:
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=chain)
        return await svc.recover_stranded_executions()


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM proposal_execution_log WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_5126%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5126%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id = ?", (PROPOSER,))
        con.commit()
    finally:
        con.close()


# --- the audit's matrix: a hard stop mid-execute must resolve without a database edit ---


async def test_crash_before_relay_releases_to_succeeded():
    """The audit's core stuck case: stop before the relay, nothing anywhere.
    The row must come back to succeeded — a retry can then execute it."""
    await _seed_executing("prop_5126_norelay", claimed_at=OLD_CLAIM, tx_hash=None)
    stats = await _recover(_Chain(sealed=None))
    assert await _status("prop_5126_norelay") == "succeeded"
    assert stats["released"] == 1, stats


async def test_sealed_execute_is_stamped_not_released():
    """Stop after the relay: the chain sealed the EXECUTE — sealed truth wins,
    the row reaches executed through the existing reconcile machinery."""
    await _seed_executing("prop_5126_sealed", claimed_at=OLD_CLAIM, tx_hash=HASH)
    sealed = {"executed": True, "execute_tx_hash": HASH, "execute_block_height": 100}
    stats = await _recover(_Chain(sealed=sealed))
    assert await _status("prop_5126_sealed") == "executed"
    assert stats["stamped"] == 1, stats


async def test_pending_execute_is_never_rolled_back():
    """A relayed EXECUTE still sitting in the mempool may yet seal — the row
    stays executing no matter how old the claim is."""
    await _seed_executing("prop_5126_pending", claimed_at=OLD_CLAIM, tx_hash=HASH)
    stats = await _recover(_Chain(sealed=None, tx={"state": "pending"}))
    assert await _status("prop_5126_pending") == "executing"
    assert stats["pending"] == 1, stats
    assert stats["released"] == 0, stats


async def test_evicted_execute_releases_for_retry():
    """The hash is nowhere — neither sealed nor pooled — so the EXECUTE can
    never seal: keeping the claim would strand the row behind a dead tx."""
    await _seed_executing("prop_5126_evicted", claimed_at=OLD_CLAIM, tx_hash=HASH)
    stats = await _recover(_Chain(sealed=None, tx=None))
    assert await _status("prop_5126_evicted") == "succeeded"
    assert stats["released"] == 1, stats


async def test_young_claim_is_never_touched():
    """The limit is the crash-window guard: a recently claimed execution is
    still legitimately in flight and the sweep leaves it alone."""
    await _seed_executing("prop_5126_young", claimed_at=YOUNG_CLAIM, tx_hash=None)
    stats = await _recover(_Chain(sealed=None))
    assert await _status("prop_5126_young") == "executing"
    assert stats["scanned"] == 0, stats


async def test_null_claimed_at_backlog_heals():
    """Pre-fix stranded rows carry no claim time — the audit's live shape.
    They are immediately eligible; the probes gate the outcome."""
    await _seed_executing("prop_5126_legacy", claimed_at=None, tx_hash=None)
    stats = await _recover(_Chain(sealed=None))
    assert await _status("prop_5126_legacy") == "succeeded"
    assert stats["released"] == 1, stats


async def test_probe_failure_never_rolls_back():
    """Unknown is not dead: a sick node must never cause a release."""
    await _seed_executing("prop_5126_probefail", claimed_at=OLD_CLAIM, tx_hash=HASH)
    stats = await _recover(_Chain(raise_on_probe=True))
    assert await _status("prop_5126_probefail") == "executing"
    assert stats["released"] == 0, stats


async def test_released_row_records_a_recovery_log():
    """The release is auditable — an execution-log row names the recovery."""
    await _seed_executing("prop_5126_log", claimed_at=OLD_CLAIM, tx_hash=None)
    await _recover(_Chain(sealed=None))
    async with get_session() as session:
        rows = list(
            (
                await session.execute(
                    select(ProposalExecutionLog).where(col(ProposalExecutionLog.proposal_id) == "prop_5126_log")
                )
            ).scalars()
        )
    assert any(r.execution_step == "recovery" for r in rows), [r.execution_step for r in rows]


# --- the claim-time recording + relay-time hash persistence the recovery reads ---


async def test_execute_records_the_claim_time(monkeypatch):
    """The claim UPDATE writes execution_claimed_at — after a completed
    execute the timestamp is still on the row, proving it was written."""
    monkeypatch.setattr(settings, "enable_onchain_submission", False)
    monkeypatch.setattr(settings, "require_execution_timelock", False)
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=_Chain())
        await svc.create_proposal(
            {
                "proposal_id": "prop_5126_claimtime",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "proposal_value": {},
            }
        )
        await session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == "prop_5126_claimtime")
            .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
        await svc.execute_proposal("prop_5126_claimtime")
    async with get_session() as session:
        row = (
            (await session.execute(select(Proposal).where(col(Proposal.proposal_id) == "prop_5126_claimtime")))
            .scalars()
            .first()
        )
        assert row.execution_claimed_at is not None


async def test_cancel_mid_execute_leaves_the_hash_on_the_row(monkeypatch):
    """The relay-time persist, proven through the audit's own hard-stop shape:
    a cancel (BaseException — the exception path never runs) after the relay
    still leaves the hash readable for the recovery probe. Pre-fix the row
    only ever learned the hash at stamp or failure-rollback time."""
    monkeypatch.setattr(settings, "enable_onchain_submission", True)
    monkeypatch.setattr(settings, "proposer_private_key", "0x" + "11" * 32)
    monkeypatch.setattr(settings, "require_execution_timelock", False)
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=_Chain())
        await svc.create_proposal(
            {
                "proposal_id": "prop_5126_cancel",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "proposal_value": {},
            }
        )
        await session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == "prop_5126_cancel")
            .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()

        async def _fake_relay(*args, **kwargs):
            return HASH, 100

        async def _cancelled_confirm(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(svc, "_relay_execute_tx", _fake_relay)
        monkeypatch.setattr(svc, "_confirm_execute_seal", _cancelled_confirm)
        monkeypatch.setattr(svc, "_enforce_execution_timelock", AsyncMock())
        with pytest.raises(asyncio.CancelledError):
            await svc.execute_proposal("prop_5126_cancel")
    async with get_session() as session:
        row = (
            (await session.execute(select(Proposal).where(col(Proposal.proposal_id) == "prop_5126_cancel"))).scalars().first()
        )
        assert row.execution_tx_hash == HASH


async def test_ordinary_error_returns_to_succeeded_control(monkeypatch):
    """The audit's control row: an ordinary mid-execute error already reverts
    the claim through the exception path — before and after this fix."""
    monkeypatch.setattr(settings, "enable_onchain_submission", True)
    monkeypatch.setattr(settings, "proposer_private_key", "0x" + "11" * 32)
    monkeypatch.setattr(settings, "require_execution_timelock", False)
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=_Chain())
        await svc.create_proposal(
            {
                "proposal_id": "prop_5126_control",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "proposal_value": {},
            }
        )
        await session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == "prop_5126_control")
            .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
        monkeypatch.setattr(svc, "_enforce_execution_timelock", AsyncMock())

        async def _failing_relay(*args, **kwargs):
            raise ValueError("chain refused")

        monkeypatch.setattr(svc, "_relay_execute_tx", _failing_relay)
        with pytest.raises(ValueError):
            await svc.execute_proposal("prop_5126_control")
    assert await _status("prop_5126_control") == "succeeded"
