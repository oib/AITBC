"""#5121: a parameter change whose EXECUTE seals after the wait must stamp.

The apply runs BEFORE the EXECUTE relay (#3249) — the change has already
landed when the chain wait begins. When the wait expires unconfirmed (25 s
service wait vs ~70 s blocks — the likely path, not a rare one),
``_revert_unconfirmed_execute`` writes the execution log row WITHOUT the
``parameter_automation`` apply evidence. The tx then seals, but the
reconcile's stamp gate (#3249: sealed EXECUTE proves a tx exists, not that
the change landed) finds no apply evidence and refuses to stamp — forever.
The proposal stays ``succeeded`` for good although the setting is applied
and the EXECUTE is on chain, and a retry applies the setting a second time
before the chain refuses "already executed".

Done when: a parameter change whose EXECUTE seals after the wait ends as
``executed``, with one apply.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from governance_service.domain.governance import Proposal, ProposalExecutionLog, ProposalStatus
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PROPOSER = "0x" + "55" * 20


class _Chain:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.txs: dict[str, Any] = {}
        self.submit_result: dict[str, Any] = {"transaction_hash": "0xexec", "block_height": None}
        self.sealed: dict[str, Any] | None = None

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        self.submitted.append(kwargs)
        return self.submit_result

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append({"signed_tx": signed_tx})
        return self.submit_result

    async def get_transaction(self, tx_hash, chain_id=None):
        record = self.txs.get(tx_hash)
        if callable(record):
            return record()
        return record

    async def get_block_height(self, chain_id=None):
        return 10**9

    async def get_sealed_governance_proposal(self, proposal_id, chain_id=None):
        return self.sealed

    async def get_block(self, height, chain_id=None):
        return {"timestamp": "2026-01-01T00:00:00"}

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": 42}


@asynccontextmanager
async def _svc(chain: _Chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM proposal_execution_log WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_5121%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5121%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id = ?", (PROPOSER,))
        con.commit()
    finally:
        con.close()


@pytest.fixture
def _exec_env(monkeypatch):
    from governance_service.config import settings

    monkeypatch.setattr(settings, "enable_onchain_submission", True)
    monkeypatch.setattr(settings, "proposer_private_key", "0x" + "11" * 32)
    monkeypatch.setattr(settings, "require_execution_timelock", False)
    # The wait must expire before the seal: 70 s blocks vs the service wait.
    monkeypatch.setattr(settings, "execute_confirm_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "execute_confirm_poll_seconds", 0.01)


async def _seed_parameter_proposal(svc: GovernanceService, proposal_id: str) -> None:
    await svc.create_proposal(
        {
            "proposal_id": proposal_id,
            "proposer_id": PROPOSER,
            "title": "t",
            "description": "d",
            "proposal_type": "parameter_change",
            "proposal_value": {"target_service": "market", "parameter_name": "p", "new_value": 1},
        }
    )
    await svc.session.execute(
        update(Proposal)
        .where(Proposal.proposal_id == proposal_id)
        .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
    )
    await svc.session.commit()


async def _log_rows(proposal_id: str) -> list[ProposalExecutionLog]:
    async with get_session() as session:
        from sqlalchemy import select

        return list(
            (
                await session.execute(select(ProposalExecutionLog).where(ProposalExecutionLog.proposal_id == proposal_id))
            ).scalars()
        )


def _expire_reconcile_caches() -> None:
    """The #2877 negative/failure probe caches were warm from the execute
    pass itself — in production they age out in seconds-to-minutes; here we
    simulate that passage directly rather than sleeping."""
    GovernanceService._reconcile_neg_cache.clear()
    GovernanceService._reconcile_fail_cache.clear()


@pytest.mark.asyncio
async def test_late_sealed_parameter_execute_stamps_executed(_exec_env, monkeypatch):
    """ATTACK (done-when): wait expires unsealed, the tx seals later, the
    reconcile must stamp EXECUTED — one apply, no retry needed."""
    chain = _Chain()
    # The tx is pending through the whole service wait…
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "state": "pending"}
    chain.sealed = {"executed": False, "execution_payload": {"parameter_name": "p", "new_value": 1}}
    apply_mock = AsyncMock(return_value={"applied": True, "target_service": "market", "result": {}})
    async with _svc(chain) as svc:
        await _seed_parameter_proposal(svc, "prop_5121_late")
        chain.submitted.clear()
        monkeypatch.setattr(svc, "_apply_parameter_change", apply_mock)
        proposal = await svc.execute_proposal("prop_5121_late")
        assert proposal is not None
        assert proposal.status == "succeeded", "unsealed within the wait: honestly still succeeded here"

    # …and the EXECUTE then seals on chain.
    chain.sealed = {"executed": True, "execute_tx_hash": "0xexec", "execute_block_height": 100}
    _expire_reconcile_caches()

    # A later read runs the reconcile probe: the sealed EXECUTE plus the
    # apply evidence must stamp the row.
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal("prop_5121_late")
        assert proposal is not None
        assert proposal.status == "executed", f"late seal not stamped: {proposal.status}"
    assert apply_mock.await_count == 1, "exactly one apply — the stamp must not need a retry"


@pytest.mark.asyncio
async def test_reverted_execute_log_keeps_apply_evidence(_exec_env, monkeypatch):
    """ATTACK mechanism pin: the revert-path log row must carry the
    parameter_automation result exactly like the success path does."""
    chain = _Chain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "state": "pending"}
    chain.sealed = {"executed": False, "execution_payload": {"parameter_name": "p", "new_value": 1}}
    async with _svc(chain) as svc:
        await _seed_parameter_proposal(svc, "prop_5121_log")
        chain.submitted.clear()
        monkeypatch.setattr(
            svc,
            "_apply_parameter_change",
            AsyncMock(return_value={"applied": True, "target_service": "market", "result": {}}),
        )
        await svc.execute_proposal("prop_5121_log")

    rows = await _log_rows("prop_5121_log")
    automation = [(r.result or {}).get("parameter_automation") for r in rows]
    assert any(isinstance(a, dict) and a.get("applied") for a in automation), (
        f"no execution log row records the apply evidence: {automation}"
    )


@pytest.mark.asyncio
async def test_unstamped_when_apply_evidence_absent(_exec_env):
    """CONTROL — the #3249 gate stands: a sealed EXECUTE with NO apply
    evidence anywhere must still refuse the stamp."""
    chain = _Chain()
    chain.sealed = {"executed": True, "execute_tx_hash": "0xexec", "execute_block_height": 100}
    async with _svc(chain) as svc:
        await _seed_parameter_proposal(svc, "prop_5121_noevidence")

    async with _svc(chain) as svc:
        proposal = await svc.get_proposal("prop_5121_noevidence")
        assert proposal is not None
        assert proposal.status == "succeeded", "the stamp gate must hold without apply evidence"


@pytest.mark.asyncio
async def test_general_proposal_late_seal_still_stamps(_exec_env, monkeypatch):
    """CONTROL — the auditor's control row: a general proposal late seal
    stamped fine before (no apply gate) and must keep stamping."""
    chain = _Chain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "state": "pending"}
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _svc(chain) as svc:
        await svc.create_proposal(
            {
                "proposal_id": "prop_5121_general",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
            }
        )
        await svc.session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == "prop_5121_general")
            .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
        )
        await svc.session.commit()
        chain.submitted.clear()
        proposal = await svc.execute_proposal("prop_5121_general")
        assert proposal is not None and proposal.status == "succeeded"

    chain.sealed = {"executed": True, "execute_tx_hash": "0xexec", "execute_block_height": 100}
    _expire_reconcile_caches()
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal("prop_5121_general")
        assert proposal is not None
        assert proposal.status == "executed"
