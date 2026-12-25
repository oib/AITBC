"""#3253: /v1/transactions relay must bind the actor field to the signer.

``_bind_actor`` only rejects a *mismatching* identity field — a signed
propose/vote body that omits ``proposer_id``/``voter_id`` passed the gate,
after which the service either attributed the write to ``"anonymous"`` or
died on a NOT NULL column with a 500. The dedicated routes stamp the
signing caller unconditionally; the relay now does the same, and service
``ValueError``s map to 400 instead of 500.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi.testclient import TestClient
from sqlalchemy import select

from governance_service.domain.governance import Proposal, Vote
from governance_service.storage import get_session
from governance_service.main import app

PRIVKEY = "0x" + "55" * 32
OTHER_PRIVKEY = "0x" + "66" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _sign(private_key: str, payload: dict[str, Any]) -> str:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _signed(body: dict[str, Any], privkey: str = PRIVKEY) -> dict[str, Any]:
    out = dict(body)
    out["caller_address"] = _address(privkey)
    out["timestamp"] = time.time()
    out["signature"] = _sign(privkey, {k: v for k, v in out.items() if k != "signature"})
    return out


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


async def _proposal_by_id(proposal_id: str) -> Proposal | None:
    async with get_session() as session:
        return (await session.execute(select(Proposal).where(Proposal.proposal_id == proposal_id))).scalars().first()


async def _vote_by_id(vote_id: str) -> Vote | None:
    async with get_session() as session:
        return (await session.execute(select(Vote).where(Vote.vote_id == vote_id))).scalars().first()


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    caller = _address(PRIVKEY)
    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE voter_id IN (?, 'anonymous') AND proposal_id IN (SELECT proposal_id FROM proposals WHERE proposer_id = ?)",
            (caller, caller),
        )
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", (caller,))
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?, ?)", (caller, "anonymous"))
        con.commit()
    finally:
        con.close()


def test_relay_propose_stamps_caller_as_proposer(client: TestClient) -> None:
    """No proposer_id in the body — the signer must become the proposer,
    not 'anonymous' (pre-fix) and never a 500."""
    r = client.post(
        "/v1/transactions",
        json=_signed(
            {"type": "governance", "action": "propose", "title": "t", "description": "d", "proposal_type": "general"}
        ),
    )
    assert r.status_code == 200, r.text
    proposal_id = r.json()["transaction_id"]

    import asyncio

    proposal = asyncio.run(_proposal_by_id(proposal_id))
    assert proposal is not None
    assert proposal.proposer_id == _address(PRIVKEY)


def test_relay_vote_stamps_caller_as_voter(client: TestClient) -> None:
    """Vote on a freshly proposed ACTIVE proposal; voter_id must be the
    signing caller even though the body omits it."""
    caller = _address(PRIVKEY)
    pr = client.post(
        "/v1/transactions",
        json=_signed(
            {"type": "governance", "action": "propose", "title": "t", "description": "d", "proposal_type": "general"}
        ),
    )
    assert pr.status_code == 200, pr.text
    proposal_id = pr.json()["transaction_id"]

    r = client.post(
        "/v1/transactions",
        json=_signed(
            {
                "type": "governance",
                "action": "vote",
                "proposal_id": proposal_id,
                "vote_type": "for",
                "reason": "",
            }
        ),
    )
    assert r.status_code == 200, r.text
    vote_id = r.json()["transaction_id"]

    import asyncio

    vote = asyncio.run(_vote_by_id(vote_id))
    assert vote is not None
    assert vote.voter_id == caller


def test_relay_maps_service_value_error_to_400(client: TestClient) -> None:
    """Vote on a proposal that does not exist — create_vote raises
    ValueError('Proposal not found'); that is a caller error (400), not a
    500 (pre-fix every service error was a 500 here)."""
    r = client.post(
        "/v1/transactions",
        json=_signed(
            {
                "type": "governance",
                "action": "vote",
                "proposal_id": "prop_does_not_exist_3253",
                "vote_type": "for",
            }
        ),
    )
    assert r.status_code == 400, r.text
    assert "not found" in r.json()["error"].lower()


def test_relay_still_rejects_mismatched_actor_field(client: TestClient) -> None:
    """_bind_actor keeps working: a signer claiming someone else's
    proposer_id is still a 403 before any stamping happens."""
    r = client.post(
        "/v1/transactions",
        json=_signed(
            {
                "type": "governance",
                "action": "propose",
                "proposer_id": _address(OTHER_PRIVKEY),
                "title": "t",
                "description": "d",
            }
        ),
    )
    assert r.status_code == 403
