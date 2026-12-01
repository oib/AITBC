"""EVM readback dispute-resolution binding (#3515).

A Disputed (3) agreement only proves escrow while its dispute is
unresolved. The pre-#3515 AIPowerRental leaves status 3 after
``resolveDispute`` even though the deposit already moved — the readback
must consult ``disputes(id).resolved`` and fail a resolved dispute closed.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from aitbc.market.energy_pricing import EnergyQuote, FeeModel, SettlementRoute
from aitbc.market.evm_rental_receipt import AGREEMENT_STARTED_TOPIC0
from aitbc_shared import JobPayment
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.schemas import JobPaymentCreate

CONTRACT = "0xAIPowerRental00000000000000000000000001"
CHAIN_ID = 11155111


def _agreement_log(agreement_id: int) -> dict:
    topic1 = "0x" + agreement_id.to_bytes(32, "big").hex()
    return {
        "address": CONTRACT,
        "topics": [AGREEMENT_STARTED_TOPIC0, topic1],
        "data": "0x",
    }


def _minimal_quote() -> EnergyQuote:
    now = 1_700_000_000
    return EnergyQuote(
        domain="aitbc-energy",
        chain_id="ait-test",
        settlement_asset="AIT",
        settlement_unit_scale=10**18,
        buyer="0xBuyer0000000000000000000000000000000001",
        provider="0xProvider000000000000000000000000000001",
        job_id="job-1",
        quote_id="quote-1",
        settlement_route=SettlementRoute.EVM,
        resource_id="gpu-1",
        model_id="model-a",
        gpu_count=1,
        duration_seconds=3600,
        eur_per_kwh_scaled=10**18,
        tbp_watts=300,
        ait_per_eur_scaled=10**18,
        rate_version=1,
        rate_observed_at=now,
        rate_source_kind="test",
        profile_revision=1,
        evm_chain_id=CHAIN_ID,
        evm_contract=CONTRACT,
        fee_model=FeeModel.BUYER_PAYS_ON_TOP,
        issued_at=now,
        expires_at=now + 300,
        principal_units=10**18,
        net_energy_floor_units=10**18,
    )


def _confirm_setup(db_session: Session, quote: EnergyQuote):
    payment = JobPayment(
        job_id="job-1",
        amount=Decimal("1"),
        currency="AITBC",
        payment_method="evm",
        status="pending",
    )
    db_session.add(payment)
    db_session.commit()
    payment_data = JobPaymentCreate(
        job_id="job-1",
        amount=Decimal("1"),
        currency="AITBC",
        payment_method="evm",
        evm_tx_hash="0xabc",
        evm_agreement_id=99,
        protected=True,
    )
    receipt = {
        "status": 1,
        "to": CONTRACT.lower(),
        "chainId": CHAIN_ID,
        "log_entries": [_agreement_log(99)],
    }
    payment.meta_data = {"energy_buyer_charge_units": quote.principal_units}
    return payment, payment_data, receipt


def _readback_call(quote: EnergyQuote, *, status: int, dispute_resolved: bool | None):
    """call_contract side_effect for a status-``status`` agreement.

    ``dispute_resolved=None`` makes the disputes() call raise, simulating an
    unreadable dispute record.
    """

    def _call(contract_address, abi, function_name, args=None, block_identifier=None):
        if function_name == "getRentalAgreement":
            return [
                99,
                quote.provider,
                quote.buyer,
                quote.duration_seconds,
                quote.principal_units,
                0,
                0,
                0,
                status,
                quote.model_id,
                1,
                b"\x00" * 32,
            ]
        if function_name == "agreementQuoteDigest":
            return quote.digest_sha256()
        if function_name == "disputes":
            if dispute_resolved is None:
                raise RuntimeError("rpc down")
            return [True, quote.buyer, "", 0, dispute_resolved, 0]
        raise AssertionError(f"unexpected contract call: {function_name}")

    return _call


def _verify(payment_service: PaymentService, payment, payment_data, quote, receipt, call) -> None:
    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            with patch("aitbc.ethereum_rpc.EthereumRPCClient.call_contract", side_effect=call):
                payment_service._verify_evm_receipt(payment, payment_data, quote)


@pytest.fixture
def payment_service(db_session):
    return PaymentService(db_session)


def test_resolved_dispute_fails_closed(payment_service, db_session) -> None:
    """status=3 + disputes.resolved → the deposit already moved; the
    agreement must not confirm as still escrowed."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    with pytest.raises(HTTPException) as exc:
        _verify(payment_service, payment, payment_data, quote, receipt, _readback_call(quote, status=3, dispute_resolved=True))
    assert exc.value.status_code == 422
    assert payment.status == "failed"
    assert "dispute already resolved" in exc.value.detail


def test_unresolved_dispute_still_confirms(payment_service, db_session) -> None:
    """status=3 + unresolved dispute → deposit still held; the #3070
    rationale stands — a dispute filed before the readback must not fail
    a valid escrowed payment."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    _verify(payment_service, payment, payment_data, quote, receipt, _readback_call(quote, status=3, dispute_resolved=False))
    assert payment.status == "confirmed"


def test_dispute_read_failure_leaves_pending(payment_service, db_session) -> None:
    """An unreadable disputes() call is not a confirmation — pending."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    _verify(payment_service, payment, payment_data, quote, receipt, _readback_call(quote, status=3, dispute_resolved=None))
    assert payment.status == "pending"


def test_non_disputed_status_never_reads_disputes(payment_service, db_session) -> None:
    """Active/Completed agreements must not pay for an extra disputes() call —
    the check only fires on status 3."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    calls: list[str] = []

    def _call(contract_address, abi, function_name, args=None, block_identifier=None):
        calls.append(function_name)
        if function_name == "disputes":
            raise AssertionError("disputes must not be read for a non-Disputed status")
        return _readback_call(quote, status=1, dispute_resolved=False)(
            contract_address, abi, function_name, args, block_identifier
        )

    _verify(payment_service, payment, payment_data, quote, receipt, _call)
    assert payment.status == "confirmed"
    assert "disputes" not in calls
