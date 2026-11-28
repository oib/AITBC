"""#3246 pins: caller-chosen voting windows are bounded server-side.

A quorum-sized holder could propose with a seconds-long ``voting_ends``,
vote, and close the proposal before opponents could vote — the #3063
irreversibility guard only runs *before* ``voting_ends``. Windows are now
validated in ``create_proposal``: starts within a skew of now, length
between the configured minimum (default: the normal period's wall-clock
equivalent) and maximum; violations are ValueError → 400.
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi.testclient import TestClient

from governance_service.domain.governance import Proposal
from governance_service.main import app
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "22" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _sign_body(private_key: str, payload: dict[str, Any]) -> str:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _signed(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    addr = _address(PRIVKEY)
    out["proposer_address"] = addr
    out["caller_address"] = addr
    out["timestamp"] = time.time()
    out["signature"] = _sign_body(PRIVKEY, {k: v for k, v in out.items() if k != "signature"})
    return out


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


class _Chain:
    async def get_voting_power(self, address, chain_id=None):
        return 10**18

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42


@asynccontextmanager
async def _svc():
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]


def _body(**extra: Any) -> dict[str, Any]:
    return {
        "proposer_id": "gov-window-3246-pin",
        "title": "t",
        "description": "d",
        "proposal_type": "general",
        **extra,
    }


class TestServiceWindowBounds:
    @pytest.mark.asyncio
    async def test_seconds_long_window_refused(self) -> None:
        now = datetime.now(UTC)
        async with _svc() as svc:
            with pytest.raises(ValueError, match="below the minimum"):
                await svc.create_proposal(
                    _body(
                        voting_starts=now.isoformat(),
                        voting_ends=(now + timedelta(seconds=3)).isoformat(),
                    )
                )

    @pytest.mark.asyncio
    async def test_window_above_maximum_refused(self) -> None:
        now = datetime.now(UTC)
        async with _svc() as svc:
            with pytest.raises(ValueError, match="exceeds the maximum"):
                await svc.create_proposal(
                    _body(
                        voting_starts=now.isoformat(),
                        voting_ends=(now + timedelta(days=45)).isoformat(),
                    )
                )

    @pytest.mark.asyncio
    async def test_far_future_voting_starts_refused(self) -> None:
        now = datetime.now(UTC)
        async with _svc() as svc:
            with pytest.raises(ValueError, match="voting_starts"):
                await svc.create_proposal(
                    _body(
                        voting_starts=(now + timedelta(days=2)).isoformat(),
                        voting_ends=(now + timedelta(days=9)).isoformat(),
                    )
                )

    @pytest.mark.asyncio
    async def test_legitimate_caller_window_accepted(self) -> None:
        now = datetime.now(UTC)
        async with _svc() as svc:
            proposal = await svc.create_proposal(
                _body(
                    voting_starts=now.isoformat(),
                    voting_ends=(now + timedelta(days=7)).isoformat(),
                )
            )
            assert isinstance(proposal, Proposal)
            assert proposal.proposal_id

    @pytest.mark.asyncio
    async def test_server_default_window_unaffected(self) -> None:
        async with _svc() as svc:
            proposal = await svc.create_proposal(_body())
            assert proposal.voting_ends > proposal.voting_starts

    @pytest.mark.asyncio
    async def test_emergency_window_still_server_overridden(self) -> None:
        """Emergency proposals get their own accelerated window — a caller
        window must not block the fast-track (it is overwritten anyway)."""
        now = datetime.now(UTC)
        async with _svc() as svc:
            proposal = await svc.create_proposal(
                _body(
                    proposal_type="emergency",
                    voting_starts=now.isoformat(),
                    voting_ends=(now + timedelta(seconds=3)).isoformat(),
                )
            )
            # Emergency override replaced the 3s caller window.
            assert (proposal.voting_ends - proposal.voting_starts).total_seconds() > 3


class TestRouteWindowBounds:
    def test_route_returns_400_not_500_for_short_window(self, client: TestClient) -> None:
        now = datetime.now(UTC)
        body = _signed(
            {
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "category": "general",
                "voting_starts": now.isoformat(),
                "voting_ends": (now + timedelta(seconds=3)).isoformat(),
            }
        )
        r = client.post("/v1/governance/proposals", json=body)
        assert r.status_code == 400, r.text
        assert "minimum" in r.json()["error"]

    def test_route_returns_400_for_over_max_window(self, client: TestClient) -> None:
        now = datetime.now(UTC)
        body = _signed(
            {
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "category": "general",
                "voting_starts": now.isoformat(),
                "voting_ends": (now + timedelta(days=45)).isoformat(),
            }
        )
        r = client.post("/v1/governance/proposals", json=body)
        assert r.status_code == 400, r.text
