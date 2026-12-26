"""Chain-recorded validator deactivation markers — the shared read primitive (#5318).

The ``ValidatorDeactivation`` table is consensus-critical chain state: rows
are written by the on-chain apply when a VALIDATOR_DEACTIVATE transaction
seals, so every node that imported the same history holds the same rows.
Both the consensus engine (maker side) and the import validator (receiver
side) need the strict-era certificate quorum derived from one and the same
list — the configured validator set minus the removals the chain itself
recorded — or the maker saves blocks every receiver refuses (#5318).

This module is deliberately a leaf: it imports models only, so consensus,
state and sync code can all use it without import cycles. The read is NOT
gated on ``consensus_chain_slashing_enabled`` — that flag is migration
scaffolding for the legacy selection paths, while the strict certificate
contract is itself the deliberate arming, and the chain's own apply reads
the same table ungated.
"""

from __future__ import annotations

from aitbc.crypto.signature_recovery import canonical_address

from .base_models import ValidatorDeactivation
from .logger import get_logger

logger = get_logger(__name__)


def read_validator_deactivation_markers(session, chain_id: str, upto_height: int | None) -> frozenset[str]:
    """Canonical addresses of validators with a deactivation marker at or
    below ``upto_height`` — the parent-state view a block at
    ``upto_height + 1`` builds on. ``None`` reads all markers regardless of
    height. Never raises: a read failure resolves to the empty set (the
    quorum then sizes at the full configured set — the fail-safe direction:
    more votes required, never fewer) and logs the error."""
    from sqlmodel import select

    try:
        rows = session.exec(
            select(ValidatorDeactivation.validator_address, ValidatorDeactivation.block_height).where(
                ValidatorDeactivation.chain_id == chain_id
            )
        ).all()
    # availability over crash: the fail-safe direction is the larger quorum
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to read validator_deactivation for %s: %s", chain_id, exc)
        return frozenset()
    # The table holds at most one row per validator — filter heights in
    # Python rather than fighting SQLModel's Optional-column typing.
    return frozenset(
        canonical_address(addr) for addr, height in rows if upto_height is None or height is None or height <= upto_height
    )


def read_validator_deactivation_markers_strict(session, chain_id: str, upto_height: int | None) -> frozenset[str]:
    """Raising variant of ``read_validator_deactivation_markers`` (#5335).

    The never-raise contract is correct for quorum sizing — empty means the
    full configured set, more votes required, never fewer. It is wrong where
    the caller must distinguish "nobody was removed" from "the read failed":
    the strict-era turn list and the pre-vote state probe fail closed on an
    unreadable marker table, and a swallowed error reads as "no removals" —
    the removed validator is then dealt turns and the probe waves through
    what it was built to refuse. Same query, same height semantics; read
    errors propagate to the caller, whose injected-vs-production split
    decides refuse-vs-degrade.
    """
    from sqlmodel import select

    rows = session.exec(
        select(ValidatorDeactivation.validator_address, ValidatorDeactivation.block_height).where(
            ValidatorDeactivation.chain_id == chain_id
        )
    ).all()
    return frozenset(
        canonical_address(addr) for addr, height in rows if upto_height is None or height is None or height <= upto_height
    )


def configured_validator_addresses() -> frozenset[str]:
    """The canonical addresses configured in ``settings.validator_set`` —
    the deployment-uniform membership source both sides of the strict
    certificate contract derive from (#5318). Empty/malformed configuration
    resolves to the empty set (the caller's fallback semantics decide what
    that means; #842 already treats a malformed list as empty rather than
    as 'no enforcement')."""
    import json

    from .config import settings

    validator_set = getattr(settings, "validator_set", "")
    if not validator_set:
        return frozenset()
    try:
        return frozenset(canonical_address(v.get("address", "")) for v in json.loads(validator_set) if v.get("address"))
    except (ValueError, TypeError, AttributeError) as exc:
        logger.warning("VALIDATOR_SET failed to parse (%s) — treating as empty", exc)
        return frozenset()
