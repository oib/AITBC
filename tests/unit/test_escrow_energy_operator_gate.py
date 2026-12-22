"""The chain node's escrow funding gate must reject self-attested energy quotes.

``POST /escrow/create`` on the blockchain node evaluates a protected energy
quote with ``evaluate_quote(quote, profile=quote.to_profile(),
rate=quote.to_rate())``. Those two arguments are derived from the quote itself,
so every profile/rate cross-check inside ``evaluate_quote`` is tautologically
satisfied and the energy floor is whatever ``tbp_watts`` and
``eur_per_kwh_scaled`` the caller embedded. Unlike the coordinator's funding
path, this route had no operator-signature check at all.

These tests cover the guard that closes that gap: the exact predicate
``escrow_routes.create_escrow`` applies before calling ``evaluate_quote``.

Since #4380 the gate fails closed: an unset ``ENERGY_OPERATOR_ADDRESS``
refuses the protected create with 503 rather than skipping the check —
a self-attested quote can no longer fund an escrow just because the
operator address was never configured. Setting the variable arms the
signature check; the coordinator's ``settings.energy_operator_address``
gate reads the same variable.

Replacing ``to_profile()``/``to_rate()`` with an authoritative oracle read is a
separate change; a valid signature makes the embedded terms *attributable*, it
does not make them *correct*.
"""

from __future__ import annotations

import time

import pytest

from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_hash
from aitbc.market.energy_pricing import (
    EnergyProfile,
    EnergyQuote,
    EnergyRate,
    SettlementRoute,
    build_minimum_quote,
)
from aitbc_chain.rpc.escrow_routes import _energy_operator_address

TARIFF_SCALED = 300_000_000_000_000_000  # 0.30 EUR/kWh * 10**18
RATE_SCALED = 4_000_000_000_000_000_000  # 4.00 AIT/EUR * 10**18
NATIVE_SCALE = 36_000_000

OPERATOR_KEY = "0x" + "11" * 32
ATTACKER_KEY = "0x" + "22" * 32


def _sign(quote: EnergyQuote, private_key: str) -> EnergyQuote:
    """Attach a real secp256k1 operator signature over the quote digest."""
    signature_hex = sign_transaction_hash(quote.digest_sha256().hex(), private_key)
    return quote.with_operator_signature(
        operator_address=derive_ethereum_address(private_key),
        operator_signature=bytes.fromhex(signature_hex.removeprefix("0x")),
    )


@pytest.fixture
def unsigned_quote() -> EnergyQuote:
    now = int(time.time())
    profile = EnergyProfile(
        resource_id="gpu-rtx4060ti-node2-001",
        provider="0x" + "a" * 40,
        model_id="rtx-4060-ti",
        tbp_watts=165,
        eur_per_kwh_scaled=TARIFF_SCALED,
        enabled=True,
        revision=3,
    )
    rate = EnergyRate(
        ait_per_eur_scaled=RATE_SCALED,
        version=7,
        observed_at=now,
        submitted_at=now,
        source_kind="operator_reference",
        enabled=True,
    )
    return build_minimum_quote(
        profile=profile,
        rate=rate,
        buyer="0x" + "b" * 40,
        job_id="job-test-001",
        quote_id="quote-test-001",
        domain="aitbc.energy.quote.v1",
        chain_id="ait-testchain.local",
        settlement_asset="AITBC",
        settlement_unit_scale=NATIVE_SCALE,
        settlement_route=SettlementRoute.NATIVE,
        gpu_count=1,
        duration_seconds=3600,
        operator_address=derive_ethereum_address(OPERATOR_KEY),
    )


def _gate_rejects(quote: EnergyQuote) -> bool:
    """Apply the guard's predicate exactly as ``create_escrow`` applies it.

    #4380: unset operator address refuses (503 at the route); a set address
    refuses any quote whose signature does not recover to it (422).
    """
    operator = _energy_operator_address()
    return not operator or not quote.verify_operator_signature(operator)


def test_address_unset_by_default(monkeypatch) -> None:
    """With no configured operator the accessor is empty, so the gate is off."""
    monkeypatch.delenv("ENERGY_OPERATOR_ADDRESS", raising=False)
    assert _energy_operator_address() == ""


def test_address_is_read_per_call(monkeypatch) -> None:
    """The accessor reads the environment per call, not once at import."""
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", "  0xAbCdEf  ")
    assert _energy_operator_address() == "0xAbCdEf"


def test_unsigned_quote_rejected_when_address_unset(monkeypatch, unsigned_quote) -> None:
    """#4380: unset ENERGY_OPERATOR_ADDRESS refuses — the check is no longer skipped."""
    monkeypatch.delenv("ENERGY_OPERATOR_ADDRESS", raising=False)
    assert unsigned_quote.operator_signature is None
    assert _gate_rejects(unsigned_quote)


def test_unsigned_quote_rejected_when_gate_enabled(monkeypatch, unsigned_quote) -> None:
    """A quote the caller minted with no operator signature is refused."""
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    assert _gate_rejects(unsigned_quote)


def test_quote_signed_by_wrong_key_rejected(monkeypatch, unsigned_quote) -> None:
    """A signature from any key other than the configured operator is refused."""
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    forged = _sign(unsigned_quote, ATTACKER_KEY)
    assert forged.operator_signature is not None
    assert _gate_rejects(forged)


def test_operator_signed_quote_accepted(monkeypatch, unsigned_quote) -> None:
    """A quote signed by the configured operator passes the gate."""
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    signed = _sign(unsigned_quote, OPERATOR_KEY)
    assert not _gate_rejects(signed)


def test_breakdown_refuses_503_when_operator_unset(monkeypatch, unsigned_quote) -> None:
    """#4380: the route helper fails closed — 503, not a skipped check."""
    from fastapi import HTTPException

    from aitbc_chain.rpc import escrow_routes as routes

    monkeypatch.delenv("ENERGY_OPERATOR_ADDRESS", raising=False)
    with pytest.raises(HTTPException) as excinfo:
        routes._approved_energy_quote_breakdown(unsigned_quote, 86400)
    assert excinfo.value.status_code == 503
    assert "ENERGY_OPERATOR_ADDRESS" in excinfo.value.detail


def test_breakdown_refuses_422_on_bad_signature(monkeypatch, unsigned_quote) -> None:
    """Configured operator + unsigned/forged quote still refuses at 422."""
    from fastapi import HTTPException

    from aitbc_chain.rpc import escrow_routes as routes

    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    with pytest.raises(HTTPException) as excinfo:
        routes._approved_energy_quote_breakdown(unsigned_quote, 86400)
    assert excinfo.value.status_code == 422


def test_breakdown_accepts_operator_signed_quote(monkeypatch, unsigned_quote) -> None:
    """Configured operator + valid signature reaches the funding evaluation."""
    from aitbc_chain.rpc import escrow_routes as routes

    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    signed = _sign(unsigned_quote, OPERATOR_KEY)
    breakdown = routes._approved_energy_quote_breakdown(signed, 86400)
    assert breakdown is not None


def test_tampering_after_signing_is_rejected(monkeypatch, unsigned_quote) -> None:
    """Lowering the energy floor after signing invalidates the signature.

    This is the attack the gate exists to stop: the signature covers the
    digest, and the digest covers ``tbp_watts`` and ``eur_per_kwh_scaled``.
    """
    monkeypatch.setenv("ENERGY_OPERATOR_ADDRESS", derive_ethereum_address(OPERATOR_KEY))
    signed = _sign(unsigned_quote, OPERATOR_KEY)
    assert not _gate_rejects(signed)

    from dataclasses import replace

    tampered = replace(signed, tbp_watts=1, net_energy_floor_units=1, principal_units=1)
    assert tampered.digest_sha256() != signed.digest_sha256()
    assert _gate_rejects(tampered)


def test_route_actually_applies_the_gate() -> None:
    """``create_escrow`` must reach the guard, not just have it available.

    The tests above mirror the guard's predicate rather than driving the route,
    which needs a database, an RPC API key and a reachable hub. That mirror
    would keep passing if someone deleted the check from the route, so this
    asserts the call chain itself is still there. Since the c901 split the
    gate lives two helpers down: create_escrow → _create_energy_kwargs →
    _approved_energy_quote_breakdown (#4252).
    """
    import inspect

    from aitbc_chain.rpc import escrow_routes as routes

    route_source = inspect.getsource(routes.create_escrow)
    assert "_create_energy_kwargs(" in route_source

    kwargs_source = inspect.getsource(routes._create_energy_kwargs)
    assert "_approved_energy_quote_breakdown(" in kwargs_source

    gate_source = inspect.getsource(routes._approved_energy_quote_breakdown)
    assert "_verify_energy_quote_operator_signature(" in gate_source
    # The guard must run before the funding evaluation, not after it.
    assert gate_source.index("_verify_energy_quote_operator_signature(") < gate_source.index("evaluate_quote(")

    signature_source = inspect.getsource(routes._verify_energy_quote_operator_signature)
    assert "_energy_operator_address()" in signature_source
    assert "verify_operator_signature" in signature_source
    # #4380: the unset-operator branch must refuse before the signature check.
    assert "status_code=503" in signature_source
    assert signature_source.index("status_code=503") < signature_source.index("verify_operator_signature")
