"""#5158: the height read-back must not accept a stranger's PROPOSE.

``_reconcile_missing_height_onchain`` (#5127) backfills block_height,
tx_hash and voting_ends_block from the canonical sealed-proposal view
without ever looking at WHO sent that PROPOSE or WHAT it contains. The
proposal_id is visible in the service API the moment the record exists —
a client whose own submit failed (or who never meant for the service
version to seal) can send their own GOVERNANCE_PROPOSE with the same id
and any payload they like. The read-back then anchors the record to the
stranger's transaction: the height, the voting window, and — amplified
by the v13/v42 binding — the executable content are now the stranger's,
while the service believes the record is its own.

Done when: the read-back is accepted only when the sender and the
payload match the record; otherwise the record stays heightless and a
warning names both senders. Direction: compare ``original_sender``
against the proposer and the sealed payload's voter-visible fields
(title, description, proposal_type, parameters, execution_payload)
against the record.
"""

from __future__ import annotations

import json
import sqlite3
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

PRIVKEY = "0x" + "44" * 32
STRANGER_PRIVKEY = "0x" + "77" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _signed_propose_tx(proposal_id: str, chain_id: str = "ait-hub") -> dict[str, Any]:
    address = _address(PRIVKEY)
    tx: dict[str, Any] = {
        "from": address,
        "to": address,
        "amount": 0,
        "fee": 1,
        "nonce": 0,
        "payload": {
            "to": address,
            "amount": 0,
            "type": "GOVERNANCE_PROPOSE",
            "proposal_id": proposal_id,
            "proposer": address,
            "title": "t",
            "description": "d",
            "proposal_type": "general",
            "parameters": {},
            "execution_payload": {"action": "general"},
            "chain_id": chain_id,
        },
        "type": "GOVERNANCE_PROPOSE",
        "chain_id": chain_id,
    }
    pk = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x")))
    message = json.dumps({k: tx[k] for k in _SIGNED_FIELDS if k in tx}, sort_keys=True, separators=(",", ":")).encode()
    tx["signature"] = pk.sign_msg_hash(keccak(message)).to_bytes().hex()
    return tx


def _matching_payload(proposal_id: str, proposer: str) -> dict[str, Any]:
    """The payload the record itself would have sealed — title/description/
    type/parameters/execution_payload mirror the service body exactly."""
    return {
        "to": proposer,
        "amount": 0,
        "type": "GOVERNANCE_PROPOSE",
        "proposal_id": proposal_id,
        "proposer": proposer,
        "title": "t",
        "description": "d",
        "proposal_type": "general",
        "parameters": {},
        "execution_payload": {"action": "general"},
        "chain_id": "ait-hub",
    }


class _ReadBackChain:
    def __init__(self) -> None:
        self.sealed_answer: dict[str, Any] | None = None

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        return {"transaction_hash": "0xdeadbeef", "block_height": 777}

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("service-signed path must not run when signed_tx is present")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_sealed_governance_proposal(self, proposal_id: str, chain_id: str | None = None):
        return self.sealed_answer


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
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5158%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?)", (_address(PRIVKEY),))
        con.commit()
    finally:
        con.close()


@pytest.fixture
def _onchain(monkeypatch):
    monkeypatch.setattr(settings, "enable_onchain_submission", True)


def _body(proposal_id: str) -> dict[str, Any]:
    actor = _address(PRIVKEY)
    return {
        "proposal_id": proposal_id,
        "proposer_id": actor,
        "proposer_address": actor,
        "title": "t",
        "description": "d",
        "proposal_type": "general",
        "execution_payload": {"action": "general"},
        "signed_tx": _signed_propose_tx(proposal_id),
    }


async def _seed_heightless(chain: _ReadBackChain, proposal_id: str) -> str:
    """Create the record in the exact shape a lost answer leaves: no
    height, no tx hash, no voting end."""
    async with _svc(chain) as svc:
        body = _body(proposal_id)
        body.pop("signed_tx")
        proposal = await svc.create_proposal(body)
        proposal.block_height = None
        proposal.tx_hash = None
        proposal.voting_ends_block = None
        await svc.session.commit()
        return proposal.proposal_id


@pytest.mark.asyncio
async def test_stranger_propose_is_not_adopted(_onchain, caplog):
    """ATTACK (done-when): the sealed PROPOSE carries the right id but a
    stranger's sender. The read-back must refuse it — the record stays
    heightless — and the warning must name both senders."""
    chain = _ReadBackChain()
    proposal_id = await _seed_heightless(chain, "prop_5158_stranger")
    stranger = _address(STRANGER_PRIVKEY)
    chain.sealed_answer = {
        "proposal_id": proposal_id,
        "tx_hash": "0xstranger",
        "block_height": 555,
        "sender": stranger,
        "original_sender": stranger,
        "executed": False,
        # Even a byte-perfect copy of the record's payload must not help —
        # the sender alone disqualifies it.
        "payload": _matching_payload(proposal_id, stranger),
        "execution_payload": {"action": "general"},
    }
    import logging

    with caplog.at_level(logging.WARNING):
        async with _svc(chain) as svc:
            proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height is None, f"a stranger's PROPOSE anchored the record: height={proposal.block_height}"
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    both = [w for w in warnings if stranger.lower() in w.lower() and _address(PRIVKEY).lower() in w.lower()]
    assert both, f"no warning naming both senders: {warnings}"


@pytest.mark.asyncio
async def test_own_sender_with_wrong_payload_is_not_adopted(_onchain):
    """ATTACK (done-when): even the rightful proposer's address must not
    anchor a payload the service never agreed to — the proposer key
    itself may be the attacker (the service signs nothing of its own in
    the client-signed flow). The id matches, the sender matches, the
    execution payload does not."""
    chain = _ReadBackChain()
    proposal_id = await _seed_heightless(chain, "prop_5158_payload")
    proposer = _address(PRIVKEY)
    evil = _matching_payload(proposal_id, proposer)
    evil["execution_payload"] = {"action": "parameter_change", "parameter": "fee", "value": "0"}
    chain.sealed_answer = {
        "proposal_id": proposal_id,
        "tx_hash": "0xevil",
        "block_height": 555,
        "sender": proposer,
        "original_sender": proposer,
        "executed": False,
        "payload": evil,
        "execution_payload": evil["execution_payload"],
    }
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height is None, (
        f"a payload the service never proposed anchored the record: height={proposal.block_height}"
    )


@pytest.mark.asyncio
async def test_own_matching_propose_is_adopted(_onchain):
    """CONTROL: the legitimate lost-answer heal from #5127 survives —
    sender matches the proposer and every voter-visible field matches
    the record, so the height is read back exactly as before."""
    chain = _ReadBackChain()
    proposal_id = await _seed_heightless(chain, "prop_5158_match")
    proposer = _address(PRIVKEY)
    chain.sealed_answer = {
        "proposal_id": proposal_id,
        "tx_hash": "0xsealed",
        "block_height": 555,
        "sender": proposer,
        "original_sender": proposer,
        "executed": False,
        "payload": _matching_payload(proposal_id, proposer),
        "execution_payload": {"action": "general"},
    }
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height == 555
    assert proposal.tx_hash == "0xsealed"
    assert proposal.voting_ends_block is not None


@pytest.mark.asyncio
async def test_never_sealed_stays_heightless(_onchain):
    """CONTROL: a submission that truly never sealed must not gain a
    height — the timelock refusal there is deliberate."""
    chain = _ReadBackChain()
    chain.sealed_answer = None
    proposal_id = await _seed_heightless(chain, "prop_5158_never")
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height is None
