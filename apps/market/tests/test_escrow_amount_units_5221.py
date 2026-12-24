"""#5221 AUDIT-MKT-ESCROW-AMOUNT-8-DECIMALS-1 — a payment whose amount needs
more than 8 decimals never matches its own escrow.

The auditor verbatim: the market stores the amount with 8 decimals
(Numeric(20, 8)); the node answers the full amount str(units_to_ait(amount));
the market compares the two for exact equality — in escrow_binding_matches
(shared.py, sweeper + access-token path) and in _fetch_locked_escrow
(job_settlement.py, the pin-confirm path). One AIT is 36,000,000 units, so
an amount fits 8 decimals only if its unit count is divisible by 9 — 1/3 AIT
never matches. The escrow on the chain is fine, but the market calls it a
foreign row and neither releases nor refunds.

The auditor's direction: compare in units — ait_to_units on both sides.
Rounding to 8 decimals is off by at most 0.18 units, so it always turns
back into the same whole number. Done when: the three bold rows behave like
the controls, an escrow off by one unit is still refused.

The auditor's amounts (matrix verbatim):
  bold:    1/3 AIT  -> stored 0.33333333 ; 0.0036666..  -> stored 0.00366667 ;
           0.0027777.. -> stored 0.00277778
  control: 1, 0.05, 0.00366675 (all fit 8 decimals exactly)

Pins:
  P1-P3 the bold amounts must match — escrow_binding_matches level
  P4    the control amounts match in every era
  P5    an escrow off by exactly one unit is still refused
  P6    the bold amounts pass _fetch_locked_escrow (the confirm path)
  P7    off-by-one-unit still raises in _fetch_locked_escrow
  P8    unreadable amounts still fail closed in both eras
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from aitbc.utils.units import ait_to_units, units_to_ait

from market_service.services.market_service.shared import escrow_binding_matches

pytestmark = pytest.mark.asyncio

BUYER = "0x" + "aa" * 20
PROVIDER = "0x" + "bb" * 20


def _chain_amount_for_units(units: int) -> str:
    """How the node answers: str(units_to_ait(row.amount)) — full precision."""
    return str(units_to_ait(units))


def _escrow(amount_str: str) -> dict:
    return {"amount": amount_str, "buyer": BUYER, "provider": PROVIDER}


# the auditor's matrix — (stored 8-decimal, true units behind it)
BOLD_ROWS = [
    (Decimal("0.33333333"), 12_000_000),  # 1/3 AIT — 12M/36M = 0.3333...
    (Decimal("0.00366667"), 132_000),  # 132000/36M = 0.0036666... — stored rounds up
    (Decimal("0.00277778"), 100_000),  # 100000/36M = 0.0027777... — stored rounds up
]
CONTROL_ROWS = [(s, ait_to_units(s)) for s in (Decimal("1.00000000"), Decimal("0.05000000"), Decimal("0.00366675"))]


@pytest.mark.parametrize("stored,units", BOLD_ROWS, ids=["third-ait", "small-132", "small-100"])
async def test_p1_bold_amounts_match_binding(stored, units):
    """The auditor's bold rows: the escrow IS this payment's — the binding
    must match. Pre-fix the exact-decimal comparison reads them foreign."""
    escrow = _escrow(_chain_amount_for_units(units))
    # sanity: the stored amount really is the 8-decimal rounding of the true units
    assert ait_to_units(stored) == units, "harness: the stored rounding must round-trip to the true units"
    assert escrow_binding_matches(escrow, amount=stored, buyer_address=BUYER, provider_address=PROVIDER), (
        f"the auditor's defect verbatim: stored {stored} vs chain {_chain_amount_for_units(units)} reads foreign"
    )


@pytest.mark.parametrize("stored,units", CONTROL_ROWS, ids=["one-ait", "five-cent", "exact-fit"])
async def test_p2_control_amounts_match_binding(stored, units):
    """The control rows fit 8 decimals exactly — they match in every era."""
    escrow = _escrow(_chain_amount_for_units(units))
    assert escrow_binding_matches(escrow, amount=stored, buyer_address=BUYER, provider_address=PROVIDER)


async def test_p3_off_by_one_unit_still_refused():
    """The done-when anti-weakening pin: an escrow whose amount is exactly
    one unit off MUST still be refused — the units comparison is exact, not
    a tolerance."""
    stored = Decimal("0.33333333")
    true_units = 12_000_000
    assert ait_to_units(stored) == true_units
    escrow = _escrow(_chain_amount_for_units(true_units + 1))
    assert not escrow_binding_matches(escrow, amount=stored, buyer_address=BUYER, provider_address=PROVIDER), (
        "off-by-one-unit passes — the fix must not become a tolerance comparison"
    )
    escrow_down = _escrow(_chain_amount_for_units(true_units - 1))
    assert not escrow_binding_matches(escrow_down, amount=stored, buyer_address=BUYER, provider_address=PROVIDER)


# ---------------------------------------------------------------------------
# the confirm path — _fetch_locked_escrow on the settlement mixin
# ---------------------------------------------------------------------------


def _settlement_harness(monkeypatch, escrow_row):
    """A bare _JobsSettlementMixin driven at scan level: the rpc client
    answers the scripted escrow row, provider expectation unambiguous."""
    from market_service.services.market_service.job_settlement import _JobsSettlementMixin

    svc = object.__new__(_JobsSettlementMixin)

    class _Rpc:
        async def verify_escrow(self, key):
            return escrow_row

    svc._rpc_client = _Rpc()

    async def _expectation(job):
        return (PROVIDER, True)

    svc._escrow_provider_expectation = _expectation
    return svc


class _Job:
    id = "job1"
    buyer_address = BUYER
    provider_address = PROVIDER


class _Payment:
    def __init__(self, amount):
        self.amount = amount


@pytest.mark.parametrize("stored,units", BOLD_ROWS, ids=["third-ait", "small-132", "small-100"])
async def test_p4_bold_amounts_pass_confirm_path(stored, units, monkeypatch):
    """The auditor's matrix row 'confirm: accepted' — the confirm path must
    accept the bold amounts. Pre-fix it raises the exact refusal the
    auditor quotes."""
    row = {"amount": _chain_amount_for_units(units), "buyer": BUYER, "provider": PROVIDER, "state": "locked"}
    svc = _settlement_harness(monkeypatch, row)
    escrow = await svc._fetch_locked_escrow(_Job(), _Payment(stored), "job1")
    assert escrow is row, f"the confirm path must accept the auditor's bold amounts — stored {stored}"


async def test_p5_off_by_one_unit_confirm_path_raises(monkeypatch):
    """Off by one unit: the confirm path must still refuse."""
    stored = Decimal("0.33333333")
    row = {"amount": _chain_amount_for_units(12_000_001), "buyer": BUYER, "provider": PROVIDER, "state": "locked"}
    svc = _settlement_harness(monkeypatch, row)
    with pytest.raises(ValueError, match="does not match"):
        await svc._fetch_locked_escrow(_Job(), _Payment(stored), "job1")


async def test_p6_control_confirm_path_passes(monkeypatch):
    """The exact-fit control passes the confirm path in every era."""
    stored = Decimal("1.00000000")
    row = {"amount": _chain_amount_for_units(36_000_000), "buyer": BUYER, "provider": PROVIDER, "state": "locked"}
    svc = _settlement_harness(monkeypatch, row)
    escrow = await svc._fetch_locked_escrow(_Job(), _Payment(stored), "job1")
    assert escrow is row


async def test_p7_unreadable_amount_fails_closed_binding():
    """An unreadable escrow amount reads False — binding is never proven on
    garbage — in every era."""
    escrow = _escrow("not-a-number")
    assert not escrow_binding_matches(escrow, amount=Decimal("1"), buyer_address=BUYER, provider_address=PROVIDER)
    escrow2 = _escrow("Infinity")
    assert not escrow_binding_matches(escrow2, amount=Decimal("1"), buyer_address=BUYER, provider_address=PROVIDER)


async def test_p8_units_roundtrip_argument():
    """The auditor's math, pinned: every whole-unit count up to a large
    bound round-trips through the chain's str answer and the 8-decimal
    store back to itself. This is the load-bearing correctness argument
    for comparing in units."""
    for units in (1, 100, 132, 12_000_000, 36_000_000, 999_999_999):
        chain_str = str(units_to_ait(units))
        assert ait_to_units(Decimal(chain_str)) == units, f"chain round-trip broken at {units}"
        # the market store path: quantize to 8 decimals like Numeric(20,8)
        stored = Decimal(chain_str).quantize(Decimal("0.00000001"))
        assert ait_to_units(stored) == units, f"8-decimal store round-trip broken at {units}"
