"""PaymentService EVM receipt agreement binding (#1785)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from aitbc.market.energy_pricing import FeeModel, SettlementRoute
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


def _minimal_quote():
    from aitbc.market.energy_pricing import EnergyQuote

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


@pytest.fixture
def payment_service(db_session):
    return PaymentService(db_session)


def test_verify_receipt_binds_agreement_id(payment_service, db_session, evm_rental_readback) -> None:
    payment = JobPayment(
        job_id="job-1",
        amount=Decimal("1"),
        currency="AITBC",
        payment_method="evm",
        status="pending",
    )
    db_session.add(payment)
    db_session.commit()
    quote = _minimal_quote()
    quote = _minimal_quote()
    payment.meta_data = {"energy_buyer_charge_units": quote.principal_units}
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
    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            # #3070 CRIT-1: confirmation also requires the agreement readback
            # to match the signed quote (provider/consumer/duration/price/
            # model/digest).
            with evm_rental_readback(quote, agreement_id=99):
                payment_service._verify_evm_receipt(payment, payment_data, quote)
    assert payment.status == "confirmed"


def test_verify_receipt_rejects_mismatched_agreement(payment_service, db_session) -> None:
    payment = JobPayment(job_id="job-1", amount=Decimal("1"), currency="AITBC", payment_method="evm")
    db_session.add(payment)
    db_session.commit()
    quote = _minimal_quote()
    payment_data = JobPaymentCreate(
        job_id="job-1",
        amount=Decimal("1"),
        evm_tx_hash="0xabc",
        evm_agreement_id=99,
    )
    receipt = {
        "status": 1,
        "to": CONTRACT.lower(),
        "chainId": CHAIN_ID,
        "log_entries": [_agreement_log(100)],
    }
    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            with pytest.raises(HTTPException) as exc:
                payment_service._verify_evm_receipt(payment, payment_data, quote)
    assert exc.value.status_code == 422
    assert payment.status == "failed"


def test_verify_receipt_rejects_missing_agreement_log(payment_service, db_session) -> None:
    payment = JobPayment(job_id="job-1", amount=Decimal("1"), currency="AITBC", payment_method="evm")
    db_session.add(payment)
    db_session.commit()
    quote = _minimal_quote()
    payment_data = JobPaymentCreate(
        job_id="job-1",
        amount=Decimal("1"),
        evm_tx_hash="0xabc",
        evm_agreement_id=1,
    )
    receipt = {"status": 1, "to": CONTRACT.lower(), "chainId": CHAIN_ID, "log_entries": []}
    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            with pytest.raises(HTTPException):
                payment_service._verify_evm_receipt(payment, payment_data, quote)
    assert payment.status == "failed"


# ---------------------------------------------------------------------------
# #3070 CRIT-1: agreement readback binds receipt -> quote terms
# ---------------------------------------------------------------------------


def _confirm_setup(db_session, quote):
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
    # Respin #3070: confirmation requires the funding meta the create path
    # always stamps — agreement total (price + platform fee) must equal it.
    payment.meta_data = {"energy_buyer_charge_units": quote.principal_units}
    return payment, payment_data, receipt


def _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback):
    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            with readback:
                payment_service._verify_evm_receipt(payment, payment_data, quote)


def test_readback_dust_agreement_fails(payment_service, db_session, evm_rental_readback) -> None:
    """The CRIT-1 exploit shape: a tiny agreement naming the same provider
    must not confirm — price/digest mismatch fails the payment."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99, price=1, digest=b"\x11" * 32)
    with pytest.raises(HTTPException) as exc:
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert exc.value.status_code == 422
    assert payment.status == "failed"
    assert "does not match the signed quote" in exc.value.detail


def test_readback_foreign_provider_fails(payment_service, db_session, evm_rental_readback) -> None:
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99, provider="0xSomeoneElse0000000000000000000001")
    with pytest.raises(HTTPException):
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert payment.status == "failed"


def test_readback_wrong_buyer_fails(payment_service, db_session, evm_rental_readback) -> None:
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99, consumer="0xNotTheBuyer0000000000000000000001")
    with pytest.raises(HTTPException):
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert payment.status == "failed"


def test_readback_unreadable_leaves_pending(payment_service, db_session, evm_rental_readback) -> None:
    """A contract without the hardened view (or any RPC read failure) must
    never confirm — the payment stays pending for the sweeper."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)

    def _boom(contract_address, abi, function_name, args=None, block_identifier=None):
        raise RuntimeError("rpc down")

    with patch("coordinator_api.contexts.payments.services.payments.settings") as mock_settings:
        mock_settings.eth_rpc_url = "http://127.0.0.1:8545"
        mock_settings.energy_pricing_chain_id = CHAIN_ID
        with patch("aitbc.ethereum_rpc.EthereumRPCClient.get_transaction_receipt", return_value=receipt):
            with patch("aitbc.ethereum_rpc.EthereumRPCClient.call_contract", side_effect=_boom):
                payment_service._verify_evm_receipt(payment, payment_data, quote)
    assert payment.status == "pending"


# ---------------------------------------------------------------------------
# Respin #3070: Disputed is a funded status; absent required fields fail closed
# ---------------------------------------------------------------------------


def test_readback_disputed_agreement_confirms(payment_service, db_session, evm_rental_readback) -> None:
    """RentalStatus.Disputed (3) proves funding — disputeRental requires
    Active, so a dispute filed between startRental and the readback must not
    fail a valid escrowed payment."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99, status=3)
    _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert payment.status == "confirmed"


def test_readback_missing_buyer_charge_fails(payment_service, db_session, evm_rental_readback) -> None:
    """No ``energy_buyer_charge_units`` in payment meta → the agreement total
    cannot be bound to the quote → fail closed, not a silent pass."""
    quote = _minimal_quote()
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    payment.meta_data = {}
    readback = evm_rental_readback(quote, agreement_id=99)
    with pytest.raises(HTTPException) as exc:
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert exc.value.status_code == 422
    assert payment.status == "failed"
    assert "energy_buyer_charge_units" in exc.value.detail


def test_readback_missing_quote_provider_fails(payment_service, db_session, evm_rental_readback) -> None:
    """A quote with no provider cannot bind the agreement's provider field —
    absent required field is a mismatch, never a skip."""
    from dataclasses import replace

    quote = replace(_minimal_quote(), provider="")
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99)
    with pytest.raises(HTTPException):
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert payment.status == "failed"


def test_readback_missing_buyer_fails(payment_service, db_session, evm_rental_readback) -> None:
    """Neither ``payment_data.buyer_address`` nor ``quote.buyer`` → the
    agreement's consumer field cannot be bound → fail closed."""
    from dataclasses import replace

    quote = replace(_minimal_quote(), buyer="")
    payment, payment_data, receipt = _confirm_setup(db_session, quote)
    readback = evm_rental_readback(quote, agreement_id=99)
    with pytest.raises(HTTPException):
        _verify_with_readback(payment_service, payment, payment_data, quote, receipt, readback)
    assert payment.status == "failed"
