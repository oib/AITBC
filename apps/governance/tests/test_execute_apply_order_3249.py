"""#3249 — EXECUTE must not be relayed before the parameter apply, and the
chain-reconcile stamp must not promote a parameter_change whose apply
never succeeded.

Pre-fix order was relay EXECUTE -> apply -> stamp: a failed apply reverted
the row to SUCCEEDED but the sealed tx let ``_stamp_executed_from_chain``
mark it EXECUTED on the next read — "executed" on chain and in the
explorer while the parameter never changed, retry impossible.

Pins:
- apply failure -> ValueError, ZERO chain submissions, row back to
  SUCCEEDED (retryable);
- apply success -> EXECUTE relayed, row EXECUTED;
- reconcile: sealed EXECUTE + no apply log -> NOT stamped; with a
  completed apply log -> stamped EXECUTED.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from eth_keys import keys

from governance_service.domain.governance import ProposalExecutionLog
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "44" * 32
ADDR = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x"))).public_key.to_checksum_address()


class _Chain:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.sealed: dict[str, Any] | None = None

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        self.submitted.append(kwargs)
        return {"transaction_hash": "0xexec", "block_height": 100}

    async def get_transaction(self, tx_hash, chain_id=None):
        # #4767: execute stamps EXECUTED only after the chain confirms the tx.
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 100}

    async def get_block_height(self, chain_id=None):
        return 10**9

    async def get_sealed_governance_proposal(self, proposal_id, chain_id=None):
        if callable(self.sealed):
            return self.sealed()
        return self.sealed

    async def get_block(self, height, chain_id=None):
        return {"timestamp": "2026-01-01T00:00:00"}

    async def get_voting_power(self, address, chain_id=None):
        from decimal import Decimal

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
            "DELETE FROM proposal_execution_log WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_3249%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_3249%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id = ?", (ADDR,))
        con.commit()
    finally:
        con.close()


@pytest.fixture
def _exec_env(monkeypatch):
    from governance_service.config import settings

    monkeypatch.setattr(settings, "enable_onchain_submission", True)
    monkeypatch.setattr(settings, "proposer_private_key", "0x" + "11" * 32)
    monkeypatch.setattr(settings, "require_execution_timelock", False)


async def _seed_succeeded_parameter_proposal(svc: GovernanceService, proposal_id: str) -> None:
    await svc.create_proposal(
        {
            "proposal_id": proposal_id,
            "proposer_id": ADDR,
            "title": "t",
            "description": "d",
            "proposal_type": "parameter_change",
            "proposal_value": {"target_service": "market", "parameter_name": "p", "new_value": 1},
        }
    )
    async with get_session() as session:
        from sqlalchemy import update

        from governance_service.domain.governance import Proposal, ProposalStatus

        await session.execute(
            update(Proposal)
            .where(Proposal.proposal_id == proposal_id)
            .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()


@pytest.mark.asyncio
async def test_failed_apply_relays_no_execute_and_stays_retryable(_exec_env, monkeypatch):
    chain = _Chain()
    async with _svc(chain) as svc:
        await _seed_succeeded_parameter_proposal(svc, "prop_3249_fail")
        chain.submitted.clear()  # drop the GOVERNANCE_PROPOSE relay from seeding
        monkeypatch.setattr(
            svc,
            "_apply_parameter_change",
            AsyncMock(return_value={"applied": False, "reason": "market unreachable"}),
        )
        with pytest.raises(ValueError, match="parameter apply failed"):
            await svc.execute_proposal("prop_3249_fail")

    assert chain.submitted == [], "EXECUTE must not be relayed when the apply failed"
    async with get_session() as session:
        from governance_service.domain.governance import Proposal

        row = await session.get(Proposal, "prop_3249_fail")
        assert row is not None
        assert row.status == "succeeded"


@pytest.mark.asyncio
async def test_successful_apply_relays_execute_then_executes(_exec_env, monkeypatch):
    chain = _Chain()
    async with _svc(chain) as svc:
        await _seed_succeeded_parameter_proposal(svc, "prop_3249_ok")
        chain.submitted.clear()

        # v13 binding: service-signed EXECUTE needs a sealed execution_payload.
        # post-#5120 the service canonicalizes the record at creation and the chain
        # seals exactly that canonical shape — the echo the v13/#5118 checks compare.
        # #5252: the sealed view is apply-truth now — truthfully dynamic:
        # executed=false until the EXECUTE actually seals-and-applies, true
        # after (the discriminator is the EXECUTE submission, never the
        # PROPOSE the seeding relays). The pre-fix static ``False`` here was
        # a shape the real chain could never produce for a successful
        # execution — the flag read bare tx-existence.
        def _sealed_answer() -> dict:
            applied = any(call.get("tx_type") == "GOVERNANCE_EXECUTE" for call in chain.submitted)
            return {
                "executed": applied,
                "execution_payload": {"parameter": "p", "value": 1},
                "execute_tx_hash": "0xexec" if applied else None,
                "execute_block_height": 100 if applied else None,
            }

        chain.sealed = _sealed_answer
        monkeypatch.setattr(
            svc,
            "_apply_parameter_change",
            AsyncMock(return_value={"applied": True, "target_service": "market", "result": {}}),
        )
        proposal = await svc.execute_proposal("prop_3249_ok")

    assert len(chain.submitted) == 1
    assert proposal is not None
    assert proposal.status == "executed"


@pytest.mark.asyncio
async def test_reconcile_refuses_parameter_change_without_apply_log(_exec_env):
    """Sealed EXECUTE on chain + no recorded apply -> NOT stamped EXECUTED."""
    chain = _Chain()
    chain.sealed = {"executed": True, "execute_tx_hash": "0xexec", "execute_block_height": 100}
    async with _svc(chain) as svc:
        await _seed_succeeded_parameter_proposal(svc, "prop_3249_recon")

    # Fresh service instance, as a later read would build it.
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal("prop_3249_recon")
        assert proposal is not None
        assert proposal.status == "succeeded"


@pytest.mark.asyncio
async def test_reconcile_stamps_parameter_change_with_apply_log(_exec_env):
    chain = _Chain()
    chain.sealed = {"executed": True, "execute_tx_hash": "0xexec", "execute_block_height": 100}
    async with _svc(chain) as svc:
        await _seed_succeeded_parameter_proposal(svc, "prop_3249_recon_ok")
        svc.session.add(
            ProposalExecutionLog(
                proposal_id="prop_3249_recon_ok",
                execution_step="start",
                status="completed",
                result={"parameter_automation": {"applied": True, "target_service": "market"}},
            )
        )
        await svc.session.commit()

    async with _svc(chain) as svc:
        proposal = await svc.get_proposal("prop_3249_recon_ok")
        assert proposal is not None
        assert proposal.status == "executed"
