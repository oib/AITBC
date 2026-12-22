"""Pin tests for #5057 — grants must carry a quorum and the applicant
may not vote on their own proposal.

Pre-fix: create_grant never set quorum (field default 0.0), so the
enforcement in _check_resolution (`total < grant.quorum`) was vacuous,
and vote() never refused the applicant — a grant could pass on the
applicant's self-vote alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from aitbc.auth import create_access_token
from coordinator_api.contexts.governance.services.grant_service import GrantService

BASE = "/v1/grants"


def _headers(sub: str, role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _make_grant(client: TestClient, owner: str = "owner-1") -> str:
    resp = client.post(
        BASE,
        json={
            "developer_id": "spoofed",  # ignored — caller-bound (#1071)
            "title": "g",
            "description": "d",
            "requested_amount": "100",
            "voting_days": 7,
        },
        headers=_headers(owner),
    )
    assert resp.status_code == 201
    return resp.json()["id"]


def test_applicant_self_vote_refused(client: TestClient, db_session) -> None:
    gid = _make_grant(client, owner="owner-1")
    # the applicant must hold power — otherwise the zero-power refusal (#2356)
    # masks the missing self-vote refusal
    from coordinator_api.contexts.governance.services.governance_service import GovernanceService

    profile = GovernanceService(db_session).get_or_create_profile("owner-1", 0.0)
    profile.voting_power = 5.0
    db_session.add(profile)
    db_session.commit()
    resp = client.post(f"{BASE}/{gid}/vote", json={"vote": "for"}, headers=_headers("owner-1"))
    assert resp.status_code == 403


def test_non_applicant_vote_accepted(client: TestClient, db_session) -> None:
    gid = _make_grant(client, owner="owner-1")
    # give the voter power so the vote is not refused as zero-power (#2356)
    from coordinator_api.contexts.governance.services.governance_service import GovernanceService

    profile = GovernanceService(db_session).get_or_create_profile("voter-2", 0.0)
    profile.voting_power = 5.0
    db_session.add(profile)
    db_session.commit()
    resp = client.post(f"{BASE}/{gid}/vote", json={"vote": "for"}, headers=_headers("voter-2"))
    assert resp.status_code == 200


def test_new_grant_carries_nonzero_quorum(client: TestClient) -> None:
    gid = _make_grant(client)
    detail = client.get(f"{BASE}/{gid}", headers=_headers("owner-1")).json()
    assert float(detail["quorum"]) > 0.0


def test_below_quorum_turnout_does_not_resolve(db_session) -> None:
    svc = GrantService(db_session)
    grant = svc.create_grant("dev-x", "t", "d", "100", voting_days=1)
    svc.vote(grant.id, "for", 0.5, voter_id="small-voter")  # below any meaningful quorum
    grant.voting_ends = datetime.now(UTC) - timedelta(seconds=1)
    db_session.add(grant)
    db_session.commit()
    resolved = svc.process_grant(grant.id)
    assert resolved.status.value == "voting"


def test_quorum_reached_resolves(db_session) -> None:
    svc = GrantService(db_session)
    grant = svc.create_grant("dev-x", "t", "d", "100", voting_days=1)
    svc.vote(grant.id, "for", 10.0, voter_id="big-voter")
    grant.voting_ends = datetime.now(UTC) - timedelta(seconds=1)
    db_session.add(grant)
    db_session.commit()
    resolved = svc.process_grant(grant.id)
    assert resolved.status.value == "approved"
