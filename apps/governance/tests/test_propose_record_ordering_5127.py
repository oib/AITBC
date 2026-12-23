"""#5127: every PROPOSE sent by the service must have a record.

``create_proposal`` submitted to the chain first and committed at the
end — a hard stop in between left a sealed PROPOSE no record exists for:
nobody can vote on it, close it, or find it in the service. And a submit
that timed out counted as failed although the PROPOSE may still seal,
leaving the record heightless and the timelock refusing it for good.

Done when: every PROPOSE sent by the service has a record, also after a
hard stop. Direction: store before the submit, set the chain fields
after, read the height back from the chain when the answer was lost.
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


def _row_exists(proposal_id: str) -> bool:
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT 1 FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        return row is not None
    finally:
        con.close()


class _OrderingChain:
    """Stub chain that asserts, at relay time, whether the proposal record
    already exists — the ordering fact #5127 is about."""

    def __init__(self) -> None:
        self.relayed: list[dict[str, Any]] = []
        self.record_existed_at_relay: list[bool] = []
        self.sealed_answer: dict[str, Any] | None = None

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        self.relayed.append(signed_tx)
        pid = (signed_tx.get("payload") or {}).get("proposal_id", "")
        self.record_existed_at_relay.append(_row_exists(pid))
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
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5127%'")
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


@pytest.mark.asyncio
async def test_record_exists_before_the_relay_fires(_onchain):
    """ATTACK (done-when): at the moment the PROPOSE is handed to the
    chain, the record must already be committed — a hard stop after the
    relay then leaves a recorded proposal, not a stray seal."""
    chain = _OrderingChain()
    async with _svc(chain) as svc:
        await svc.create_proposal(_body("prop_5127_order"))
    assert len(chain.relayed) == 1
    assert chain.record_existed_at_relay == [True], (
        "the relay fired before the record was committed — a hard stop in between strands the seal"
    )


@pytest.mark.asyncio
async def test_lost_answer_reads_height_back_from_chain(_onchain):
    """ATTACK (direction half): a submit whose answer was lost leaves the
    record heightless — but the PROPOSE may still seal. On read, the
    service must probe the chain and backfill height/tx_hash/voting end."""
    chain = _OrderingChain()
    _address(PRIVKEY)
    # Seed the record directly in the heightless shape a lost answer leaves.
    async with _svc(chain) as svc:
        body = _body("prop_5127_lost")
        body.pop("signed_tx")
        proposal = await svc.create_proposal(body)
        proposal.block_height = None
        proposal.tx_hash = None
        proposal.voting_ends_block = None
        await svc.session.commit()
        proposal_id = proposal.proposal_id
    assert _row_exists(proposal_id)

    # The PROPOSE did seal — the answer just never came back. #5158: the
    # read-back now verifies the seal against the record, so the answer
    # carries what the canonical view really returns for the record's own
    # PROPOSE — matching sender and voter-visible payload. (The pin's
    # surviving intent is unchanged: a legitimate lost answer heals.)
    proposer = _address(PRIVKEY)
    chain.sealed_answer = {
        "proposal_id": proposal_id,
        "tx_hash": "0xsealed",
        "block_height": 555,
        "sender": proposer,
        "original_sender": proposer,
        "executed": False,
        "payload": {
            "type": "GOVERNANCE_PROPOSE",
            "proposal_id": proposal_id,
            "proposer": proposer,
            "title": "t",
            "description": "d",
            "proposal_type": "general",
            "parameters": {},
            "execution_payload": {"action": "general"},
            "chain_id": "ait-hub",
        },
        "execution_payload": {"action": "general"},
    }
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height == 555, f"height never read back: {proposal.block_height}"
    assert proposal.tx_hash == "0xsealed"
    assert proposal.voting_ends_block is not None


@pytest.mark.asyncio
async def test_unsealed_heightless_record_stays_heightless(_onchain):
    """CONTROL: a submission that truly never sealed must NOT gain a
    height — the timelock refusal for those is deliberate."""
    chain = _OrderingChain()
    chain.sealed_answer = None  # 404 — nothing sealed
    async with _svc(chain) as svc:
        body = _body("prop_5127_unsealed")
        body.pop("signed_tx")
        proposal = await svc.create_proposal(body)
        proposal.block_height = None
        proposal.tx_hash = None
        await svc.session.commit()
        proposal_id = proposal.proposal_id
    async with _svc(chain) as svc:
        proposal = await svc.get_proposal(proposal_id)
    assert proposal is not None
    assert proposal.block_height is None


@pytest.mark.asyncio
async def test_normal_flow_still_records_chain_fields(_onchain):
    """CONTROL: the happy path is unchanged — relay once, height and
    voting_ends_block recorded."""
    chain = _OrderingChain()
    async with _svc(chain) as svc:
        proposal = await svc.create_proposal(_body("prop_5127_normal"))
    assert len(chain.relayed) == 1
    assert proposal.block_height == 777
    assert proposal.voting_ends_block == 777 + settings.voting_period_blocks


@pytest.mark.asyncio
async def test_mismatched_signed_payload_still_refuses_with_no_record(_onchain):
    """CONTROL (#5119 interaction): the reorder must not weaken refusal —
    a payload mismatch is pure verification, happens before any commit,
    and leaves NOTHING behind."""
    chain = _OrderingChain()
    body = _body("prop_5127_evil")
    evil = _signed_propose_tx("prop_5127_evil")
    evil["payload"]["title"] = "Seize the executors"
    # re-sign the mutated payload
    pk = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x")))
    message = json.dumps({k: evil[k] for k in _SIGNED_FIELDS if k in evil}, sort_keys=True, separators=(",", ":")).encode()
    evil["signature"] = pk.sign_msg_hash(keccak(message)).to_bytes().hex()
    body["signed_tx"] = evil
    async with _svc(chain) as svc:
        with pytest.raises(ValueError, match="title"):
            await svc.create_proposal(body)
    assert chain.relayed == []
    assert not _row_exists("prop_5127_evil"), "a refused proposal must leave no record"
