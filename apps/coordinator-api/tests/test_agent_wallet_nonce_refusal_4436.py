"""#4436 pins — coordinator agent-wallet nonce + refusal classification.

Three defects shared one row:

1. ``execute_transaction`` signed at the confirmed (sealed) nonce — a
   second spend while the first was pending reused its slot and the node
   refused it. The adapter now probes ``/rpc/mempool?nonce_view=true``
   and signs past the sender's pending nonces; an incomplete view or a
   probe failure refuses (ValueError → the claim is released).
2. A definite node refusal (4xx → plain ``NetworkError``) was booked as
   ``spend.ambiguous`` — the claim and ``total_spent`` leaked with no
   reconcile path. ``manager`` now releases on a 4xx-carrying error that
   is not ``AmbiguousRequestError``.
3. A 2xx without ``transaction_hash`` recorded a confirmed consume with
   an empty hash — now ``AmbiguousRequestError`` (claim kept).
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from eth_account import Account
from eth_utils import to_checksum_address
from sqlmodel import Session, select

from aitbc.exceptions import AmbiguousRequestError, NetworkError

from coordinator_api.agent_identity.wallet_adapter_enhanced import AITBCWalletAdapter
from coordinator_api.contexts.agent_identity.domain.agent_identity import (
    AgentIdentity,
    AgentSpendSession,
    AgentWallet,
    WalletAuditLog,
)
from coordinator_api.contexts.agent_identity.services.manager import AgentWalletManager
from coordinator_api.contexts.agent_identity.services.spend_session_service import SpendSessionService

AGENT = "agent-4436"
OWNER = "0x" + "11" * 20
CHAIN_ID = 1000
TO = "0x" + "22" * 20
WALLET_ADDR = "0x" + "33" * 20
ADDR = "0x" + "aa" * 20


def _complete_view(*nonces: int, sender: str = ADDR) -> dict:
    return {
        "success": True,
        "nonce_view_complete": True,
        "transactions": [
            {"type": "TRANSFER", "from": sender, "nonce": n, "tx_hash": f"0x{i:064x}"} for i, n in enumerate(nonces)
        ],
        "count": len(nonces),
    }


def _adapter(account_nonce=7, mempool_payload=None, post_payload=None):
    adapter = AITBCWalletAdapter("http://rpc.invalid")
    client = MagicMock()

    def _get(path, **kwargs):
        if "mempool" in str(path):
            return mempool_payload if mempool_payload is not None else _complete_view()
        return {"nonce": account_nonce}

    client.get.side_effect = _get
    client.post.return_value = post_payload if post_payload is not None else {"transaction_hash": "0xtx"}
    adapter._http_client = client
    return adapter, client


# ------------------------------------------------- _pending_aware_nonce


@pytest.mark.asyncio
async def test_pending_aware_nonce_empty_view_returns_sealed():
    adapter, _ = _adapter(mempool_payload=_complete_view())
    assert await adapter._pending_aware_nonce(ADDR, 7) == 7


@pytest.mark.asyncio
async def test_pending_aware_nonce_skips_occupied_slots():
    adapter, _ = _adapter(mempool_payload=_complete_view(7, 8))
    assert await adapter._pending_aware_nonce(ADDR, 7) == 9


@pytest.mark.asyncio
async def test_pending_aware_nonce_ignores_foreign_senders():
    adapter, _ = _adapter(mempool_payload=_complete_view(7, sender="0x" + "ff" * 20))
    assert await adapter._pending_aware_nonce(ADDR, 7) == 7


@pytest.mark.asyncio
async def test_pending_aware_nonce_incomplete_view_refuses():
    adapter, _ = _adapter(mempool_payload={"success": False, "nonce_view_complete": False, "transactions": []})
    with pytest.raises(ValueError, match="incomplete"):
        await adapter._pending_aware_nonce(ADDR, 7)


@pytest.mark.asyncio
async def test_pending_aware_nonce_probe_failure_refuses():
    adapter = AITBCWalletAdapter("http://rpc.invalid")
    client = MagicMock()

    def _get(path, **kwargs):
        if "mempool" in str(path):
            raise RuntimeError("mempool down")
        return {"nonce": 7}

    client.get.side_effect = _get
    adapter._http_client = client
    with pytest.raises(ValueError, match="unavailable"):
        await adapter._pending_aware_nonce(ADDR, 7)


# ------------------------------------------------- execute_transaction


@pytest.mark.asyncio
async def test_execute_signs_past_pending_nonce():
    """Account nonce 7 with a pending tx at 7 -> the new tx signs at 8."""
    acct = Account.create()
    sender = to_checksum_address(acct.address)
    adapter, client = _adapter(mempool_payload=_complete_view(7, sender=sender.lower()))
    result = await adapter.execute_transaction(
        sender,
        to_checksum_address(Account.create().address),
        Decimal("1"),
        private_key=acct.key.hex(),
    )
    assert result["transaction_hash"] == "0xtx"
    posted = client.post.call_args.kwargs["json"]
    assert posted["nonce"] == 8
    assert posted["signature"]


@pytest.mark.asyncio
async def test_execute_2xx_without_hash_is_ambiguous():
    adapter, _ = _adapter(post_payload={"ok": True})
    acct = Account.create()
    with pytest.raises(AmbiguousRequestError):
        await adapter.execute_transaction(
            to_checksum_address(acct.address),
            to_checksum_address(Account.create().address),
            Decimal("1"),
            private_key=acct.key.hex(),
        )


# ------------------------------------------------- manager release branch


@pytest.fixture
def claim_session(db_session: Session) -> Session:
    db_session.add(AgentIdentity(agent_id=AGENT, owner_address=OWNER))
    db_session.add(
        AgentWallet(
            agent_id=AGENT,
            chain_id=CHAIN_ID,
            chain_address=WALLET_ADDR,
            is_active=True,
            permissions=["wallet.execute"],
            spending_limit=Decimal("0"),
        )
    )
    db_session.commit()
    return db_session


def _manager(db_session: Session, adapter) -> AgentWalletManager:
    manager = AgentWalletManager(db_session)
    manager._get_adapter = lambda chain_id: adapter
    return manager


@pytest.fixture
def spend(claim_session: Session) -> AgentSpendSession:
    svc = SpendSessionService(claim_session)
    return svc.create_session(AGENT, OWNER, CHAIN_ID, Decimal("10"), ["wallet.execute"], None)


@pytest.mark.asyncio
async def test_node_4xx_releases_claim(claim_session, spend):
    """A definite node refusal must return the reservation — the old code
    booked it ambiguous and leaked the cap with no reconcile path."""
    inner = Exception("bad request")
    inner.response = type("R", (), {"status_code": 400})()  # type: ignore[attr-defined]
    refusal = NetworkError("POST request failed")
    refusal.__cause__ = inner

    adapter = AsyncMock()
    adapter.execute_transaction = AsyncMock(side_effect=refusal)
    manager = _manager(claim_session, adapter)

    with pytest.raises(NetworkError):
        await manager.execute_wallet_transaction(AGENT, CHAIN_ID, TO, Decimal("2.5"), {"session_id": spend.id, "ref": "ref-1"})

    row = claim_session.get(AgentSpendSession, spend.id)
    assert row.used_ait == Decimal("0")
    wallet = claim_session.exec(
        select(AgentWallet).where(AgentWallet.agent_id == AGENT, AgentWallet.chain_id == CHAIN_ID)
    ).one()
    assert wallet.total_spent == Decimal("0")
    assert wallet.transaction_count == 0
    events = [r.event for r in claim_session.exec(select(WalletAuditLog).where(WalletAuditLog.agent_id == AGENT)).all()]
    assert "spend.released" in events and "spend.ambiguous" not in events


@pytest.mark.asyncio
async def test_ambiguous_error_keeps_claim(claim_session, spend):
    adapter = AsyncMock()
    adapter.execute_transaction = AsyncMock(side_effect=AmbiguousRequestError("read timed out"))
    manager = _manager(claim_session, adapter)

    with pytest.raises(AmbiguousRequestError):
        await manager.execute_wallet_transaction(AGENT, CHAIN_ID, TO, Decimal("2.5"), {"session_id": spend.id, "ref": "ref-1"})

    row = claim_session.get(AgentSpendSession, spend.id)
    assert row.used_ait == Decimal("2.5")
    events = [r.event for r in claim_session.exec(select(WalletAuditLog).where(WalletAuditLog.agent_id == AGENT)).all()]
    assert "spend.ambiguous" in events and "spend.released" not in events


@pytest.mark.asyncio
async def test_non_4xx_network_error_stays_ambiguous(claim_session, spend):
    """Only a 4xx answer is a definite refusal — a 5xx-wrapped NetworkError
    without AmbiguousRequestError is still unknown, claim kept."""
    inner = Exception("server error")
    inner.response = type("R", (), {"status_code": 500})()  # type: ignore[attr-defined]
    err = NetworkError("POST request failed")
    err.__cause__ = inner

    adapter = AsyncMock()
    adapter.execute_transaction = AsyncMock(side_effect=err)
    manager = _manager(claim_session, adapter)

    with pytest.raises(NetworkError):
        await manager.execute_wallet_transaction(AGENT, CHAIN_ID, TO, Decimal("2.5"), {"session_id": spend.id, "ref": "ref-1"})

    row = claim_session.get(AgentSpendSession, spend.id)
    assert row.used_ait == Decimal("2.5")
    events = [r.event for r in claim_session.exec(select(WalletAuditLog).where(WalletAuditLog.agent_id == AGENT)).all()]
    assert "spend.ambiguous" in events and "spend.released" not in events


@pytest.mark.asyncio
async def test_pending_aware_nonce_scopes_probe_to_sender():
    """#4462: the nonce_view probe must ask for the sender-scoped view —
    the node judges completeness over that sender's pending set (#4446),
    so a chain-wide backlog cannot force nonce_view_complete=false and
    refuse every agent-wallet send. Older nodes ignore the param."""
    adapter, client = _adapter(mempool_payload=_complete_view())
    assert await adapter._pending_aware_nonce(ADDR, 7) == 7
    mempool_calls = [c for c in client.get.call_args_list if "mempool" in str(c.args[0] if c.args else c.kwargs)]
    assert mempool_calls, "expected a mempool probe"
    for call in mempool_calls:
        params = call.kwargs.get("params") or {}
        assert params.get("sender") == ADDR
