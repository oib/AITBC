"""#3245 — create_proposal dropped ``proposer_address`` and every on-chain
PROPOSE failed while the proposal was stored ACTIVE with no block height.

``_PROPOSAL_CALLER_FIELDS`` (#2872) filters the request body before
``Proposal(**data)``, and ``proposer_address`` is not a caller field — but
``_submit_proposal_onchain`` read it back out of the same filtered dict for
both the client-signed verify and the service-signed sender check, so the
acting address was always "". Both routes bind ``proposer_id`` to the
request-signing caller, so the service now uses it as the actor.

Pin: a real client-signed GOVERNANCE_PROPOSE through ``create_proposal``
relays exactly once and records ``tx_hash``/``block_height``/
``voting_ends_block`` — the shape the CLI actually posts.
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

PRIVKEY = "0x" + "11" * 32
PROPOSAL_ID = "prop_3245_pin"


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


class _Chain:
    """Stub chain: records relayed txs, answers supply/height probes."""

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
    """The suite shares one sqlite DB — remove the rows these pins create."""
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_3245%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_3245%'")
        con.execute(
            "DELETE FROM governance_profiles WHERE user_id IN (?, ?)",
            (_address(PRIVKEY), _address("0x" + "22" * 32)),
        )
        con.commit()
    finally:
        con.close()


@pytest.fixture
def _onchain(monkeypatch):
    monkeypatch.setattr(settings, "enable_onchain_submission", True)


@pytest.mark.asyncio
async def test_create_proposal_relays_signed_tx_and_records_height(_onchain):
    chain = _Chain()
    actor = _address(PRIVKEY)
    async with _svc(chain) as svc:
        proposal = await svc.create_proposal(
            {
                # The route stamps proposer_id with the signing address and
                # leaves proposer_address in the body — the pre-fix shape.
                "proposal_id": PROPOSAL_ID,
                "proposer_id": actor,
                "proposer_address": actor,
                "title": "t",
                "description": "d",
                "proposal_type": "general",
                "signed_tx": _signed_propose_tx(PROPOSAL_ID),
            }
        )

    assert len(chain.relayed) == 1, "client-signed PROPOSE must relay exactly once"
    assert chain.relayed[0]["from"] == actor
    assert proposal.tx_hash == "0xdeadbeef"
    assert proposal.block_height == 777
    assert proposal.voting_ends_block == 777 + settings.voting_period_blocks


@pytest.mark.asyncio
async def test_create_proposal_wrong_signer_still_fails_closed(_onchain):
    """A signed_tx from a different address than the bound actor must not
    relay — the fix binds the actor, it does not bypass the check."""
    chain = _Chain()
    actor = _address("0x" + "22" * 32)
    async with _svc(chain) as svc:
        # #5119: a verification failure now REFUSES the creation — strictly
        # stronger than the pre-#5119 shape this pin originally recorded
        # (swallowed as a submission failure, row stored with no height).
        with pytest.raises(ValueError, match="acting address"):
            await svc.create_proposal(
                {
                    "proposal_id": PROPOSAL_ID + "_bad",
                    "proposer_id": actor,
                    "proposer_address": actor,
                    "title": "t",
                    "description": "d",
                    "proposal_type": "general",
                    "signed_tx": _signed_propose_tx(PROPOSAL_ID + "_bad"),
                }
            )

    assert chain.relayed == []
