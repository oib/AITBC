"""#3894 MEM-GOV-READPATHS-1: governance read-path materialization bounds.

- ``_assert_not_duplicate_vote`` probes ``uq_votes_proposal_voter_ci``
  with LIMIT 1 instead of materializing every vote on the proposal
  (O(V) rows per vote, O(V²) per proposal).
- ``aggregate-votes`` tallies via SQL GROUP BY and paginates the votes
  list instead of returning every row.
- ``GET /v1/governance/proposals`` carries a per-IP read budget, caps
  reconcile probes per call, and serves summaries with the JSON payload
  columns deferred.
- ``_active_staked_tokens`` filters ``unstakes_at`` in SQL; expired
  delegations get swept to ``is_active=False``.
"""

from __future__ import annotations

import inspect
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from governance_service.domain.governance import Delegation, Proposal, TokenStake, Vote
from governance_service.main import app
from governance_service.services.governance_service import GovernanceService
from governance_service.services.governance_service_common import _RECONCILE_PROBE_MAX_PER_CALL
from governance_service.services.governance_service_votes import _VotesMixin
from governance_service.storage import get_session


# ── helpers (same signing scheme as test_aggregate_votes_weighted_1649) ──

PRIVKEY = "0x" + "11" * 32


def _address(privkey: str) -> str:
    from eth_keys import keys

    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _sign_body(private_key: str, payload: dict[str, Any]) -> str:
    from eth_keys import keys
    from eth_utils import keccak

    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _signed(body: dict[str, Any], privkey: str = PRIVKEY) -> dict[str, Any]:
    out = dict(body)
    out["caller_address"] = _address(privkey)
    out["timestamp"] = time.time()
    out["signature"] = _sign_body(privkey, {k: v for k, v in out.items() if k != "signature"})
    return out


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


async def _mk_proposal(session, **kw) -> Proposal:
    now = datetime.now(UTC)
    p = Proposal(
        proposer_id="proposer-1",
        title="t",
        description="d",
        voting_starts=now - timedelta(hours=1),
        voting_ends=now + timedelta(days=7),
        status="active",
        **kw,
    )
    session.add(p)
    await session.commit()
    return p


# ── 1. duplicate-vote check is a targeted probe, not a full scan ──


def test_duplicate_vote_check_does_not_scan_all_votes() -> None:
    src = inspect.getsource(_VotesMixin._assert_not_duplicate_vote)
    assert "self.list_votes(" not in src
    assert ".limit(1)" in src


@pytest.mark.asyncio
async def test_duplicate_vote_check_is_case_insensitive_and_targeted() -> None:
    async with get_session() as session:
        svc = GovernanceService(session=session)
        p = await _mk_proposal(session)
        session.add(Vote(proposal_id=p.proposal_id, voter_id="Voter-X", vote_type="for", voting_power_used=Decimal("1")))
        await session.commit()
        # Same voter, different case → still a duplicate.
        with pytest.raises(ValueError, match="already voted"):
            await svc._assert_not_duplicate_vote(p.proposal_id, "voter-x")
        # Different voter → passes.
        await svc._assert_not_duplicate_vote(p.proposal_id, "voter-y")


# ── 2. vote_tally + aggregate-votes pagination ──


@pytest.mark.asyncio
async def test_vote_tally_groups_by_type() -> None:
    async with get_session() as session:
        svc = GovernanceService(session=session)
        p = await _mk_proposal(session)
        for i, (vt, w) in enumerate((("for", Decimal("5")), ("for", Decimal("10")), ("against", Decimal("3")))):
            session.add(
                Vote(
                    proposal_id=p.proposal_id,
                    voter_id=f"vt-{i}",
                    vote_type=vt,
                    voting_power_used=w,
                    chain_id="ait-hub",
                )
            )
        await session.commit()
        tally = await svc.vote_tally(p.proposal_id)
        assert tally["for"] == (2, Decimal("15"))
        assert tally["against"] == (1, Decimal("3"))


@pytest.mark.asyncio
async def test_aggregate_votes_paginates_and_reports_counts(client) -> None:
    async with get_session() as session:
        p = await _mk_proposal(session)
        for i in range(3):
            session.add(
                Vote(
                    proposal_id=p.proposal_id,
                    voter_id=f"pg-{i}",
                    vote_type="for",
                    voting_power_used=Decimal("2"),
                    chain_id="ait-hub",
                )
            )
        await session.commit()
        pid = p.proposal_id

    r = client.post(f"/v1/governance/proposals/{pid}/aggregate-votes?limit=2&offset=0", json=_signed({}))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_for"] == 6
    assert body["vote_row_count"] == 3
    assert len(body["votes"]) == 2
    assert body["has_more_votes"] is True

    r2 = client.post(f"/v1/governance/proposals/{pid}/aggregate-votes?limit=2&offset=2", json=_signed({}))
    body2 = r2.json()
    assert len(body2["votes"]) == 1
    assert body2["has_more_votes"] is False


# ── 3. proposals list: slim payload + read budget + probe cap ──


@pytest.mark.asyncio
async def test_proposals_list_omits_json_payload_columns(client) -> None:
    async with get_session() as session:
        await _mk_proposal(
            session,
            proposal_value={"k": "v"},
            proposal_metadata={"m": 1},
            execution_payload={"e": 2},
        )

    r = client.get("/v1/governance/proposals?limit=500")
    assert r.status_code == 200, r.text
    items = r.json()
    assert items, "expected at least the seeded proposal"
    for item in items:
        for heavy in ("proposal_value", "proposal_metadata", "execution_payload"):
            assert heavy not in item, f"list response must not carry {heavy}"
        assert "proposal_id" in item and "status" in item


def test_proposals_list_route_has_read_budget() -> None:
    import governance_service.main as main_mod

    inspect.getsource(main_mod.get_proposals)
    # The dependency is declared on the route decorator, not the function —
    # check the decorator line via the module source around the route.
    module_src = inspect.getsource(main_mod)
    idx = module_src.index('"/v1/governance/proposals"')
    window = module_src[idx : idx + 400]
    assert "require_governance_read_budget" in window


class _ProbeSession:
    """Minimal async-session stub: returns N proposal stand-ins, counts nothing."""

    def __init__(self, proposals: list[Any]):
        self._proposals = proposals

    async def execute(self, stmt):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._proposals))


@pytest.mark.asyncio
async def test_list_proposals_caps_reconcile_probes() -> None:
    GovernanceService._reconcile_neg_cache.clear()
    GovernanceService._reconcile_fail_cache.clear()
    n = _RECONCILE_PROBE_MAX_PER_CALL + 10
    proposals = []
    for i in range(n):
        p = SimpleNamespace(
            proposal_id=f"prop_cap_{i}",
            status="expired",  # past-window status skips the in-window early return
            voting_ends=datetime.now(UTC) - timedelta(days=1),
            chain_id="ait-hub",
            executed_at=None,
        )
        proposals.append(p)
    calls = 0

    async def probe(pid, chain):
        nonlocal calls
        calls += 1
        return None

    client = SimpleNamespace(get_sealed_governance_proposal=probe)
    svc = GovernanceService(session=_ProbeSession(proposals), blockchain_client=client)  # type: ignore[arg-type]
    await svc.list_proposals()
    assert calls == _RECONCILE_PROBE_MAX_PER_CALL


# ── 4. stake/delegation expiry ──


@pytest.mark.asyncio
async def test_active_staked_tokens_excludes_unstaked_in_sql() -> None:
    async with get_session() as session:
        svc = GovernanceService(session=session)
        now = datetime.now(UTC).replace(tzinfo=None)
        session.add_all(
            [
                TokenStake(staker_address="0xAAA", amount_staked=Decimal("100"), is_active=True, unstakes_at=None),
                TokenStake(
                    staker_address="0xAAA",
                    amount_staked=Decimal("50"),
                    is_active=True,
                    unstakes_at=now + timedelta(days=10),
                ),
                TokenStake(
                    staker_address="0xAAA",
                    amount_staked=Decimal("999"),
                    is_active=True,
                    unstakes_at=now - timedelta(days=1),
                ),
                TokenStake(staker_address="0xBBB", amount_staked=Decimal("77"), is_active=True, unstakes_at=None),
            ]
        )
        await session.commit()
        assert await svc._active_staked_tokens("0xAAA") == Decimal("150")
        assert await svc._active_staked_tokens("0xBBB") == Decimal("77")


@pytest.mark.asyncio
async def test_expire_stale_delegations_flips_only_expired() -> None:
    async with get_session() as session:
        svc = GovernanceService(session=session)
        now = datetime.now(UTC).replace(tzinfo=None)
        session.add_all(
            [
                Delegation(
                    delegator_address="d1",
                    delegate_address="x",
                    voting_power=1,
                    is_active=True,
                    expires_at=now - timedelta(days=1),
                ),
                Delegation(delegator_address="d2", delegate_address="x", voting_power=1, is_active=True, expires_at=None),
                Delegation(
                    delegator_address="d3",
                    delegate_address="x",
                    voting_power=1,
                    is_active=True,
                    expires_at=now + timedelta(days=1),
                ),
                Delegation(
                    delegator_address="d4",
                    delegate_address="x",
                    voting_power=1,
                    is_active=False,
                    expires_at=now - timedelta(days=1),
                ),
            ]
        )
        await session.commit()
        flipped = await svc.expire_stale_delegations()
        assert flipped == 1
        rows = {d.delegator_address: d.is_active for d in (await session.execute(select(Delegation))).scalars()}
        assert rows == {"d1": False, "d2": True, "d3": True, "d4": False}
