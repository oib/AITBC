"""#5120 AUDIT-GOV-APPLIED-BUT-CHAIN-REFUSES-1 pins.

Two defects, one row:

1. **The completion dead-end**: a parameter_change proposal created with the
   default fields seals an execution_payload the block builder always rejects
   — ``{}``, or the ``--params`` shape carrying ``new_value`` instead of the
   chain-contract ``value`` key. The EXECUTE can never seal, so the proposal
   can never complete.

2. **The dishonest record + retry deadlock**: the apply runs before the relay
   (#3249, deliberately), but its result is only written into the final
   execution stamp. A chain refusal after a successful apply leaves the
   setting changed with no record of it — and because the market/pool-hub
   endpoints 409 on ``old_value`` mismatch once the value has moved, every
   retry re-fails the apply and the proposal deadlocks in ``succeeded``.

The fix: repair the payload shape in ``resolve_execution_payload`` (the shared
chokepoint both the service and the CLI seal through), record the automation
result BEFORE the relay, and treat a prior successful automation record as
proof the change already converged — retries skip the re-apply and go straight
at the relay.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import select

from governance_service.config import settings
from governance_service.domain.base import governance_metadata
from governance_service.domain.governance import Proposal, ProposalExecutionLog, ProposalStatus
from governance_service.services.governance_service import GovernanceService

# ── part 1: the payload-shape repair ─────────────────────────────────────────


class TestResolveRepairsChainShape:
    def test_default_params_shape_gains_parameter_and_value(self):
        """The CLI/service default shape — target_service/parameter_name/new_value —
        must seal carrying the chain-contract keys, or the builder rejects it forever."""
        from aitbc.governance.onchain import resolve_execution_payload

        resolved = resolve_execution_payload(
            "parameter_change",
            {"target_service": "market", "parameter_name": "min_order_amount", "old_value": "10", "new_value": "20"},
        )
        assert resolved.get("value") == "20"
        assert resolved.get("parameter") == "min_order_amount"

    def test_explicit_value_is_never_overwritten(self):
        """A caller who already speaks the chain contract keeps their payload verbatim."""
        from aitbc.governance.onchain import resolve_execution_payload

        resolved = resolve_execution_payload("parameter_change", {"parameter": "p", "value": "explicit"})
        assert resolved.get("value") == "explicit"

    def test_non_parameter_change_untouched(self):
        """The record-only action stamping is exactly as before."""
        from aitbc.governance.onchain import resolve_execution_payload

        resolved = resolve_execution_payload("general", {"target_service": "market", "new_value": "20"})
        assert resolved.get("action") == "general"
        assert "value" not in resolved

    def test_empty_payload_with_proposal_value_fallback(self):
        """The service API path: execution_payload empty, the change described in
        proposal_value — the fallback source repairs the shape."""
        from aitbc.governance.onchain import resolve_execution_payload

        resolved = resolve_execution_payload(
            "parameter_change",
            {},
            {"target_service": "market", "parameter_name": "fee_cap", "new_value": "7"},
        )
        assert resolved.get("value") == "7"
        assert resolved.get("parameter") == "fee_cap"

    def test_unrepairable_payload_passes_through(self):
        """Nothing to build from — the payload passes through (the chain remains
        the arbiter; the repair covers the default fields, not every typo)."""
        from aitbc.governance.onchain import resolve_execution_payload

        resolved = resolve_execution_payload("parameter_change", {})
        assert "value" not in resolved


# ── part 2: the honest record + convergent retry ─────────────────────────────

PROPOSAL_ID = "prop_5120"


class StubBlockchain:
    """Relay outcome is controllable; heights far past any timelock."""

    def __init__(self, *, submit_error: Exception | None = None):
        self.submit_error = submit_error
        self.submit_calls: list[dict] = []

    async def get_block_height(self, chain_id: str) -> int:
        return 10**9

    async def get_transaction(self, tx_hash: str, chain_id: str | None = None) -> dict | None:
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": None}

    async def get_sealed_governance_proposal(self, proposal_id: str, chain_id: str | None = None) -> dict | None:
        return {"execution_payload": {"action": "parameter_change", "parameter": "p", "value": "v"}}

    async def submit_governance_tx(self, **kwargs) -> dict:
        self.submit_calls.append(kwargs)
        if self.submit_error is not None:
            raise self.submit_error
        return {"tx_hash": "0xabc", "block_height": 10**9}


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(governance_metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "require_execution_timelock", True)
    monkeypatch.setattr(settings, "timelock_blocks", 10)
    monkeypatch.setattr(settings, "enable_onchain_submission", True)
    monkeypatch.setattr(settings, "proposer_private_key", "0x" + "11" * 32)


def make_proposal() -> Proposal:
    now = datetime.now(UTC)
    return Proposal(
        proposal_id=PROPOSAL_ID,
        title="t",
        description="d",
        proposer_id="prof_1",
        proposal_type="parameter_change",
        status=ProposalStatus.SUCCEEDED,
        chain_id="ait-hub",
        block_height=100,
        voting_ends_block=200,
        # #5122: the timelock counts from the first height observed at-or-after the
        # wall-clock voting end — an anchor-less proposal restarts it conservatively.
        # Seed the anchor as the real lifecycle produces it: observed well in the past.
        voting_ended_height=10**9 - 100,
        quorum_required=Decimal("0"),
        proposal_value={"target_service": "market", "parameter_name": "p", "old_value": "1", "new_value": "2"},
        # #5194: the execute paths now compare the sealed payload against the
        # record — align the harness with the consistent real world (the stub
        # chain seals exactly this dict) since these tests exercise
        # apply/relay ordering, not payload divergence.
        execution_payload={"action": "parameter_change", "parameter": "p", "value": "v"},
        voting_starts=(now - timedelta(hours=8)).replace(tzinfo=None),
        voting_ends=(now - timedelta(hours=4)).replace(tzinfo=None),
    )


async def automation_rows(session: AsyncSession) -> list[ProposalExecutionLog]:
    """Rows of this proposal whose result records an applied parameter automation —
    the shape ``_prior_successful_automation`` scans for, on any attempt row."""
    rows = (
        (await session.execute(select(ProposalExecutionLog).where(ProposalExecutionLog.proposal_id == PROPOSAL_ID)))
        .scalars()
        .all()
    )
    return [
        r
        for r in rows
        if isinstance((r.result or {}).get("parameter_automation"), dict) and r.result["parameter_automation"].get("applied")
    ]


async def run_execute(session, chain, monkeypatch, apply_return):
    """Drive execute_proposal with _apply_parameter_change stubbed; returns (error, apply_calls)."""
    proposal = make_proposal()
    session.add(proposal)
    await session.commit()
    svc = GovernanceService(session=session, blockchain_client=chain)  # type: ignore[arg-type]

    apply_calls = []

    async def fake_apply(self, p):
        apply_calls.append(p.proposal_id)
        return apply_return

    monkeypatch.setattr(GovernanceService, "_apply_parameter_change", fake_apply)
    # client-signed path is not under test — force the service-signed relay off too
    error = None
    try:
        await svc.execute_proposal(PROPOSAL_ID, executor_address="0x" + "22" * 20)
    # broad catch deliberate: the harness inspects whatever the flow raises
    except Exception as e:  # noqa: BLE001
        error = e
    return error, apply_calls


class TestHonestRecord:
    @pytest.mark.asyncio
    async def test_apply_success_is_recorded_before_the_relay(self, session, monkeypatch):
        """The core honesty pin: the relay fails after a successful apply — the
        execution log must already carry the automation record, because that is
        the only place anyone can ever learn the setting changed."""
        chain = StubBlockchain(submit_error=ConnectionError("node down"))
        error, apply_calls = await run_execute(session, chain, monkeypatch, {"applied": True, "target_service": "market"})
        assert error is not None  # the relay indeed failed
        rows = await automation_rows(session)
        assert len(rows) == 1, "the apply result must be recorded even though the relay never happened"
        assert rows[0].result["parameter_automation"]["applied"] is True

    @pytest.mark.asyncio
    async def test_failed_apply_records_nothing_and_stays_retryable(self, session, monkeypatch):
        """Control: an apply that fails writes no success record — the retry
        must re-attempt the apply, not skip it."""
        chain = StubBlockchain()
        error, apply_calls = await run_execute(session, chain, monkeypatch, {"applied": False, "reason": "endpoint 500"})
        assert error is not None
        rows = await automation_rows(session)
        assert rows == [], "a failed apply must leave no applied-automation record"
        assert len(apply_calls) == 1


class TestConvergentRetry:
    @pytest.mark.asyncio
    async def test_retry_skips_apply_when_a_prior_success_is_recorded(self, session, monkeypatch):
        """The deadlock pin: once a successful automation is on record, a retry
        must NOT re-apply — the endpoint would 409 on old_value mismatch — and
        must go straight at the relay."""
        chain = StubBlockchain()  # relay succeeds this time
        # seed the prior-attempt record, exactly as a crashed/refused first pass leaves it
        session.add(
            ProposalExecutionLog(
                proposal_id=PROPOSAL_ID,
                execution_step="start",
                status="failed",
                error_message="chain refused the EXECUTE",
                result={"parameter_automation": {"applied": True, "target_service": "market"}},
            )
        )
        error, apply_calls = await run_execute(session, chain, monkeypatch, {"applied": True, "target_service": "market"})
        assert apply_calls == [], "the apply endpoint must not be touched when convergence is already recorded"

    @pytest.mark.asyncio
    async def test_no_prior_record_applies_exactly_once(self, session, monkeypatch):
        """Control: the first pass applies once — the #3249 ordering itself is
        preserved (apply before relay)."""
        chain = StubBlockchain()
        error, apply_calls = await run_execute(session, chain, monkeypatch, {"applied": True, "target_service": "market"})
        assert apply_calls == [PROPOSAL_ID]
        assert chain.submit_calls, "the relay follows the successful apply"


class TestRecordTimeCanonicalization:
    """The #5118 interaction pin: the record must carry the canonical shape at
    creation, so the sealed payload and the record never diverge for a benign
    reason — the execute-time voted-payload equality check then fires only on
    genuine substitution/amendment."""

    @pytest.mark.asyncio
    async def test_created_record_carries_the_chain_shape(self, session, monkeypatch):
        chain = StubBlockchain()
        svc = GovernanceService(session=session, blockchain_client=chain)  # type: ignore[arg-type]
        proposal = await svc.create_proposal(
            {
                "title": "t",
                "description": "d",
                "proposer_id": "prof_1",
                "proposal_type": "parameter_change",
                "proposal_value": {"target_service": "market", "parameter_name": "fee", "old_value": "1", "new_value": "2"},
            }
        )
        ep = proposal.execution_payload or {}
        assert ep.get("value") == "2", "the record itself must carry the chain-contract value key"
        assert ep.get("parameter") == "fee"

    @pytest.mark.asyncio
    async def test_explicit_chain_shape_record_is_unchanged(self, session, monkeypatch):
        """Control: a caller already speaking the chain contract sees their
        payload verbatim in the record."""
        chain = StubBlockchain()
        svc = GovernanceService(session=session, blockchain_client=chain)  # type: ignore[arg-type]
        # #5159: the explicit shape must name the SAME change as the record —
        # the governance_executors/fee split this control used before is the
        # exact two-change shape #5159 refuses. Verbatim pass-through of a
        # consistent explicit payload is the surviving intent.
        explicit = {"action": "parameter_change", "parameter": "fee", "value": "0xabc"}
        proposal = await svc.create_proposal(
            {
                "title": "t",
                "description": "d",
                "proposer_id": "prof_1",
                "proposal_type": "parameter_change",
                "proposal_value": {"target_service": "market", "parameter_name": "fee", "new_value": "0xabc"},
                "execution_payload": explicit,
            }
        )
        assert proposal.execution_payload == explicit


class TestResolveIdempotency:
    """The composition invariant with #5118: the record carries resolve()'s
    output, and the seal step re-resolves the record — so resolution must be
    idempotent, or the sealed payload would diverge from the record for a
    benign reason and trip the voted-payload equality refusal."""

    def test_resolution_is_idempotent_for_default_shapes(self):
        from aitbc.governance.onchain import resolve_execution_payload

        params_shape = {"target_service": "market", "parameter_name": "fee", "old_value": "1", "new_value": "2"}
        once = resolve_execution_payload("parameter_change", params_shape, params_shape)
        twice = resolve_execution_payload("parameter_change", once, params_shape)
        assert once == twice

    def test_resolution_is_idempotent_for_empty_payload_fallback(self):
        from aitbc.governance.onchain import resolve_execution_payload

        pv = {"target_service": "poolhub", "parameter_name": "cap", "new_value": "9"}
        once = resolve_execution_payload("parameter_change", {}, pv)
        twice = resolve_execution_payload("parameter_change", once, pv)
        assert once == twice
