"""Service-layer tests for governance/services/dispute_resolution.py (#1289 residual).

The dispute service is the in-memory arbitration core behind the
/v1/disputes router (identity binding fixed in #1333/#1334/#1335). These
tests pin its lifecycle contract directly: filing, evidence-phase
membership rules, arbitrator registration, quorum resolution, outcome
accounting, and deadline transitions — including the documented
limitations (asserted-not-escrowed stake; DB write-through persistence
added in #2161, pure in-memory without a session factory).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session

from coordinator_api.contexts.governance.services.dispute_resolution import (
    DisputeOutcome,
    DisputeResolutionService,
    DisputeStatus,
)

CLIENT = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
STRANGER = "0x" + "33" * 20


def _service() -> DisputeResolutionService:
    return DisputeResolutionService()


def _file(svc: DisputeResolutionService, **over) -> str:
    kwargs = {
        "job_id": "job-1",
        "client": CLIENT,
        "provider": PROVIDER,
        "amount": 10_000,
        "reason": "work not delivered",
        "filed_by": CLIENT,
    }
    kwargs.update(over)
    return svc.file_dispute(**kwargs).dispute_id


def _register(svc: DisputeResolutionService, *addrs: str) -> None:
    for a in addrs:
        svc.register_arbitrator(a)


def _to_voting(svc: DisputeResolutionService, did: str) -> None:
    """Move a case past its evidence deadline the way time does (#5187:
    production reaches the voting phase only this way, so tests that vote
    must pass through it — voting inside the evidence window is the fault,
    not a harness shortcut)."""
    d = svc.get_dispute(did)
    assert d is not None
    d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)


class TestFiling:
    def test_file_creates_evidence_phase_with_deadlines(self) -> None:
        svc = _service()
        d = svc.file_dispute(job_id="j1", client=CLIENT, provider=PROVIDER, amount=500, reason="r", filed_by=CLIENT)
        assert d.status == DisputeStatus.evidence_phase
        assert d.dispute_id.startswith("0x")
        assert d.evidence_deadline is not None and d.evidence_deadline > d.created_at
        assert d.voting_deadline is not None and d.voting_deadline > d.evidence_deadline

    def test_initial_evidence_attributed_to_filer(self) -> None:
        svc = _service()
        d = svc.file_dispute(
            job_id="j1",
            client=CLIENT,
            provider=PROVIDER,
            amount=500,
            reason="r",
            filed_by=PROVIDER,
            initial_evidence="logs attached",
        )
        assert len(d.evidence) == 1
        assert d.evidence[0].submitted_by == PROVIDER
        assert d.evidence[0].evidence_type == "initial"

    def test_dispute_ids_unique_per_filing(self) -> None:
        svc = _service()
        # #5187: distinct jobs — a second OPEN dispute for the same job is
        # refused outright now, so uniqueness is pinned where filing is legal.
        ids = {_file(svc, job_id="j1"), _file(svc, job_id="j2")}
        assert len(ids) == 2


class TestEvidence:
    def test_party_can_submit(self) -> None:
        svc = _service()
        did = _file(svc)
        assert svc.submit_evidence(did, PROVIDER, "log", "provider logs") is True
        d = svc.get_dispute(did)
        assert d is not None and d.evidence[-1].submitted_by == PROVIDER

    def test_non_party_rejected(self) -> None:
        svc = _service()
        did = _file(svc)
        with pytest.raises(ValueError, match="Only involved parties"):
            svc.submit_evidence(did, STRANGER, "log", "sneaky")

    def test_unknown_dispute_rejected(self) -> None:
        svc = _service()
        with pytest.raises(ValueError, match="not found"):
            svc.submit_evidence("0xnope", CLIENT, "log", "x")

    def test_evidence_deadline_enforced(self) -> None:
        svc = _service()
        did = _file(svc)
        d = svc.get_dispute(did)
        assert d is not None
        d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(ValueError, match="deadline has passed"):
            svc.submit_evidence(did, CLIENT, "log", "late")

    def test_evidence_rejected_after_voting_phase(self) -> None:
        svc = _service()
        did = _file(svc)
        d = svc.get_dispute(did)
        assert d is not None
        d.status = DisputeStatus.voting_phase
        with pytest.raises(ValueError, match="Cannot submit evidence"):
            svc.submit_evidence(did, CLIENT, "log", "x")


class TestVoting:
    def test_unregistered_arbitrator_rejected(self) -> None:
        svc = _service()
        did = _file(svc)
        _to_voting(svc, did)
        with pytest.raises(ValueError, match="Not a registered arbitrator"):
            svc.cast_vote(did, STRANGER, "client_wins", "r", 5000)

    def test_min_stake_enforced(self) -> None:
        svc = _service()
        did = _file(svc)
        _register(svc, STRANGER)
        _to_voting(svc, did)
        with pytest.raises(ValueError, match="Minimum stake"):
            svc.cast_vote(did, STRANGER, "client_wins", "r", svc.MIN_STAKE_AMOUNT - 1)

    def test_invalid_outcome_rejected(self) -> None:
        svc = _service()
        did = _file(svc)
        _register(svc, STRANGER)
        _to_voting(svc, did)
        with pytest.raises(ValueError, match="Invalid outcome"):
            svc.cast_vote(did, STRANGER, "everyone_wins", "r", 5000)

    def test_duplicate_vote_rejected(self) -> None:
        svc = _service()
        did = _file(svc)
        _register(svc, STRANGER)
        _to_voting(svc, did)
        svc.cast_vote(did, STRANGER, "client_wins", "r", 5000)
        with pytest.raises(ValueError, match="already voted"):
            svc.cast_vote(did, STRANGER, "provider_wins", "r", 5000)

    def test_voting_deadline_enforced(self) -> None:
        """A vote after the deadline is refused. Since #5187 the case does not
        linger past the deadline at all — the read below already drove it to
        its undecided end state, so the refusal is the terminal-state one."""
        svc = _service()
        did = _file(svc)
        d = svc.get_dispute(did)
        assert d is not None
        d.voting_deadline = datetime.now(UTC) - timedelta(seconds=1)
        d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=2)
        _register(svc, STRANGER)
        with pytest.raises(ValueError, match="Cannot vote"):
            svc.cast_vote(did, STRANGER, "client_wins", "r", 5000)

    def test_evidence_deadline_expiry_flips_to_voting(self) -> None:
        svc = _service()
        did = _file(svc)
        d = svc.get_dispute(did)
        assert d is not None
        d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
        _register(svc, STRANGER)
        assert svc.cast_vote(did, STRANGER, "split", "r", 5000) is True
        assert d.status == DisputeStatus.voting_phase

    def test_resolved_dispute_rejects_votes(self) -> None:
        svc = _service()
        did = _file(svc)
        _register(svc, "0xarb1", "0xarb2", "0xarb3", STRANGER)
        _to_voting(svc, did)
        for a in ("0xarb1", "0xarb2", "0xarb3"):
            svc.cast_vote(did, a, "client_wins", "r", 5000)
        d = svc.get_dispute(did)
        assert d is not None and d.status == DisputeStatus.resolved
        with pytest.raises(ValueError, match="Cannot vote"):
            svc.cast_vote(did, STRANGER, "provider_wins", "r", 5000)


class TestResolution:
    @pytest.mark.parametrize(
        "outcome,refund,payout",
        [
            ("client_wins", 10_000, 0),
            ("provider_wins", 0, 10_000),
            ("split", 5_000, 5_000),
        ],
    )
    def test_outcome_accounting(self, outcome: str, refund: int, payout: int) -> None:
        svc = _service()
        did = _file(svc, amount=10_000)
        _register(svc, "0xarb1", "0xarb2", "0xarb3")
        _to_voting(svc, did)
        for a in ("0xarb1", "0xarb2", "0xarb3"):
            svc.cast_vote(did, a, outcome, "r", 5000)
        d = svc.get_dispute(did)
        assert d is not None
        assert d.status == DisputeStatus.resolved
        assert d.outcome == DisputeOutcome(outcome)
        assert d.refund_amount == refund
        assert d.payout_amount == payout
        assert d.resolved_at is not None

    def test_quorum_is_min_arbitrators(self) -> None:
        svc = _service()
        did = _file(svc)
        _register(svc, "0xarb1", "0xarb2")
        _to_voting(svc, did)
        svc.cast_vote(did, "0xarb1", "client_wins", "r", 5000)
        svc.cast_vote(did, "0xarb2", "client_wins", "r", 5000)
        d = svc.get_dispute(did)
        assert d is not None and d.status != DisputeStatus.resolved

    def test_stake_weighted_winner(self) -> None:
        # 2 votes client_wins (low stake) vs 1 vote provider_wins (high stake)
        # — winner is decided by total stake, not vote count
        svc = _service()
        did = _file(svc, amount=10_000)
        _register(svc, "0xarb1", "0xarb2", "0xarb3")
        _to_voting(svc, did)
        svc.cast_vote(did, "0xarb1", "client_wins", "r", 1000)
        svc.cast_vote(did, "0xarb2", "client_wins", "r", 1000)
        svc.cast_vote(did, "0xarb3", "provider_wins", "r", 9000)
        d = svc.get_dispute(did)
        assert d is not None
        assert d.outcome == DisputeOutcome.provider_wins


class TestRegistrationAndQueries:
    def test_register_and_check(self) -> None:
        svc = _service()
        assert svc.is_arbitrator(STRANGER) is False
        svc.register_arbitrator(STRANGER)
        assert svc.is_arbitrator(STRANGER) is True

    def test_get_and_list(self) -> None:
        svc = _service()
        did = _file(svc)
        assert svc.get_dispute(did) is not None
        assert svc.get_dispute("0xmissing") is None
        all_disputes = svc.list_disputes()
        assert len(all_disputes) == 1
        assert svc.list_disputes(status="resolved") == []
        assert len(svc.list_disputes(status="evidence_phase")) == 1
        assert len(svc.list_disputes(party=CLIENT)) == 1
        assert svc.list_disputes(party=STRANGER) == []

    def test_to_dict_shape(self) -> None:
        svc = _service()
        did = _file(svc)
        d = svc.get_dispute(did)
        assert d is not None
        body = d.to_dict()
        assert body["dispute_id"] == did
        assert body["status"] == "evidence_phase"
        assert body["outcome"] is None
        assert body["evidence_count"] == 0
        assert body["vote_count"] == 0


class TestPersistence:
    """#2161: dispute state survives a service restart via the DB cache."""

    @staticmethod
    def _factory(db_engine) -> Callable[[], Session]:
        return lambda: Session(db_engine)

    def test_restart_recovers_full_state(self, db_engine) -> None:
        factory = self._factory(db_engine)
        svc1 = DisputeResolutionService(factory)

        did = _file(svc1, amount=10_000, initial_evidence="first look")
        _register(svc1, "0xarb1", "0xarb2", "0xarb3")
        assert svc1.submit_evidence(did, PROVIDER, "log", "provider logs", ipfs_hash="Qmabc") is True
        # Force the evidence phase to expire so votes are accepted.
        d1 = svc1.get_dispute(did)
        assert d1 is not None
        d1.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
        for a in ("0xarb1", "0xarb2", "0xarb3"):
            svc1.cast_vote(did, a, "client_wins", f"r-{a}", 5000)
        d1 = svc1.get_dispute(did)
        assert d1 is not None and d1.status == DisputeStatus.resolved

        # A second service instance over the same DB = a coordinator restart.
        svc2 = DisputeResolutionService(factory)

        assert svc2.is_arbitrator("0xarb1") and svc2.is_arbitrator("0xarb3")
        d2 = svc2.get_dispute(did)
        assert d2 is not None
        assert d2.job_id == "job-1"
        assert d2.client == CLIENT and d2.provider == PROVIDER
        assert d2.amount == 10_000 and d2.reason == "work not delivered"
        assert d2.filed_by == CLIENT
        assert d2.status == DisputeStatus.resolved
        assert d2.outcome == DisputeOutcome.client_wins
        assert d2.refund_amount == 10_000 and d2.payout_amount == 0
        assert d2.resolved_at is not None
        assert d2.evidence_deadline is not None and d2.evidence_deadline.tzinfo is not None
        # Evidence: initial + provider submission, order preserved.
        assert len(d2.evidence) == 2
        assert d2.evidence[0].evidence_type == "initial"
        assert d2.evidence[0].submitted_by == CLIENT
        assert d2.evidence[1].submitted_by == PROVIDER
        assert d2.evidence[1].ipfs_hash == "Qmabc"
        # Votes: all three arbitrators, outcomes and stakes intact.
        assert len(d2.votes) == 3
        assert {v.arbitrator for v in d2.votes} == {"0xarb1", "0xarb2", "0xarb3"}
        assert all(v.outcome == DisputeOutcome.client_wins for v in d2.votes)
        assert all(v.stake_amount == 5000 for v in d2.votes)
        # to_dict shape unchanged after hydration.
        body = d2.to_dict()
        assert body["status"] == "resolved"
        assert body["outcome"] == "client_wins"
        assert body["evidence_count"] == 2 and body["vote_count"] == 3
        # List filters still work on hydrated state.
        assert len(svc2.list_disputes(status="resolved")) == 1
        assert len(svc2.list_disputes(party=CLIENT)) == 1

    def test_restart_resumes_in_flight_dispute(self, db_engine) -> None:
        factory = self._factory(db_engine)
        svc1 = DisputeResolutionService(factory)
        did = _file(svc1)
        _register(svc1, "0xarb1", "0xarb2", "0xarb3")
        _to_voting(svc1, did)
        svc1.cast_vote(did, "0xarb1", "provider_wins", "r", 5000)

        svc2 = DisputeResolutionService(factory)
        d2 = svc2.get_dispute(did)
        assert d2 is not None
        assert d2.status != DisputeStatus.resolved
        assert len(d2.votes) == 1 and d2.votes[0].arbitrator == "0xarb1"
        # Voting can continue on the hydrated instance and resolves normally.
        d2.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
        svc2.cast_vote(did, "0xarb2", "provider_wins", "r", 5000)
        svc2.cast_vote(did, "0xarb3", "provider_wins", "r", 5000)
        d2 = svc2.get_dispute(did)
        assert d2 is not None
        assert d2.status == DisputeStatus.resolved
        assert d2.outcome == DisputeOutcome.provider_wins
        assert d2.payout_amount == 10_000 and d2.refund_amount == 0

    def test_no_session_factory_stays_in_memory(self, db_engine) -> None:
        # A factory-backed service shares the DB; the no-factory service must
        # neither read nor write it — pure in-memory behavior (#2161).
        svc_db = DisputeResolutionService(self._factory(db_engine))
        did_db = _file(svc_db)

        svc_mem = DisputeResolutionService()
        assert svc_mem._session_factory is None
        did_mem = _file(svc_mem)
        assert svc_mem.get_dispute(did_db) is None
        assert svc_db.get_dispute(did_mem) is None
        assert svc_mem.is_arbitrator("0xarb9") is False
        svc_mem.register_arbitrator("0xarb9")
        assert svc_mem.is_arbitrator("0xarb9") is True
        assert svc_db.is_arbitrator("0xarb9") is False


class TestCacheBounds:
    """#3852: terminal disputes must not accumulate in the hot cache.

    ``_disputes`` used to retain every dispute ever filed — resolved cases
    were never evicted and ``_hydrate`` reloaded ALL rows (with every
    evidence/vote child row) on every boot. Resolved/closed cases are
    terminal: they are evicted on resolution and skipped at hydration,
    while point reads still fall back to the DB so API semantics hold.
    """

    @staticmethod
    def _factory(db_engine) -> Callable[[], Session]:
        return lambda: Session(db_engine)

    @staticmethod
    def _resolve(svc: DisputeResolutionService, job_id: str) -> str:
        # Keep the returned DisputeCase: once resolved it is evicted from
        # ``_disputes``, so a ``get_dispute`` here would just re-cache it.
        dispute = svc.file_dispute(job_id=job_id, client=CLIENT, provider=PROVIDER, amount=10_000, reason="r", filed_by=CLIENT)
        did = dispute.dispute_id
        _register(svc, "0xarb1", "0xarb2", "0xarb3")
        dispute.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
        for a in ("0xarb1", "0xarb2", "0xarb3"):
            svc.cast_vote(did, a, "client_wins", "r", 5000)
        assert dispute.status == DisputeStatus.resolved
        return did

    def test_resolved_disputes_evicted_on_resolution(self, db_engine) -> None:
        factory = self._factory(db_engine)
        svc = DisputeResolutionService(factory)
        self._resolve(svc, "job-a")
        self._resolve(svc, "job-b")
        self._resolve(svc, "job-c")
        # Every dispute reached a terminal state — none may linger in cache.
        assert len(svc._disputes) == 0
        assert svc.list_disputes() == []

    def test_hydration_skips_terminal_but_reads_fall_back(self, db_engine) -> None:
        factory = self._factory(db_engine)
        svc1 = DisputeResolutionService(factory)
        did_resolved = self._resolve(svc1, "job-done")
        did_open = _file(svc1, job_id="job-open")

        # A second instance over the same DB = a coordinator restart.
        svc2 = DisputeResolutionService(factory)
        # Only the in-flight dispute is hydrated; the resolved one is not.
        assert set(svc2._disputes) == {did_open}
        # Point reads still resolve terminal cases from the DB.
        d = svc2.get_dispute(did_resolved)
        assert d is not None and d.status == DisputeStatus.resolved
        assert d.outcome == DisputeOutcome.client_wins
        assert len(d.votes) == 3
        # And the open dispute keeps working normally.
        d_open = svc2.get_dispute(did_open)
        assert d_open is not None and d_open.status == DisputeStatus.evidence_phase
