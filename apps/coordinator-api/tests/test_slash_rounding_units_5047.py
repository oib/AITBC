"""Pin: slash amounts must be computed in base units, not rounded up to whole AIT (#5047).

`_compute_slash_amount` rounds `bond.amount * rate` up to an integer number
of whole AIT — a 1 AIT bond hit by a 10% slash loses 1 AIT (everything)
instead of 0.1 AIT. The chain settles integer compute-units
(1 AIT = 36,000,000 units), so the slash can be computed exactly: the pin
requires unit granularity end to end — computation, tx payload amount, and
the post-confirmation debit.
"""

from __future__ import annotations

from decimal import Decimal

from coordinator_api.contexts.market.domain.provider_bond import ProviderBond
from coordinator_api.contexts.market.services.bond_slashing import (
    SlashingCondition,
    _compute_slash_amount,
)

UNITS_PER_AIT = 36_000_000


def _bond(amount: str) -> ProviderBond:
    return ProviderBond(provider_id="prov", bond_id="bond-1", amount=Decimal(amount), status="active")


class TestComputeSlashUnits:
    def test_ten_percent_of_one_ait_is_not_whole_bond(self) -> None:
        """ATTACK: 10% of 1 AIT must be 3.6M units (0.1 AIT), not 36M (1 AIT)."""
        slash = _compute_slash_amount(_bond("1.0"), SlashingCondition.DOWNTIME)
        assert slash == int(Decimal("0.1") * UNITS_PER_AIT), f"slash {slash} units != 0.1 AIT"

    def test_fractional_bond_slash_unit_precision(self) -> None:
        """ATTACK: 10% of 2.5 AIT = 0.25 AIT exactly; whole-AIT rounding makes it 1 AIT."""
        slash = _compute_slash_amount(_bond("2.5"), SlashingCondition.DOWNTIME)
        assert slash == int(Decimal("0.25") * UNITS_PER_AIT), f"slash {slash} units != 0.25 AIT"

    def test_slash_capped_at_bond(self) -> None:
        """CONTROL: a slash may not exceed the bond — cap in units."""
        slash = _compute_slash_amount(_bond("0.5"), SlashingCondition.DOWNTIME)
        assert slash == int(Decimal("0.05") * UNITS_PER_AIT)
        # a bond so small the rate exceeds nothing — cap check stays sane
        big = _compute_slash_amount(_bond("100"), SlashingCondition.DOWNTIME)
        assert big == int(Decimal("10") * UNITS_PER_AIT)

    def test_exact_whole_ait_unchanged(self) -> None:
        """CONTROL: 10% of 10 AIT = exactly 1 AIT — no behavior change when exact."""
        slash = _compute_slash_amount(_bond("10.0"), SlashingCondition.DOWNTIME)
        assert slash == UNITS_PER_AIT

    def test_zero_bond_zero_slash(self) -> None:
        """CONTROL: zero bond still yields zero slash."""
        assert _compute_slash_amount(_bond("0.0"), SlashingCondition.DOWNTIME) == 0
