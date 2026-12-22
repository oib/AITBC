"""Regression pins for AUDIT-CC-ESCROW-REBUILD-DROPS-PROTECTION-1 (#5002).

A protected escrow whose row is rebuilt from the sealed ESCROW_LOCK must not
silently revert to the default fee and metered-release rules. The lock payload
carries only the quote id/digest, so recovery is a two-step invariant: mark the
row protected even while its terms are missing, then restore the terms only
from a supplied quote whose operator signature verifies and whose digest matches
the funded lock payload.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

import aitbc_chain.database as database
import aitbc_chain.rpc.escrow_routes as er
from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_hash
from aitbc.market.energy_pricing import EnergyProfile, EnergyQuote, EnergyRate, SettlementRoute, build_minimum_quote
from aitbc.utils import units_to_ait
from aitbc_chain.base_models import Escrow, Transaction
from aitbc_chain.contracts.escrow import EscrowManager
from aitbc_chain.metadata import chain_metadata

CHAIN_ID = "ait-testchain.local"
NODE_WALLET = "0x" + "c" * 40
BUYER = "0x" + "b" * 40
PROVIDER = "0x" + "a" * 40
OPERATOR_KEY = "0x" + "11" * 32  # throwaway test constant
OPERATOR = derive_ethereum_address(OPERATOR_KEY)
JOB_ID = "job-rebuild-protected-5002"
LOCK_HASH = "0x" + "cd" * 32


def quote_for(bps: int, *, quote_id: str = "quote-5002", rate_age_seconds: int = 0) -> EnergyQuote:
    """A valid operator-signed protected quote at the requested fee rate."""
    now = int(time.time())
    rate_observed = now - rate_age_seconds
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
            observed_at=rate_observed,
            submitted_at=rate_observed,
            source_kind="operator_reference",
            enabled=True,
        ),
        buyer=BUYER,
        job_id=JOB_ID,
        quote_id=quote_id,
        domain="aitbc.energy.quote.v1",
        chain_id=CHAIN_ID,
        settlement_asset="AITBC",
        settlement_unit_scale=36_000_000,
        settlement_route=SettlementRoute.NATIVE,
        gpu_count=1,
        duration_seconds=3600,
        operator_address=OPERATOR,
        fee_basis_points=bps,
    )
    signature_hex = sign_transaction_hash(quote.digest_sha256().hex(), OPERATOR_KEY)
    return quote.with_operator_signature(
        operator_address=OPERATOR,
        operator_signature=bytes.fromhex(signature_hex.removeprefix("0x")),
    )


def body_for(quote: EnergyQuote) -> dict:
    amount = units_to_ait(quote.principal_units)
    lock_tx, _ = er._build_lock_tx(
        JOB_ID,
        BUYER,
        PROVIDER,
        amount,
        nonce=0,
        energy_quote_id=quote.quote_id,
        energy_quote_digest=quote.digest_sha256().hex(),
        settlement_route=quote.settlement_route.value,
        settlement_asset=quote.settlement_asset,
        settlement_unit_scale=quote.settlement_unit_scale,
    )
    lock_tx["signature"] = "0x" + "ab" * 65
    return {
        "job_id": JOB_ID,
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": str(amount),
        "energy_quote": quote.to_dict(include_signature=True),
        "lock_tx": lock_tx,
    }


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)

    @contextmanager
    def scope(*_args, **_kwargs):
        with Session(engine) as session:
            yield session

    mgr = EscrowManager()
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", OPERATOR)
    monkeypatch.setattr(er, "_NODE_WALLET", NODE_WALLET)
    monkeypatch.setattr(er, "_chain_id", lambda: CHAIN_ID)
    monkeypatch.setattr(er, "session_scope", scope)
    monkeypatch.setattr(database, "session_scope", scope)
    monkeypatch.setattr(er, "get_escrow_manager", lambda: mgr)
    monkeypatch.setattr(er, "_require_settlement_signing", lambda *_args: None)
    monkeypatch.setattr(er, "_settlement_signing_ready", lambda: True)
    for name in ("_ensure_lock_sealed", "_refuse_v2_lock"):
        monkeypatch.setattr(er, name, AsyncMock())
    monkeypatch.setattr(er, "_pending_identical_lock_hash", AsyncMock(return_value=None))
    monkeypatch.setattr(er, "_submit_or_adopt_lock", AsyncMock(return_value=LOCK_HASH))
    monkeypatch.setattr(er, "_submit_receipt_claim_tx", AsyncMock(return_value=None))
    monkeypatch.setattr(er, "_settlement_tx_seal_state", AsyncMock(return_value="sealed"))
    monkeypatch.setattr(er, "_submit_payment_tx", AsyncMock(return_value="0xrelease"))
    monkeypatch.setattr(er, "_existing_settlement_tx_hash", AsyncMock(return_value=None))
    monkeypatch.setattr(er, "_find_existing_refund", AsyncMock(return_value=None))
    response = MagicMock(status_code=200)
    response.json.return_value = {"transactions": []}
    monkeypatch.setattr(er.SharedHttpClient, "get", AsyncMock(return_value=response))
    return MagicMock(scope=scope, mgr=mgr, mp=monkeypatch)


def seal_lock(env, quote: EnergyQuote, body: dict) -> None:
    with env.scope() as session:
        session.add(
            Transaction(
                chain_id=CHAIN_ID,
                tx_hash=LOCK_HASH,
                sender=BUYER,
                recipient=NODE_WALLET,
                type="ESCROW_LOCK",
                value=quote.principal_units,
                status="confirmed",
                block_height=10,
                created_at=datetime.now(UTC),
                payload=body["lock_tx"]["payload"],
            )
        )
        session.commit()


def escrow_row(env) -> Escrow | None:
    with env.scope() as session:
        return session.get(Escrow, JOB_ID)


async def create_with_path(env, bps: int, path: str) -> EnergyQuote:
    """Drive the create failure/recovery path, ending with a sealed lock and no healed row."""
    quote = quote_for(bps)
    body = body_for(quote)
    env.mp.setattr(er, "_find_existing_lock", AsyncMock(return_value=None))
    if path == "intact":
        seal_lock(env, quote, body)
        env.mp.setattr(er, "_find_existing_lock_tx", AsyncMock(return_value={**body["lock_tx"], "tx_hash": LOCK_HASH}))
        assert (await er.create_escrow(body))["success"]
        return quote
    if path == "failover":
        seal_lock(env, quote, body)
        return quote
    if path == "seal_race":
        # The real funding verifier probes sealed state twice; the lock seals
        # between those probes, so the first create answers 425 and drops state.
        async def seal_between_probes(_job_id):
            seal_lock(env, quote, body)
            return None

        env.mp.setattr(er, "_find_existing_lock_tx", seal_between_probes)
        with pytest.raises(HTTPException) as exc_info:
            await er.create_escrow(body)
        assert exc_info.value.status_code == 425
    elif path in ("row_write_fails", "row_write_fails_same_process"):
        seal_lock(env, quote, body)
        env.mp.setattr(er, "_find_existing_lock_tx", AsyncMock(return_value={**body["lock_tx"], "tx_hash": LOCK_HASH}))
        real_persist = er._persist_escrow_row_sync
        env.mp.setattr(er, "_persist_escrow_row_sync", MagicMock(side_effect=RuntimeError("db locked")))
        with pytest.raises(HTTPException) as exc_info:
            await er.create_escrow(body)
        assert exc_info.value.status_code == 500
        env.mp.setattr(er, "_persist_escrow_row_sync", real_persist)
        if path == "row_write_fails":
            # Another worker/restart: the protected in-memory contract is gone.
            env.mgr.escrow_contracts.clear()
            env.mgr.active_contracts.clear()
    else:
        raise AssertionError(f"unknown path {path}")

    assert escrow_row(env) is None
    if path != "failover" and path != "row_write_fails_same_process":
        env.mp.setattr(er, "_find_existing_lock", AsyncMock(return_value=LOCK_HASH))
        retry = await er.create_escrow(body)
        assert retry["success"] and retry["duplicate"]
    return quote


def release_request(quote: EnergyQuote, *, metered_half: bool = False, include_quote: bool = True) -> dict:
    request = {}
    if include_quote:
        request["energy_quote"] = quote.to_dict(include_signature=True)
    if metered_half:
        request["amount"] = str(units_to_ait(quote.principal_units // 2))
    return request


def quoted_credit(quote: EnergyQuote) -> int:
    return quote.principal_units - (quote.principal_units * quote.fee_basis_points) // 10000


def paid_units() -> int:
    return er.ait_to_units(er._submit_payment_tx.await_args.args[2])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["intact", "seal_race", "row_write_fails", "failover"])
@pytest.mark.parametrize("metered_half", [False, True])
async def test_rebuilt_row_stays_protected_and_pays_quoted_credit(env, path, metered_half):
    """Every rebuild path pays the frozen 100 bps credit; a metered amount is ignored."""
    quote = await create_with_path(env, 100, path)
    result = await er.release_escrow(
        JOB_ID,
        release_request(quote, metered_half=metered_half),
        Response(),
    )

    assert result["success"] is True
    row = escrow_row(env)
    assert row is not None
    assert row.protected is True
    assert row.energy_quote_id == quote.quote_id
    assert row.energy_quote_digest == quote.digest_sha256().hex()
    assert row.energy_fee_basis_points == 100
    assert row.energy_provider_credit_units == quoted_credit(quote)
    assert paid_units() == quoted_credit(quote)


@pytest.mark.asyncio
async def test_legacy_unprotected_rebuilt_row_is_repaired_from_the_lock(env):
    """A row already written by the defective rebuilder is not beyond recovery."""
    quote = await create_with_path(env, 100, "intact")
    with env.scope() as session:
        row = session.get(Escrow, JOB_ID)
        row.protected = False
        row.energy_quote_snapshot = None
        row.energy_quote_id = None
        row.energy_quote_digest = None
        row.energy_settlement_route = None
        row.energy_settlement_asset = None
        row.energy_settlement_unit_scale = None
        row.energy_net_floor_units = None
        row.energy_provider_credit_units = None
        row.energy_fee_basis_points = None
        row.fee_bps = 250
        session.add(row)
        session.commit()
    env.mgr.escrow_contracts.clear()
    env.mgr.active_contracts.clear()

    with pytest.raises(HTTPException) as exc_info:
        await er.release_escrow(JOB_ID, release_request(quote, include_quote=False), Response())
    assert exc_info.value.status_code == 409
    assert er._submit_payment_tx.await_count == 0

    result = await er.release_escrow(JOB_ID, release_request(quote, metered_half=True), Response())
    assert result["success"] is True
    assert paid_units() == quoted_credit(quote)
    row = escrow_row(env)
    assert row is not None
    assert row.protected is True
    assert row.energy_fee_basis_points == 100


@pytest.mark.asyncio
async def test_missing_terms_refuse_release_without_a_quote(env):
    """A protected-but-terms-missing rebuild fails closed; it must not fall back to 250 bps."""
    quote = await create_with_path(env, 100, "seal_race")
    # Drop the healed row and cached contract, then rebuild once more with no quote.
    with env.scope() as session:
        row = session.get(Escrow, JOB_ID)
        session.delete(row)
        session.commit()
    env.mgr.escrow_contracts.clear()
    env.mgr.active_contracts.clear()

    with pytest.raises(HTTPException) as exc_info:
        await er.release_escrow(JOB_ID, {}, Response())

    assert exc_info.value.status_code == 409
    assert er._submit_payment_tx.await_count == 0
    row = escrow_row(env)
    assert row is not None
    assert row.protected is True
    assert row.energy_quote_digest == quote.digest_sha256().hex()
    assert row.energy_provider_credit_units is None
    assert row.energy_fee_basis_points is None


@pytest.mark.asyncio
async def test_same_process_row_loss_does_not_defeat_the_guard_on_retry(env):
    """The first quoteless release refuses; the second cannot rebuild into an unprotected payout."""
    quote = await create_with_path(env, 100, "row_write_fails_same_process")

    with pytest.raises(HTTPException) as exc_info:
        await er.release_escrow(JOB_ID, {}, Response())
    assert exc_info.value.status_code == 409
    assert er._submit_payment_tx.await_count == 0

    # The pre-fix guard evicted the protected cache entry on the first refusal;
    # the second quoteless release is the exact retry that rebuilt unprotected
    # and paid. It must fail closed too, not merely fail once.
    with pytest.raises(HTTPException) as second_exc:
        await er.release_escrow(JOB_ID, {}, Response())
    assert second_exc.value.status_code == 409
    assert er._submit_payment_tx.await_count == 0

    result = await er.release_escrow(JOB_ID, release_request(quote, metered_half=True), Response())
    assert result["success"] is True
    assert paid_units() == quoted_credit(quote)
    row = escrow_row(env)
    assert row is not None and row.protected is True


@pytest.mark.asyncio
async def test_create_retry_without_the_quote_does_not_write_default_terms(env):
    """The idempotent create path cannot ignore protection merely because the retry omitted the quote."""
    quote = quote_for(100)
    body = body_for(quote)
    env.mp.setattr(er, "_find_existing_lock", AsyncMock(return_value=None))

    async def seal_between_probes(_job_id):
        seal_lock(env, quote, body)
        return None

    env.mp.setattr(er, "_find_existing_lock_tx", seal_between_probes)
    with pytest.raises(HTTPException) as exc_info:
        await er.create_escrow(body)
    assert exc_info.value.status_code == 425

    env.mp.setattr(er, "_find_existing_lock", AsyncMock(return_value=LOCK_HASH))
    quoteless = {key: value for key, value in body.items() if key != "energy_quote"}
    with pytest.raises(HTTPException) as retry_exc:
        await er.create_escrow(quoteless)

    assert retry_exc.value.status_code == 409
    row = escrow_row(env)
    assert row is not None
    assert row.protected is True
    assert row.energy_quote_digest == quote.digest_sha256().hex()
    assert row.energy_provider_credit_units is None
    assert row.energy_fee_basis_points is None


@pytest.mark.asyncio
async def test_digest_mismatching_operator_signed_quote_cannot_heal_terms(env):
    """A valid operator signature is not enough: the digest must match the funded lock payload."""
    quote = await create_with_path(env, 100, "seal_race")
    other_quote = quote_for(100, quote_id="quote-5002-other")
    with env.scope() as session:
        row = session.get(Escrow, JOB_ID)
        session.delete(row)
        session.commit()
    env.mgr.escrow_contracts.clear()
    env.mgr.active_contracts.clear()

    with pytest.raises(HTTPException) as exc_info:
        await er.release_escrow(JOB_ID, release_request(other_quote), Response())

    assert exc_info.value.status_code == 400
    assert "digest" in exc_info.value.detail
    assert er._submit_payment_tx.await_count == 0
    row = escrow_row(env)
    assert row is not None
    assert row.energy_quote_digest == quote.digest_sha256().hex()
    assert row.energy_provider_credit_units is None


@pytest.mark.asyncio
async def test_operator_signature_invalid_quote_cannot_heal_terms(env):
    """Digest/id matching is not enough either: the operator attestation itself must verify."""
    quote = await create_with_path(env, 100, "seal_race")
    bad_quote = quote.with_operator_signature(
        operator_address=OPERATOR,
        operator_signature=b"\x00" * 65,
    )
    with env.scope() as session:
        row = session.get(Escrow, JOB_ID)
        session.delete(row)
        session.commit()
    env.mgr.escrow_contracts.clear()
    env.mgr.active_contracts.clear()

    with pytest.raises(HTTPException) as exc_info:
        await er.release_escrow(JOB_ID, release_request(bad_quote), Response())

    assert exc_info.value.status_code == 422
    assert "operator signature" in exc_info.value.detail
    assert er._submit_payment_tx.await_count == 0
    row = escrow_row(env)
    assert row is not None
    assert row.energy_provider_credit_units is None


@pytest.mark.asyncio
async def test_funded_quote_healing_skips_the_rate_age_gate(env, monkeypatch):
    """The funded-lock recovery path does not re-impose the funding-time rate freshness window."""
    monkeypatch.setenv("ENERGY_MAX_RATE_AGE_SECONDS", "1")
    quote = quote_for(100, rate_age_seconds=3600)
    body = body_for(quote)
    seal_lock(env, quote, body)

    result = await er.release_escrow(JOB_ID, release_request(quote), Response())

    assert result["success"] is True
    assert paid_units() == quoted_credit(quote)
