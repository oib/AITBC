"""Withdraw-lane (AIT→ETH) env parsing, validation, and chain-id check.

#3339: the withdraw monitor used to ``int()``/``Decimal()``-parse env at
import — a malformed ``BRIDGE_WITHDRAW_POLL_INTERVAL`` crashed the whole
wallet service — and accepted non-positive depth/gas gates, NaN minimums,
and an ``ETH_NETWORK`` that was never compared with the RPC's
``eth_chainId``. Parsing lives here so ``bridge_withdraw_monitor`` stays
under the module-size ceiling:

- ``withdraw_env(strict=False)`` runs at import: a bad value logs an error
  and falls back to the documented default — import must never crash.
- ``withdraw_env(strict=True)`` / ``validate_withdraw_env()`` run at monitor
  startup, at the top of every poll, and in ``withdraw_admin`` after
  ``--env-file`` loads: the first bad value raises ``WithdrawEnvError`` and
  the lane fails closed.
- ``verify_configured_chain`` compares ``eth_chainId`` at ``ETH_RPC_URL``
  with ``ETH_NETWORK`` before the monitor starts polling.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, TypedDict

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


class WithdrawEnvError(ValueError):
    """Invalid withdraw-lane env — the lane refuses to run, the service stays up."""


NETWORK_CHAIN_IDS = {
    "mainnet": 1,
    "sepolia": 11155111,
    "goerli": 5,
    "holesky": 17000,
}


def chain_id_for_network(network: str) -> int:
    """Resolve a named or numeric ``ETH_NETWORK`` to its chain id.

    Unknown names and non-positive ids raise ``WithdrawEnvError`` — the
    withdraw lane must never silently fall back to sepolia before signing.
    """
    try:
        chain_id = int(network)
    except (TypeError, ValueError):
        chain_id = NETWORK_CHAIN_IDS.get(str(network).lower(), 0)
    if chain_id <= 0:
        raise WithdrawEnvError(f"ETH_NETWORK={network!r} is not a known network or chain id")
    return chain_id


def _env_flag(name: str, default: str = "false") -> bool:
    """Boolean env with the exchange's parsing: 1/true/yes (any case) mean on."""
    return os.getenv(name, default).lower() in ("1", "true", "yes")


def _positive_int_env(name: str, default: str) -> int:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError) as e:
        raise WithdrawEnvError(f"{name}={raw!r} is not an integer") from e
    if value <= 0:
        raise WithdrawEnvError(f"{name}={raw!r} must be positive")
    return value


def _positive_decimal_env(name: str, default: str, *, maximum: Decimal | None = None) -> Decimal:
    raw = os.getenv(name, default)
    try:
        value = Decimal(raw)
    except (ArithmeticError, TypeError, ValueError) as e:
        raise WithdrawEnvError(f"{name}={raw!r} is not a number") from e
    if not value.is_finite():
        raise WithdrawEnvError(f"{name}={raw!r} must be finite")
    if value <= 0:
        raise WithdrawEnvError(f"{name}={raw!r} must be positive")
    if maximum is not None and value > maximum:
        raise WithdrawEnvError(f"{name}={raw!r} must be <= {maximum}")
    return value


def _int_or(name: str, default: str, fallback: int, strict: bool) -> int:
    try:
        return _positive_int_env(name, default)
    except WithdrawEnvError as e:
        if strict:
            raise
        logger.error("%s — falling back to %s", e, fallback)
        return fallback


def _decimal_or(name: str, default: str, fallback: Decimal, strict: bool, *, maximum: Decimal | None = None) -> Decimal:
    try:
        return _positive_decimal_env(name, default, maximum=maximum)
    except WithdrawEnvError as e:
        if strict:
            raise
        logger.error("%s — falling back to %s", e, fallback)
        return fallback


class WithdrawEnv(TypedDict):
    """withdraw_env() result — keyed by bridge_withdraw_monitor constant name."""

    WITHDRAW_POLL_INTERVAL: int
    MIN_AIT_WITHDRAW: Decimal
    ETH_WITHDRAW_GAS_MARGIN: Decimal
    ETH_WITHDRAW_GAS_MAX: int
    ETH_RELEASE_ABSENCE_GRACE_SECONDS: int
    ETH_WITHDRAW_MIN_RESERVE: Decimal
    ETH_RELEASE_CONFIRMATIONS: int
    WITHDRAW_SEAL_DEPTH: int
    WITHDRAW_MAX_ETH_PER_TX: Decimal
    WITHDRAW_MAX_ETH_PER_DAY: Decimal
    WITHDRAW_MAX_PAYOUT_FRACTION: Decimal


def withdraw_env(strict: bool = False) -> WithdrawEnv:
    """Parse every withdraw-lane numeric env knob, keyed by constant name.

    ``strict=False`` is the import-time path: bad values log and fall back.
    ``strict=True`` is the startup/admin path: the first bad value raises.
    """
    confirmations = _int_or("BRIDGE_CONFIRMATIONS", "3", 3, strict)
    return {
        "WITHDRAW_POLL_INTERVAL": _int_or("BRIDGE_WITHDRAW_POLL_INTERVAL", "30", 30, strict),
        "MIN_AIT_WITHDRAW": _decimal_or("MIN_AIT_WITHDRAW", "0.01", Decimal("0.01"), strict),
        "ETH_WITHDRAW_GAS_MARGIN": _decimal_or("ETH_WITHDRAW_GAS_MARGIN", "1.25", Decimal("1.25"), strict),
        "ETH_WITHDRAW_GAS_MAX": _int_or("ETH_WITHDRAW_GAS_MAX", "300000", 300000, strict),
        "ETH_RELEASE_ABSENCE_GRACE_SECONDS": _int_or("ETH_RELEASE_ABSENCE_GRACE_SECONDS", "600", 600, strict),
        "ETH_WITHDRAW_MIN_RESERVE": _decimal_or("ETH_WITHDRAW_MIN_RESERVE", "0.005", Decimal("0.005"), strict),
        "ETH_RELEASE_CONFIRMATIONS": _int_or("BRIDGE_RELEASE_CONFIRMATIONS", str(confirmations), confirmations, strict),
        "WITHDRAW_SEAL_DEPTH": _int_or("BRIDGE_WITHDRAW_SEAL_DEPTH", str(confirmations), confirmations, strict),
        # #4232: the #3331 payout caps join the validated path — a typo
        # must not crash the import, non-finite/negative values must fail
        # the lane, and the fraction is bounded to (0,1] like the sell
        # lane (a fraction > 1 would silently disable the gate).
        "WITHDRAW_MAX_ETH_PER_TX": _decimal_or("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "0.05", Decimal("0.05"), strict),
        "WITHDRAW_MAX_ETH_PER_DAY": _decimal_or("BRIDGE_WITHDRAW_MAX_ETH_PER_DAY", "0.5", Decimal("0.5"), strict),
        "WITHDRAW_MAX_PAYOUT_FRACTION": _decimal_or(
            "BRIDGE_MAX_PAYOUT_FRACTION", "0.5", Decimal("0.5"), strict, maximum=Decimal("1")
        ),
    }


def validate_withdraw_env() -> None:
    """Strict-parse every withdraw-lane env knob; raise on the first bad value.

    Also validates the ``ETH_WITHDRAW_GAS`` override and that ``ETH_NETWORK``
    is a known network name or a positive numeric chain id.
    """
    withdraw_env(strict=True)
    gas_max = _positive_int_env("ETH_WITHDRAW_GAS_MAX", "300000")
    gas_override = os.getenv("ETH_WITHDRAW_GAS", "")
    if gas_override:
        try:
            gas_limit = int(gas_override)
        except ValueError as e:
            raise WithdrawEnvError(f"ETH_WITHDRAW_GAS={gas_override!r} is not an integer") from e
        if gas_limit <= 0 or gas_limit > gas_max:
            raise WithdrawEnvError(f"ETH_WITHDRAW_GAS={gas_limit} outside (0, {gas_max}]")
    network = os.getenv("ETH_NETWORK", "sepolia")
    try:
        chain_id = int(network)
    except (TypeError, ValueError):
        if str(network).lower() not in NETWORK_CHAIN_IDS:
            raise WithdrawEnvError(f"ETH_NETWORK={network!r} is not a known network or numeric chain id") from None
    else:
        if chain_id <= 0:
            raise WithdrawEnvError(f"ETH_NETWORK={network!r} resolved to non-positive chain id {chain_id}")


_PROBE_ERRORS = (RuntimeError, ValueError, TypeError, OSError)


async def verify_configured_chain(rpc_call: Any, expected_chain_id: int, network: str) -> str | None:
    """Return a fatal reason when ``eth_chainId`` disagrees with ETH_NETWORK.

    The old ``ETH_RPC_URL`` default was a mainnet endpoint while
    ``ETH_NETWORK`` defaulted to sepolia — releases would have signed for
    the wrong chain. A mismatch refuses startup; an unreachable RPC only
    warns (polls surface the outage themselves; the check re-runs on the
    next service start).
    """
    try:
        result = await rpc_call("eth_chainId", [])
        remote_chain = int(str(result), 16)
    except _PROBE_ERRORS as e:
        logger.warning("eth_chainId probe failed at startup (%s) — continuing; polls surface RPC outages", e)
        return None
    if remote_chain != expected_chain_id:
        return (
            f"ETH_RPC_URL reports chainId {remote_chain} but ETH_NETWORK={network!r} "
            f"expects {expected_chain_id} — fix ETH_RPC_URL/ETH_NETWORK"
        )
    logger.info("ETH chain id verified: %d (%s)", expected_chain_id, network)
    return None
