"""Regression pins for AUDIT-CC-ESCROW-VOID-ROW-LATE-SEAL-1 (#5004)."""

import time
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_hash
from aitbc.market.energy_pricing import EnergyProfile, EnergyQuote, EnergyRate, SettlementRoute, build_minimum_quote
from aitbc.utils import units_to_ait
from aitbc_chain.base_models import Escrow, Transaction
from aitbc_chain.contracts.escrow import EscrowManager
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import escrow_routes as er
import aitbc_chain.database as chain_database

CHAIN = "ait-testchain.local"
JOB = "job-void-late-seal-5004"
BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
NODE_WALLET = "0x" + "99" * 20
DEAD_LOCK_HASH = "0x" + "cd" * 32
LATE_LOCK_HASH = "0x" + "ab" * 32
RELEASE_HASH = "0x" + "ef" * 32
AMOUNT_UNITS = 360_000
AMOUNT_AIT = "0.01"
OPERATOR_KEY = "0x" + "11" * 32  # throwaway test constant
OPERATOR = derive_ethereum_address(OPERATOR_KEY)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    session = Session(engine)

    @contextmanager
    def scope():
        yield session

    mgr = EscrowManager()
    monkeypatch.setattr(er, "session_scope", scope)
    monkeypatch.setattr(chain_database, "session_scope", scope)
    monkeypatch.setattr(er, "_NODE_WALLET", NODE_WALLET)
    monkeypatch.setattr(er, "get_escrow_manager", lambda: mgr)
    monkeypatch.setattr(er, "_require_settlement_signing", lambda *_args: None)
    monkeypatch.setattr(er, "_settlement_signing_ready", lambda: True)
    monkeypatch.setattr(er, "backfill_settlement_legs", MagicMock(return_value=False))
    monkeypatch.setattr(er, "_ensure_lock_sealed", AsyncMock())
    monkeypatch.setattr(er, "_refuse_v2_lock", AsyncMock())
    monkeypatch.setattr(er, "_submit_payment_tx", AsyncMock(return_value=RELEASE_HASH))
    monkeypatch.setattr(er, "_submit_receipt_claim_tx", AsyncMock(return_value=None))
    monkeypatch.setattr(er, "_settlement_tx_seal_state", AsyncMock(return_value="sealed"))
    # #5111: these revival drives carry no pending counter-leg — the probe is outside-world
    monkeypatch.setattr(er, "_find_pending_escrow_tx", AsyncMock(return_value=None))
    yield type("Env", (), {"session": session, "scope": scope, "mgr": mgr})
    session.close()


def lock_response(*, amount_units: int = AMOUNT_UNITS, payload_extra: dict | None = None) -> dict:
    return {
        "tx_hash": LATE_LOCK_HASH,
        "sender": BUYER,
        "recipient": NODE_WALLET,
        "value": amount_units,
        "type": "ESCROW_LOCK",
        "status": "confirmed",
        "block_height": 42,
        "payload": {"action": "escrow_lock", "job_id": JOB, "provider": PROVIDER, **(payload_extra or {})},
    }


def protected_quote() -> EnergyQuote:
    """A valid operator-signed native-settlement quote for this test escrow."""
    now = int(time.time())
    quote = build_minimum_quote(
        profile=EnergyProfile(
            resource_id="gpu-test",
            provider=PROVIDER,
            model_id="model-test",
            tbp_watts=165,
            eur_per_kwh_scaled=3 * 10**17,
            enabled=True,
            revision=3,
        ),
        rate=EnergyRate(
            ait_per_eur_scaled=4 * 10**18,
            version=5,
            observed_at=now,
            submitted_at=now,
            source_kind="operator_reference",
            enabled=True,
        ),
        buyer=BUYER,
        job_id=JOB,
        quote_id="quote-void-late-seal-5004",
        domain="aitbc.energy.quote.v1",
        chain_id=CHAIN,
        settlement_asset="AITBC",
        settlement_unit_scale=36_000_000,
        settlement_route=SettlementRoute.NATIVE,
        gpu_count=1,
        duration_seconds=3600,
        operator_address=OPERATOR,
        fee_basis_points=250,
    )
    signature_hex = sign_transaction_hash(quote.digest_sha256().hex(), OPERATOR_KEY)
    return quote.with_operator_signature(
        operator_address=OPERATOR,
        operator_signature=bytes.fromhex(signature_hex.removeprefix("0x")),
    )


def write_void_row_and_late_lock(
    env,
    *,
    amount_units: int = AMOUNT_UNITS,
    row_extra: dict | None = None,
    payload_extra: dict | None = None,
) -> None:
    row = Escrow(
        job_id=JOB,
        chain_id=CHAIN,
        buyer=BUYER,
        provider=PROVIDER,
        amount=amount_units,
        status="void",
        lock_tx_hash=DEAD_LOCK_HASH,
        created_at=datetime(2026, 12, 22, tzinfo=UTC),
        **(row_extra or {}),
    )
    tx = Transaction(
        chain_id=CHAIN,
        tx_hash=LATE_LOCK_HASH,
        sender=BUYER,
        recipient=NODE_WALLET,
        payload={"action": "escrow_lock", "job_id": JOB, "provider": PROVIDER, **(payload_extra or {})},
        created_at=datetime(2026, 12, 22, tzinfo=UTC),
        value=amount_units,
        type="ESCROW_LOCK",
        status="confirmed",
        block_height=42,
    )
    env.session.add(row)
    env.session.add(tx)
    env.session.commit()


@pytest.mark.asyncio
async def test_late_seal_create_retry_revives_void_row_and_release_pays(env, monkeypatch):
    """The auditor's S5 shape: void row, late-sealed lock, create retry, then release."""
    write_void_row_and_late_lock(env)
    monkeypatch.setattr(er, "_find_existing_lock", AsyncMock(return_value=LATE_LOCK_HASH))
    monkeypatch.setattr(er, "_find_existing_lock_tx", AsyncMock(return_value=lock_response()))

    create_result = await er.create_escrow({"job_id": JOB, "buyer": BUYER, "provider": PROVIDER, "amount": AMOUNT_AIT})

    assert create_result["success"] is True
    assert create_result["duplicate"] is True
    row = env.session.get(Escrow, JOB)
    assert row.status == "locked"
    assert row.lock_tx_hash == LATE_LOCK_HASH

    release_result = await er.release_escrow(JOB, {}, Response())

    assert release_result["success"] is True
    assert release_result["tx_hash"] == RELEASE_HASH
    er._submit_payment_tx.assert_awaited_once()
    assert er._submit_payment_tx.await_args.args[2] == Decimal("0.00975")
    row = env.session.get(Escrow, JOB)
    assert row.status == "released"
    assert row.released_at is not None


@pytest.mark.asyncio
async def test_protected_void_row_heals_signed_terms_before_revival(env, monkeypatch):
    """A rebuilt protected row can revive only after the supplied quote proves its terms."""
    quote = protected_quote()
    energy_payload = {
        "energy_quote_id": quote.quote_id,
        "energy_quote_digest": quote.digest_sha256().hex(),
        "settlement_route": quote.settlement_route.value,
        "settlement_asset": quote.settlement_asset,
        "settlement_unit_scale": quote.settlement_unit_scale,
    }
    write_void_row_and_late_lock(
        env,
        amount_units=quote.principal_units,
        row_extra={"protected": True},
        payload_extra=energy_payload,
    )
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", OPERATOR)
    monkeypatch.setattr(er, "_find_existing_lock", AsyncMock(return_value=LATE_LOCK_HASH))
    monkeypatch.setattr(
        er,
        "_find_existing_lock_tx",
        AsyncMock(return_value=lock_response(amount_units=quote.principal_units, payload_extra=energy_payload)),
    )

    result = await er.create_escrow(
        {
            "job_id": JOB,
            "buyer": BUYER,
            "provider": PROVIDER,
            "amount": str(units_to_ait(quote.principal_units)),
            "energy_quote": quote.to_dict(include_signature=True),
        }
    )

    assert result["success"] is True
    row = env.session.get(Escrow, JOB)
    assert row.status == "locked"
    assert row.lock_tx_hash == LATE_LOCK_HASH
    assert row.energy_quote_digest == quote.digest_sha256().hex()
    assert row.energy_provider_credit_units is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["amount", "buyer", "provider", "energy"])
async def test_void_row_create_retry_without_matching_lock_stays_void(env, monkeypatch, mismatch):
    """A same-job lock with the wrong binding must not resurrect the void row."""
    write_void_row_and_late_lock(env)
    wrong = lock_response()
    if mismatch == "amount":
        wrong["value"] = AMOUNT_UNITS - 1
    elif mismatch == "buyer":
        wrong["sender"] = "0x" + "11" * 20
    elif mismatch == "provider":
        wrong["payload"] = {**wrong["payload"], "provider": "0x" + "22" * 20}
    else:
        wrong["payload"] = {**wrong["payload"], "energy_quote_digest": "ab" * 32}
    monkeypatch.setattr(er, "_find_existing_lock", AsyncMock(return_value=LATE_LOCK_HASH))
    monkeypatch.setattr(er, "_find_existing_lock_tx", AsyncMock(return_value=wrong))

    result = await er.create_escrow({"job_id": JOB, "buyer": BUYER, "provider": PROVIDER, "amount": AMOUNT_AIT})

    assert result["success"] is True
    row = env.session.get(Escrow, JOB)
    assert row.status == "void"
    assert row.lock_tx_hash == DEAD_LOCK_HASH
