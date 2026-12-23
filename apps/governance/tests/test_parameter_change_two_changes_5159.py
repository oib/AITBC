"""#5159: a parameter_change must not carry two different changes.

Follow-up to #5119: its type-consistency check returns at once for
``parameter_change`` itself, so nothing compares the service-side change
in ``proposal_value`` with the chain-side change in
``execution_payload``. A proposal whose parameters show a market setting
while its execution payload rewrites a chain parameter is accepted —
and BOTH are applied: the service applies the visible setting, the chain
applies the payload's parameter. Anyone who reads only the title and the
value votes for a chain change without noticing.

Done when: a ``parameter_change`` whose execution_payload names another
parameter or value than ``proposal_value`` is refused at creation;
proposals with one change — on the chain or in a service — still work.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from eth_keys import keys

from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "44" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


class _QuietChain:
    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("validation must refuse before any relay")

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("validation must refuse before any relay")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_sealed_governance_proposal(self, proposal_id: str, chain_id: str | None = None):
        return None


@asynccontextmanager
async def _svc(chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5159%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?)", (_address(PRIVKEY),))
        con.commit()
    finally:
        con.close()


def _body(proposal_id: str, proposal_value: dict[str, Any], execution_payload: dict[str, Any]) -> dict[str, Any]:
    actor = _address(PRIVKEY)
    return {
        "proposal_id": proposal_id,
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "t",
        "description": "d",
        "proposal_type": "parameter_change",
        "proposal_value": proposal_value,
        "execution_payload": execution_payload,
    }


_MARKET_SETTING = {
    "target_service": "market",
    "parameter_name": "default_chain_id",
    "old_value": "ait-hub",
    "new_value": "ait-chain2",
}


@pytest.mark.asyncio
async def test_different_parameter_in_payload_is_refused():
    """ATTACK (the audit's exact row): the record shows a market setting,
    the execution payload rewrites chain ``governance_executors`` —
    two different changes in one proposal."""
    body = _body(
        "prop_5159_param",
        dict(_MARKET_SETTING),
        {"action": "parameter_change", "parameter": "governance_executors", "value": ["0xattacker"]},
    )
    async with _svc(_QuietChain()) as svc:
        with pytest.raises(ValueError, match="another parameter|does not match|two"):
            await svc.create_proposal(body)


@pytest.mark.asyncio
async def test_same_parameter_different_value_is_refused():
    """ATTACK: the subtler variant — same parameter name in both fields,
    but the value that executes is not the value the voter reads."""
    body = _body(
        "prop_5159_value",
        dict(_MARKET_SETTING),
        {"action": "parameter_change", "parameter": "default_chain_id", "value": "ait-attacker-chain"},
    )
    async with _svc(_QuietChain()) as svc:
        with pytest.raises(ValueError, match="another|does not match|two"):
            await svc.create_proposal(body)


@pytest.mark.asyncio
async def test_service_setting_with_mirror_payload_works():
    """CONTROL (the audit's control row): a market setting whose
    execution payload names the SAME parameter and value is one change
    shown in both shapes — accepted and sealed as before."""
    body = _body(
        "prop_5159_mirror",
        dict(_MARKET_SETTING),
        {"action": "parameter_change", "parameter": "default_chain_id", "value": "ait-chain2"},
    )
    async with _svc(_QuietChain()) as svc:
        proposal = await svc.create_proposal(body)
    assert proposal is not None
    assert proposal.proposal_type == "parameter_change"


@pytest.mark.asyncio
async def test_service_setting_without_explicit_payload_works():
    """CONTROL: the default shape — no explicit parameter/value in the
    execution payload; resolution derives them from the record. This is
    what the CLI and the honest API client produce."""
    body = _body(
        "prop_5159_default",
        dict(_MARKET_SETTING),
        {"action": "parameter_change"},
    )
    async with _svc(_QuietChain()) as svc:
        proposal = await svc.create_proposal(body)
    assert proposal is not None
    # Resolution derives the chain-contract keys from the record — the
    # payload then shows exactly the one change.
    assert proposal.execution_payload.get("parameter") == "default_chain_id"
    assert proposal.execution_payload.get("value") == "ait-chain2"


@pytest.mark.asyncio
async def test_payload_without_parameter_keys_works():
    """CONTROL: an execution payload that names no parameter at all
    carries no second change — nothing to compare, nothing to refuse."""
    body = _body(
        "prop_5159_bare",
        dict(_MARKET_SETTING),
        {},
    )
    async with _svc(_QuietChain()) as svc:
        proposal = await svc.create_proposal(body)
    assert proposal is not None
