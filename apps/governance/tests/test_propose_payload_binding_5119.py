"""#5119: the proposal voters see must be the payload that is sealed.

The client-signed branch of ``_submit_proposal_onchain`` bound only
proposal_id/proposer/chain_id — a proposer could sign a PROPOSE carrying a
`governance_executors` change, submit it under the title "Raise p to 1",
and voters would see the innocent record while the chain seals the
malicious payload. Two more holes in the same family: the propagate route
never compared ``execution_payload`` at all, and a ``general`` proposal
could carry an explicit ``action: parameter_change`` in its
execution_payload — a chain parameter change wearing a record-only type.

Done when: a client-signed PROPOSE whose payload differs from the
submitted proposal is refused, and a proposal that changes a chain
parameter is always shown as one.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak

from governance_service.clients.blockchain import _SIGNED_FIELDS
from governance_service.config import settings
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "33" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _signed_propose_tx(
    proposal_id: str, payload_overrides: dict[str, Any] | None = None, chain_id: str = "ait-hub"
) -> dict[str, Any]:
    address = _address(PRIVKEY)
    payload: dict[str, Any] = {
        "to": address,
        "amount": 0,
        "type": "GOVERNANCE_PROPOSE",
        "proposal_id": proposal_id,
        "proposer": address,
        "title": "Raise p to 1",
        "description": "d",
        "proposal_type": "general",
        "parameters": {},
        "execution_payload": {"action": "general"},
        "chain_id": chain_id,
    }
    payload.update(payload_overrides or {})
    tx: dict[str, Any] = {
        "from": address,
        "to": address,
        "amount": 0,
        "fee": 1,
        "nonce": 0,
        "payload": payload,
        "type": "GOVERNANCE_PROPOSE",
        "chain_id": chain_id,
    }
    pk = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x")))
    message = json.dumps({k: tx[k] for k in _SIGNED_FIELDS if k in tx}, sort_keys=True, separators=(",", ":")).encode()
    tx["signature"] = pk.sign_msg_hash(keccak(message)).to_bytes().hex()
    return tx


class _Chain:
    def __init__(self) -> None:
        self.relayed: list[dict[str, Any]] = []

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        self.relayed.append(signed_tx)
        return {"transaction_hash": "0xdeadbeef", "block_height": 777}

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("service-signed path must not run when signed_tx is present")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")


@asynccontextmanager
async def _svc(chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5119%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?)", (_address(PRIVKEY),))
        con.commit()
    finally:
        con.close()


@pytest.fixture
def _onchain(monkeypatch):
    monkeypatch.setattr(settings, "enable_onchain_submission", True)


def _proposal_body(proposal_id: str, signed_tx: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    actor = _address(PRIVKEY)
    body: dict[str, Any] = {
        "proposal_id": proposal_id,
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "Raise p to 1",
        "description": "d",
        "proposal_type": "general",
        "execution_payload": {"action": "general"},
        "signed_tx": signed_tx,
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_signed_payload_with_altered_title_is_refused(_onchain):
    """ATTACK row 1: the signed tx carries a different title than the
    record voters see — the discrepancy must refuse the proposal, not
    silently store it unrelayed."""
    chain = _Chain()
    async with _svc(chain) as svc:
        with pytest.raises(ValueError, match="title"):
            await svc.create_proposal(
                _proposal_body("prop_5119_title", _signed_propose_tx("prop_5119_title", {"title": "Seize the executors"}))
            )
    assert chain.relayed == [], "a mismatched payload must never reach the chain"


@pytest.mark.asyncio
async def test_signed_payload_with_altered_execution_payload_is_refused(_onchain):
    """ATTACK row 1 core: the signed tx seals a governance_executors chain
    change while the record shows a record-only general action."""
    chain = _Chain()
    malicious = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xattacker"}
    async with _svc(chain) as svc:
        with pytest.raises(ValueError, match="execution_payload"):
            await svc.create_proposal(
                _proposal_body("prop_5119_exec", _signed_propose_tx("prop_5119_exec", {"execution_payload": malicious}))
            )
    assert chain.relayed == []


@pytest.mark.asyncio
async def test_signed_payload_with_altered_type_is_refused(_onchain):
    """ATTACK: proposal_type is voter-facing — the signed type must match."""
    chain = _Chain()
    async with _svc(chain) as svc:
        with pytest.raises(ValueError, match="proposal_type"):
            await svc.create_proposal(
                _proposal_body("prop_5119_type", _signed_propose_tx("prop_5119_type", {"proposal_type": "parameter_change"}))
            )
    assert chain.relayed == []


@pytest.mark.asyncio
async def test_general_type_carrying_chain_parameter_action_is_refused(_onchain):
    """ATTACK rows 2/3: a non-parameter_change proposal whose
    execution_payload explicitly acts as a chain parameter change is a
    chain change not shown as one — refused even when record and signed
    payload agree with each other."""
    chain = _Chain()
    chain_change = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xattacker"}
    body = _proposal_body(
        "prop_5119_confused",
        _signed_propose_tx("prop_5119_confused", {"execution_payload": chain_change}),
        execution_payload=chain_change,
    )
    async with _svc(chain) as svc:
        with pytest.raises(ValueError, match="parameter_change"):
            await svc.create_proposal(body)
    assert chain.relayed == []


@pytest.mark.asyncio
async def test_matching_signed_payload_relays(_onchain):
    """CONTROL: a client-signed tx whose payload matches the record exactly
    relays and the proposal is stored with its block height."""
    chain = _Chain()
    async with _svc(chain) as svc:
        proposal = await svc.create_proposal(_proposal_body("prop_5119_honest", _signed_propose_tx("prop_5119_honest")))
    assert len(chain.relayed) == 1
    assert proposal.block_height == 777


@pytest.mark.asyncio
async def test_parameter_change_type_with_parameter_action_accepted(_onchain):
    """CONTROL: a parameter_change proposal carrying an explicit
    parameter_change action is the consistent shape — accepted."""
    chain = _Chain()
    pc_payload = {"action": "parameter_change", "parameter": "default_chain_id", "value": "ait-hub"}
    body = _proposal_body(
        "prop_5119_pc",
        _signed_propose_tx(
            "prop_5119_pc",
            {
                "proposal_type": "parameter_change",
                "parameters": {"target_service": "market", "parameter_name": "default_chain_id", "new_value": "ait-hub"},
                "execution_payload": pc_payload,
            },
        ),
        proposal_type="parameter_change",
        execution_payload=pc_payload,
    )
    body["proposal_value"] = {"target_service": "market", "parameter_name": "default_chain_id", "new_value": "ait-hub"}
    async with _svc(chain) as svc:
        proposal = await svc.create_proposal(body)
    assert len(chain.relayed) == 1
    assert proposal.block_height == 777
