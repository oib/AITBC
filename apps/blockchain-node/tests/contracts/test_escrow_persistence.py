"""
Regression tests for EscrowManager DB loading and refund route idempotency.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from aitbc.utils import ait_to_units
from fastapi import Response
from aitbc_chain.base_models import Escrow
from aitbc_chain.contracts.escrow import EscrowManager, EscrowState, create_escrow_manager
from aitbc_chain.rpc import escrow_routes
from aitbc_chain.rpc.escrow_routes import refund_escrow


# The escrow foreign keys are chain-scoped, so every record has to name its chain. This is
# the id the `escrow_engine` fixture installs as the default.
CHAIN_ID = "test"

# Valid canonical EVM addresses (0x + 40 hex chars)
BUYER = "0x11a01cb7F3C01AE8E8a992FE72fbDF3B530ccdD7"
PROVIDER = "0xEd34ECBd91d29f7E13213ba321F5E7Fc8830a450"


@pytest.fixture
def escrow_engine(monkeypatch, engine):
    """Route EscrowManager DB access to the test in-memory engine."""
    from aitbc_chain import database

    monkeypatch.setattr(database, "_default_chain_id", CHAIN_ID)
    monkeypatch.setattr(database, "_engines", {"test": engine})
    monkeypatch.setattr(database, "_session_factories", {})
    return engine


@pytest.fixture
def manager(escrow_engine) -> EscrowManager:
    """Create and install a fresh EscrowManager with the test engine."""
    from aitbc_chain.contracts import escrow

    original = escrow.escrow_manager
    mgr = create_escrow_manager()
    yield mgr
    escrow.escrow_manager = original


def _insert_escrow(session, job_id: str, released_at=None, refunded_at=None, refund_tx_hash=None):
    record = Escrow(
        job_id=job_id,
        chain_id=CHAIN_ID,
        buyer=BUYER,
        provider=PROVIDER,
        amount=ait_to_units(5),
        created_at=datetime.now(UTC),
        released_at=released_at,
        refunded_at=refunded_at,
        refund_tx_hash=refund_tx_hash,
    )
    session.add(record)
    session.commit()
    return record


@pytest.mark.unit
class TestEscrowManagerPersistence:
    """EscrowManager loads and lazy-loads persisted escrow records."""

    def test_load_from_db_loads_only_active_escrows(self, manager, session):
        """load_from_db loads active escrows and skips released/refunded ones."""
        _insert_escrow(session, "job-active-1")
        _insert_escrow(session, "job-released-1", released_at=datetime.now(UTC))
        _insert_escrow(session, "job-refunded-1", refunded_at=datetime.now(UTC))

        asyncio.run(manager.load_from_db())

        assert len(manager.escrow_contracts) == 1
        contract = list(manager.escrow_contracts.values())[0]
        assert contract.job_id == "job-active-1"
        assert contract.state == EscrowState.FUNDED
        assert contract.contract_id in manager.active_contracts

    def test_get_or_load_contract_returns_refunded_state(self, manager, session):
        """Lazy loading an already-refunded record returns a REFUNDED contract."""
        _insert_escrow(session, "job-refunded-2", refunded_at=datetime.now(UTC), refund_tx_hash="0xdeadbeef")

        contract = asyncio.run(manager.get_or_load_contract("job-refunded-2"))

        assert contract is not None
        assert contract.state == EscrowState.REFUNDED
        assert contract.refunded_amount == Decimal(5)
        expected_id = "escrow_" + hashlib.sha256(f"{BUYER}:{PROVIDER}:job-refunded-2".encode()).hexdigest()[:16]
        assert contract.contract_id == expected_id

        # Second load must return the same in-memory object.
        contract2 = asyncio.run(manager.get_or_load_contract("job-refunded-2"))
        assert contract2 is contract

    def test_get_or_load_contract_uses_ait_amount_not_compute_units(self, manager, session):
        """Loaded contract amount is in AIT (DB stores compute-units, 1 AIT = 36_000_000)."""
        _insert_escrow(session, "job-active-2")

        contract = asyncio.run(manager.get_or_load_contract("job-active-2"))

        assert contract is not None
        assert contract.amount == Decimal(5)

    def test_lazy_loaded_terminal_contracts_are_bounded(self, escrow_engine, session):
        """Read-through loading may keep terminal rows for idempotency, but not without a bound (#3821)."""
        manager = EscrowManager(terminal_cache_limit=1)
        _insert_escrow(session, "job-terminal-cache-1", refunded_at=datetime.now(UTC))
        _insert_escrow(session, "job-terminal-cache-2", refunded_at=datetime.now(UTC))

        first = asyncio.run(manager.get_or_load_contract("job-terminal-cache-1"))
        second = asyncio.run(manager.get_or_load_contract("job-terminal-cache-2"))

        assert first is not None and second is not None
        assert first.contract_id not in manager.escrow_contracts
        assert second.contract_id in manager.escrow_contracts
        assert len(manager.escrow_contracts) == 1


@pytest.mark.unit
class TestEscrowRefundRoute:
    """The /escrow/{job_id}/refund route is idempotent and updates the DB."""

    @pytest.fixture(autouse=True)
    def _settlement_keyed(self, monkeypatch):
        """Refund is settlement-signed: the route refuses on keyless nodes, so
        these tests run keyed like the settlement node."""
        monkeypatch.setattr(
            escrow_routes,
            "_ESCROW_RELEASE_PRIVATE_KEY",
            "0x2222222222222222222222222222222222222222222222222222222222222222",
        )
        monkeypatch.setattr(escrow_routes, "_GENESIS_WALLET_PRIVATE_KEY", "")
        monkeypatch.setattr(escrow_routes, "_ESCROW_RELEASE_ADDRESS", "")

    def test_refund_escrow_is_idempotent(self, manager, session):
        """Calling refund on an already-refunded contract returns the stored tx hash."""
        _insert_escrow(
            session,
            "job-route-refund-1",
            refunded_at=datetime.now(UTC),
            refund_tx_hash="0xalreadythere",
        )

        # Pre-load the refunded contract into the manager.
        asyncio.run(manager.get_or_load_contract("job-route-refund-1"))

        result = asyncio.run(refund_escrow("job-route-refund-1", {}, response=Response()))

        assert result["success"] is True
        assert result["refund_tx_hash"] == "0xalreadythere"
        assert result["message"] == "Escrow already refunded"

    def test_refund_escrow_updates_db_for_active_contract(self, manager, session, monkeypatch):
        """Refunding an active escrow updates the record with refunded_at and refund_tx_hash."""
        _insert_escrow(session, "job-route-refund-2")

        lock_row = {"tx_hash": "0xlockhash", "block_height": 10**9, "payload": {"job_id": "job-route-refund-2"}}
        monkeypatch.setattr(escrow_routes, "_find_existing_lock_tx_status", AsyncMock(return_value=(lock_row, True)))
        monkeypatch.setattr(escrow_routes, "_find_existing_lock_tx", AsyncMock(return_value=lock_row))
        monkeypatch.setattr(escrow_routes, "_find_existing_refund", AsyncMock(return_value=None))
        monkeypatch.setattr(escrow_routes, "_submit_refund_tx", AsyncMock(return_value="0xtestrefund"))
        monkeypatch.setattr(escrow_routes, "_settlement_tx_seal_state", AsyncMock(return_value="sealed"))
        # #5111: no pending counter-leg in this scenario — the probe is outside-world
        monkeypatch.setattr(escrow_routes, "_find_pending_escrow_tx", AsyncMock(return_value=None))

        result = asyncio.run(refund_escrow("job-route-refund-2", {}, response=Response()))

        assert result["success"] is True
        assert result["refund_tx_hash"].startswith("0x")
        assert result["job_id"] == "job-route-refund-2"

        record = session.get(Escrow, "job-route-refund-2")
        assert record.refunded_at is not None
        assert record.refund_tx_hash == result["refund_tx_hash"]

        contract = manager.escrow_contracts[result["contract_id"]]
        assert contract.state == EscrowState.REFUNDED

    def test_refund_escrow_defers_until_lock_seals(self, manager, session, monkeypatch):
        """No sealed ESCROW_LOCK means a 425 defer, not a mutation (S-8 gate)."""
        from fastapi import HTTPException

        _insert_escrow(session, "job-route-refund-3")

        monkeypatch.setattr(escrow_routes, "_find_existing_lock_tx_status", AsyncMock(return_value=(None, True)))
        # #5111: no pending counter-leg — the probe is outside-world for this drive
        monkeypatch.setattr(escrow_routes, "_find_pending_escrow_tx", AsyncMock(return_value=None))
        submit = AsyncMock()
        monkeypatch.setattr(escrow_routes, "_submit_refund_tx", submit)

        with pytest.raises(HTTPException) as exc:
            asyncio.run(refund_escrow("job-route-refund-3", {}, response=Response()))

        assert exc.value.status_code == 425
        submit.assert_not_called()
        record = session.get(Escrow, "job-route-refund-3")
        assert record.refunded_at is None
        assert record.refund_tx_hash is None

    def test_refund_escrow_lock_probe_failure_is_503_not_425(self, manager, session, monkeypatch):
        """A failed lock lookup is 'unknown', not 'absent': 503, no mutation (#2295)."""
        from fastapi import HTTPException

        _insert_escrow(session, "job-route-refund-4")

        monkeypatch.setattr(escrow_routes, "_find_existing_lock_tx_status", AsyncMock(return_value=(None, False)))
        submit = AsyncMock()
        monkeypatch.setattr(escrow_routes, "_submit_refund_tx", submit)

        with pytest.raises(HTTPException) as exc:
            asyncio.run(refund_escrow("job-route-refund-4", {}, response=Response()))

        assert exc.value.status_code == 503
        submit.assert_not_called()
        record = session.get(Escrow, "job-route-refund-4")
        assert record.refunded_at is None
        assert record.refund_tx_hash is None
