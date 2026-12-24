"""#4767 — EXECUTE is stamped only after the chain confirms it.

Pre-fix, ``execute_proposal`` stamped EXECUTED on mempool *admission*: the
submit response's ``tx_hash`` was enough. A GOVERNANCE_EXECUTE that the
chain later rejected (executor drift, payload mismatch, already-executed)
still read as executed in the service, the explorer, and every downstream
consumer — and a chain-side 4xx surfaced as an opaque 500.

Pins:
- confirmed tx -> EXECUTED with the *seal* block height;
- rejected tx -> ValueError carrying the chain's reason, row back to
  SUCCEEDED (retryable), never EXECUTED;
- still-pending past ``execute_confirm_timeout_seconds`` -> honest
  SUCCEEDED + ``execution_tx_hash`` recorded, reconcile stamps later;
- chain 4xx on submit -> caller-visible ValueError (route 400), not 500;
- service-signed PROPOSE seals a resolved ``execution_payload`` so a
  non-parameter_change proposal does not default into a rejected
  parameter change.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from governance_service.domain.governance import Proposal, ProposalStatus
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PROPOSER = "0x" + "44" * 20


class _Chain:
    """Stub chain: records submissions, serves scripted tx lookups."""

    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.txs: dict[str, Any] = {}
        self.submit_result: dict[str, Any] = {"transaction_hash": "0xexec", "block_height": None}
        self.submit_error: Exception | None = None
        self.sealed: dict[str, Any] | None = None

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        if self.submit_error is not None:
            raise self.submit_error
        self.submitted.append(kwargs)
        return self.submit_result

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        if self.submit_error is not None:
            raise self.submit_error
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
        if callable(self.sealed):
            return self.sealed()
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
            "DELETE FROM proposal_execution_log WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_4767%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_4767%'")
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


async def _seed_succeeded(svc: GovernanceService, proposal_id: str, proposal_type: str = "general") -> None:
    """Create then flip to SUCCEEDED — through ``svc.session`` so the same
    session's snapshot sees the write (a second session's commit is invisible
    to this session's open read transaction on sqlite)."""
    created = await svc.create_proposal(
        {
            "proposal_id": proposal_id,
            "proposer_id": PROPOSER,
            "title": "t",
            "description": "d",
            "proposal_type": proposal_type,
        }
    )
    await svc.session.execute(
        update(Proposal)
        .where(Proposal.proposal_id == proposal_id)
        .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
    )
    await svc.session.commit()
    await svc.session.refresh(created)


async def _row(proposal_id: str) -> Proposal | None:
    async with get_session() as session:
        return await session.get(Proposal, proposal_id)


@pytest.mark.asyncio
async def test_confirmed_execute_stamps_executed_with_seal_height(_exec_env):
    chain = _Chain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "status": "confirmed", "block_height": 555}

    # #5252: the sealed view is apply-truth now — and truthfully dynamic:
    # executed=false until the EXECUTE actually seals-and-applies, true
    # after. The static pre-fix mock (``executed: False`` throughout) was a
    # shape the real chain could never produce for a successful execution —
    # the flag read bare tx-existence, so a confirmed EXECUTE always read
    # true — and a static true would flip the entry-reconcile before the
    # execute even happened.
    def _sealed_answer() -> dict:
        applied = any(chain.submitted)
        return {
            "executed": applied,
            "execution_payload": {"action": "general"},
            "execute_tx_hash": "0xexec" if applied else None,
            "execute_block_height": 555 if applied else None,
        }

    chain.sealed = _sealed_answer
    async with _svc(chain) as svc:
        await _seed_succeeded(svc, "prop_4767_ok")
        chain.submitted.clear()
        proposal = await svc.execute_proposal("prop_4767_ok", executor_address="0xexecutor")

    assert proposal is not None
    assert proposal.status == "executed"
    assert proposal.execution_tx_hash == "0xexec"
    assert proposal.proposal_metadata["execution_block_height"] == 555


@pytest.mark.asyncio
async def test_rejected_execute_surfaces_reason_and_reverts(_exec_env):
    chain = _Chain()
    chain.txs["0xexec"] = {
        "tx_hash": "0xexec",
        "status": "rejected",
        "rejected_reason": "execution_payload does not match sealed proposal",
    }
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _svc(chain) as svc:
        await _seed_succeeded(svc, "prop_4767_rej")
        chain.submitted.clear()
        with pytest.raises(ValueError, match="rejected by chain") as excinfo:
            await svc.execute_proposal("prop_4767_rej", executor_address="0xexecutor")

    assert "does not match sealed proposal" in str(excinfo.value)
    row = await _row("prop_4767_rej")
    assert row is not None
    assert row.status == "succeeded"  # retryable — never a fabricated EXECUTED
    assert row.executed_at is None


@pytest.mark.asyncio
async def test_unconfirmed_execute_reverts_without_stamp(_exec_env, monkeypatch):
    from governance_service.config import settings

    monkeypatch.setattr(settings, "execute_confirm_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "execute_confirm_poll_seconds", 0.01)
    chain = _Chain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "state": "pending"}
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _svc(chain) as svc:
        await _seed_succeeded(svc, "prop_4767_pend")
        chain.submitted.clear()
        proposal = await svc.execute_proposal("prop_4767_pend", executor_address="0xexecutor")

    assert proposal is not None
    # Honest pending: SUCCEEDED + the in-flight hash, not EXECUTED.
    assert proposal.status == "succeeded"
    assert proposal.execution_tx_hash == "0xexec"
    assert proposal.executed_at is None


@pytest.mark.asyncio
async def test_chain_4xx_on_submit_is_caller_visible(_exec_env):
    chain = _Chain()
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _svc(chain) as svc:
        await _seed_succeeded(svc, "prop_4767_4xx")
        request = httpx.Request("POST", "http://chain.local/rpc/transaction")
        response = httpx.Response(
            400,
            json={"detail": "Failed to submit transaction: 0xabc is not an authorized executor"},
            request=request,
        )
        chain.submit_error = httpx.HTTPStatusError("400", request=request, response=response)
        chain.submitted.clear()
        with pytest.raises(ValueError, match="not an authorized executor") as excinfo:
            await svc.execute_proposal("prop_4767_4xx", executor_address="0xexecutor")

    assert "chain refused GOVERNANCE_EXECUTE" in str(excinfo.value)
    row = await _row("prop_4767_4xx")
    assert row is not None
    assert row.status == "succeeded"


@pytest.mark.asyncio
async def test_chain_5xx_passes_through_untranslated(_exec_env):
    chain = _Chain()
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _svc(chain) as svc:
        await _seed_succeeded(svc, "prop_4767_5xx")
        request = httpx.Request("POST", "http://chain.local/rpc/transaction")
        response = httpx.Response(503, request=request)
        chain.submit_error = httpx.HTTPStatusError("503", request=request, response=response)
        chain.submitted.clear()
        with pytest.raises(httpx.HTTPStatusError):
            await svc.execute_proposal("prop_4767_5xx", executor_address="0xexecutor")

    row = await _row("prop_4767_5xx")
    assert row is not None
    assert row.status == "succeeded"


@pytest.mark.asyncio
async def test_service_signed_propose_seals_resolved_execution_payload(_exec_env):
    """A general proposal must not seal a bare ``{}`` — the chain would read
    the missing action as parameter_change and reject EXECUTE for 'value'."""
    chain = _Chain()
    async with _svc(chain) as svc:
        await svc.create_proposal(
            {
                "proposal_id": "prop_4767_seal",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
            }
        )

    assert len(chain.submitted) == 1
    payload = chain.submitted[0]["payload"]
    assert payload["execution_payload"] == {"action": "general"}


@pytest.mark.asyncio
async def test_service_signed_propose_preserves_explicit_payload(_exec_env):
    chain = _Chain()
    async with _svc(chain) as svc:
        await svc.create_proposal(
            {
                "proposal_id": "prop_4767_seal2",
                "proposer_id": PROPOSER,
                "title": "t",
                "description": "d",
                "proposal_type": "parameter_change",
                "proposal_value": {"target_service": "market", "parameter_name": "p", "new_value": "v"},
                "execution_payload": {
                    "action": "parameter_change",
                    "parameter": "p",
                    "value": "v",
                },
            }
        )

    assert len(chain.submitted) == 1
    payload = chain.submitted[0]["payload"]
    # #5159: one change only — the payload names the record's own parameter;
    # verbatim pass-through of the consistent explicit shape is unchanged.
    assert payload["execution_payload"] == {
        "action": "parameter_change",
        "parameter": "p",
        "value": "v",
    }
