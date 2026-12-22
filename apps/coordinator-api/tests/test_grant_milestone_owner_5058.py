"""Pin tests for #5058 — milestone creation requires applicant-or-admin
and an amount above zero.

Pre-fix the POST /v1/grants/{id}/milestones route had NO auth dependency
at all: any anonymous or authenticated caller could add milestones to any
grant, and the schema defaulted amount to zero with no positivity check.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from aitbc.auth import create_access_token

BASE = "/v1/grants"


def _headers(sub: str = "dev-1", role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _make_grant(client: TestClient, owner: str = "owner-1") -> str:
    resp = client.post(
        BASE,
        json={
            "title": "g",
            "description": "d",
            "developer_id": "spoofed",  # ignored — caller-bound (#1071)
            "requested_amount": "100",
            "voting_days": 7,
        },
        headers=_headers(owner),
    )
    assert resp.status_code == 201
    return resp.json()["id"]


def _post_milestone(client: TestClient, gid: str, headers: dict | None = None, amount: str = "10") -> int:
    return client.post(
        f"{BASE}/{gid}/milestones",
        json={"title": "m", "amount": amount},
        headers=headers or {},
    ).status_code


def test_anonymous_milestone_rejected(client: TestClient) -> None:
    gid = _make_grant(client)
    assert _post_milestone(client, gid) in (401, 403)


def test_non_owner_milestone_rejected(client: TestClient) -> None:
    gid = _make_grant(client, owner="owner-1")
    assert _post_milestone(client, gid, headers=_headers("attacker-2")) == 403


def test_owner_milestone_accepted(client: TestClient) -> None:
    gid = _make_grant(client, owner="owner-1")
    assert _post_milestone(client, gid, headers=_headers("owner-1")) == 201


def test_admin_milestone_accepted(client: TestClient) -> None:
    gid = _make_grant(client, owner="owner-1")
    assert _post_milestone(client, gid, headers=_headers("admin-a", "admin")) == 201


def test_zero_amount_rejected(client: TestClient) -> None:
    gid = _make_grant(client)
    assert _post_milestone(client, gid, headers=_headers("owner-1"), amount="0") == 422


def test_negative_amount_rejected(client: TestClient) -> None:
    gid = _make_grant(client)
    assert _post_milestone(client, gid, headers=_headers("owner-1"), amount="-5") == 422
