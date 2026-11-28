"""
Unit conversion utilities for AIT blockchain.

The blockchain uses compute-units as the base unit (1 AIT = 36_000_000 units).
This module provides conversion functions between AIT and units for display
and transaction creation purposes.

Compute-units are an **integer** on the wire, so this is the boundary where a user's
``--amount`` becomes the number the chain settles. ``ait_to_units`` truncates the
Decimal product to an integer; callers that need a minimum positive value should
round up to 1 unit.
"""

from decimal import Decimal

UNITS_PER_AIT = 36_000_000

# Largest |AIT| ait_to_units accepts. ~10^10 x the biggest configured money
# cap (staking max 1e5 AIT), so no legitimate amount reaches it — while
# '1e500000' used to reach int() and stall the event loop for seconds
# (or die on the int->str digit limit) before callers' amount caps ran
# (#3110). Checked on the Decimal, before the int() conversion.
MAX_AIT = Decimal("1e15")

DEFAULT_TX_FEE_AIT = Decimal("0.01")
DEFAULT_TX_FEE_UNITS = int(Decimal(str(DEFAULT_TX_FEE_AIT)) * UNITS_PER_AIT)

LIQUIDITY_FEE_UNITS = UNITS_PER_AIT  # 1 AIT default for liquidity deposit/claim/withdraw


def units_to_ait(units: Decimal | float | int | str) -> Decimal:
    """Convert compute-units to AIT."""
    return Decimal(str(units)) / UNITS_PER_AIT


def units_to_token(units: Decimal | float | int | str, units_per_token: int) -> Decimal:
    """Convert settlement atomic units to whole tokens at the given scale.

    ``units_per_token`` is the quote's ``settlement_unit_scale`` —
    ``UNITS_PER_AIT`` (36_000_000) for native compute-units, ``10**18`` for
    an 18-decimal ERC-20. ``units_to_ait`` hard-codes the native scale and
    mis-converts EVM amounts by ~2.8e10 (#3068).
    """
    return Decimal(str(units)) / Decimal(units_per_token)


def ait_to_units(ait: Decimal | float | int | str) -> int:
    """Convert AIT to compute-units (for transaction creation).

    Accepts a float for callers that still hold one -- ``str()`` first, so a float's
    shortest repr is what gets parsed rather than its full binary expansion.

    Rounds to the nearest whole compute-unit with ``ROUND_HALF_UP`` instead of
    banker's rounding (``ROUND_HALF_EVEN``). Banker's rounding rounds 0.5 to
    the nearest even number, which can underpay the provider by one unit on
    amounts that land exactly on the half-unit boundary.
    """
    from decimal import ROUND_HALF_UP

    ait_dec = Decimal(str(ait))
    if not ait_dec.is_finite():
        raise ValueError(f"non-finite AIT amount: {ait!r}")
    if ait_dec.copy_abs() > MAX_AIT:
        raise ValueError(f"AIT amount out of range: {ait!r}")
    return int((ait_dec * UNITS_PER_AIT).to_integral_value(rounding=ROUND_HALF_UP))


def format_ait(units: Decimal | float | int | str) -> str:
    """Format compute-units as a human-readable AIT string.

    Whole AIT values are shown without decimals. Sub-AIT values are shown with up to
    8 decimal places and trailing zeros stripped so that very small amounts (e.g.
    a single compute-unit) remain visible.
    """
    ait = units_to_ait(units)
    if ait == int(ait):
        return f"{int(ait)} AIT"
    ait_str = f"{ait:.8f}".rstrip("0").rstrip(".")
    return f"{ait_str} AIT"
