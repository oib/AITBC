"""#4930 pins: the zero-power vote refusal must name a remedy that works.

Player report (S58): ``aitbc economics vote`` answered 400 "stake AITBC or
receive delegation via a governance profile first" — but ``aitbc governance
stake`` writes ``token_stakes`` on the separate governance service, which the
coordinator never reads. The coordinator DAO weight lives on
``GovernanceProfile`` and only moves via the admin power route (#2337) or
delegation (#1878). These pins hold the refusal text to the commands that
actually work and prove the named remedy leads to a counted vote.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
from sqlmodel import Session, select as sm_select

from aitbc.auth import create_access_token
from coordinator_api.contexts.governance.domain.economic_proposal import (
    EconomicParameterProposal,
    EconomicProposalStatus,
)
from coordinator_api.contexts.governance.domain.governance import (
    NO_VOTING_POWER_DETAIL,
    GovernanceProfile,
)

ECON = "/v1/economic-proposals"
GRANTS = "/v1/grants"


def _headers(sub: str = "user-a", role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _admin() -> dict[str, str]:
    return _headers("admin-a", "admin")


def _seed_proposal(session: Session) -> EconomicParameterProposal:
    p = EconomicParameterProposal(
        proposer_id="user-a",
        parameter_name="fee",
        current_value=Decimal("1.0"),
        proposed_value=Decimal("2.0"),
        status=EconomicProposalStatus.SUBMITTED,
    )
    session.add(p)
    session.commit()
    session.refresh(p)
    return p


def _profile_for(session: Session, user_id: str) -> GovernanceProfile:
    return session.execute(sm_select(GovernanceProfile).where(GovernanceProfile.user_id == user_id)).scalar_one()


class TestRefusalNamesWorkingRemedy:
    def test_detail_names_profile_power_and_delegate(self, client: TestClient, db_session: Session) -> None:
        p = _seed_proposal(db_session)
        resp = client.post(f"{ECON}/{p.id}/votes", json={"vote": "for"}, headers=_headers("voter-1"))
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        # the remedies that actually move coordinator profile power
        assert "profile power" in detail
        assert "profile delegate" in detail
        # and the message must not send the caller to `governance stake`,
        # which backs the separate on-chain governance service only
        assert "does not count" in detail or "not coordinator" in detail

    def test_detail_is_the_shared_constant(self, client: TestClient, db_session: Session) -> None:
        """Both vote routes must return the identical remedy text — the
        grants route carried the same dead-end message (#4930)."""
        p = _seed_proposal(db_session)
        econ = client.post(f"{ECON}/{p.id}/votes", json={"vote": "for"}, headers=_headers("voter-2"))
        assert econ.status_code == 400
        assert econ.json()["detail"] == NO_VOTING_POWER_DETAIL

        created = client.post(
            GRANTS,
            json={
                "developer_id": "ignored",
                "title": "g",
                "description": "d",
                "requested_amount": "100.50",
                "voting_days": 7,
            },
            headers=_headers("dev-1"),
        )
        assert created.status_code == 201
        grant = client.post(
            f"{GRANTS}/{created.json()['id']}/vote",
            json={"vote": "for"},
            headers=_headers("voter-3"),
        )
        assert grant.status_code == 400
        assert grant.json()["detail"] == NO_VOTING_POWER_DETAIL


class TestRemedyLeadsToCountedVote:
    def test_admin_power_route_then_vote_counts(self, client: TestClient, db_session: Session) -> None:
        """done_when: following the refusal leads to a counted vote — the
        rejected vote auto-creates the profile at 0; the admin remedy named
        in the message (`profile power`) lifts it and the re-vote tallies."""
        p = _seed_proposal(db_session)
        voter = _headers("voter-4")
        refused = client.post(f"{ECON}/{p.id}/votes", json={"vote": "for"}, headers=voter)
        assert refused.status_code == 400
        assert refused.json()["detail"] == NO_VOTING_POWER_DETAIL

        # the remedy the message names: admin sets power on the voter's
        # profile — the failed vote already created it at power 0
        profile = _profile_for(db_session, "voter-4")
        grant = client.post(
            f"/v1/governance/profiles/{profile.profile_id}/voting-power",
            json={"voting_power": 7.5},
            headers=_admin(),
        )
        assert grant.status_code == 200, grant.text

        resp = client.post(f"{ECON}/{p.id}/votes", json={"vote": "for"}, headers=voter)
        assert resp.status_code == 200, resp.text
        db_session.expire_all()
        row = db_session.get(EconomicParameterProposal, p.id)
        assert row is not None and row.votes_for == 7.5
