"""Coordinator API router for provider performance bonds."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError
from aitbc.rate_limiting import rate_limit
from aitbc.utils.units import units_to_ait
from ....auth import AdminDep, require_auth
from ....storage import get_session
from ....utils.ownership import caller_identities, is_admin, provider_denied_detail
from ...blockchain.services.blockchain import BlockchainService
from ..domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    _default_bond_min_amount,
    is_provider_eligible,
    projected_bond_status,
    reconcile_provider_bond,
    stage_bond_projection,
    suspension_event_id,
)
from ...infrastructure.domain.miner import Miner
from ...payments.provider_binding import miner_wallet_address
from ..services.bond_wallet_proof import issue_bond_challenge, verify_bond_wallet_proof
from aitbc.crypto.signature_recovery import canonical_address

logger = get_logger(__name__)
router = APIRouter(prefix="/market", tags=["market-bonds"])


class BondCreate(BaseModel):
    bond_id: str = Field(default_factory=lambda: "")
    amount: str | int | Decimal = Field(default="0.0")
    # #4782: None means "not sent" — a rebind/top-up preserves the stored
    # bar instead of resetting it to the global floor. An explicit value is
    # still floor-raised and persisted.
    required_amount: str | int | Decimal | None = Field(default=None)
    # #1967: proof that the caller controls the provider's registered wallet.
    # Issued by POST .../bonds/challenge; single-use, 300s TTL.
    challenge_nonce: str = Field(default="")
    wallet_signature: str = Field(default="")


class BondChallengeResponse(BaseModel):
    nonce: str
    message: str
    wallet_address: str
    expires_in: int


class BondResponse(BaseModel):
    id: str
    provider_id: str
    bond_id: str | None = None
    status: str
    amount: str
    required_amount: str
    meta: dict[str, Any]
    created_at: str
    updated_at: str

    class Config:
        from_attributes = True


class BondStatusResponse(BaseModel):
    provider_id: str
    eligible: bool
    status: str
    amount: str
    required_amount: str
    bond_id: str | None = None


class BondAction(BaseModel):
    reason: str | None = None


class BondSuspension(BaseModel):
    bond_id: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=255)


def _provider_accessible(session: Session, user: dict[str, Any], provider_id: str) -> bool:
    """Whether the caller may act on ``provider_id``'s bond (#1881).

    provider_id is a Miner.id: a miner-role JWT carries it as ``sub``; a
    wallet-authenticated operator matches through the miner's registered
    payout wallet or their own wallets. Admin bypasses; everything else
    fails closed.
    """
    if is_admin(user):
        return True
    identities = caller_identities(session, user)
    if str(provider_id).lower() in identities:
        return True
    miner = session.get(Miner, provider_id)
    wallet = miner_wallet_address(miner) if miner is not None else None
    if not wallet:
        return False
    return canonical_address(wallet).lower() in identities


def _require_provider_access(session: Session, user: dict[str, Any], provider_id: str) -> None:
    if not _provider_accessible(session, user, provider_id):
        # #4625: name the expected owner — "not the provider owner" left
        # operators guessing which id/credential the route wanted.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=provider_denied_detail(session, provider_id))


def _bond_for_rebind(session: Session, provider_id: str, bond_id: str) -> ProviderBond | None:
    """#2245/#2966: guard re-binding and return the provider's bond row.

    A liquidated ``bond_id`` identical to the request is terminal — the same
    on-chain bond cannot reactivate it. Any *live* suspension on the
    provider's rows blocks rebinding entirely: swapping to a fresh lock
    would bypass the governance review the suspension is waiting on.
    Stale suspension meta on a terminal row is inert — ``suspension_event_id``
    only reports ACTIVE/LOCKED/SHORTFALL rows — so a genuinely new verified
    lock can still replace a dead bond.
    """
    prior = session.exec(select(ProviderBond).where(ProviderBond.provider_id == provider_id)).all()
    if any(b.status == ProviderBondStatus.LIQUIDATED.value and b.bond_id == bond_id for b in prior):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"bond {bond_id} is liquidated for provider {provider_id}; the same "
                "on-chain bond cannot reactivate it — submit a new BOND_LOCK under a "
                "new bond_id or resolve the slash appeal via governance"
            ),
        )
    if any(suspension_event_id(b) for b in prior):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="bond eligibility is suspended; resolve the appeal before rebinding",
        )
    return prior[0] if prior else None


def _to_decimal(value: str | float | int | Decimal | None) -> Decimal:
    if value is None:
        return Decimal("0.0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _commit_bond_projection(session: Session, bond: ProviderBond, **values: Any) -> ProviderBond:
    """Commit a staged bond-projection write; 409 + rollback when the row moved.

    ``stage_bond_projection`` guards on the id/bond_id/updated_at snapshot —
    a suspension, slash or rebind committed while this request was in flight
    fails the compare-and-swap instead of being overwritten.
    """
    if not stage_bond_projection(session, bond, **values):
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="bond changed while the request was in flight; retry",
        )
    session.commit()
    session.refresh(bond)
    return bond


def _persist_verified_binding(
    session: Session,
    bond: ProviderBond,
    *,
    bond_id: str,
    wallet: str,
    amount: Decimal,
    required_amount: Decimal,
    entry: dict[str, Any],
) -> ProviderBond:
    """Atomically re-project an existing bond row onto a verified chain binding.

    Status follows the existing ACTIVE/PENDING floor rule. Meta keeps every
    prior audit key; only keys made stale by the new binding are dropped —
    ``suspension_event_id`` when the bound ``bond_id`` changed or the row was
    terminal (a fresh verified lock must never inherit a dead suspension
    flag). The ``chain_verified_at`` reconcile cache is always cleared so
    the first dispatch after create/rebind re-verifies on-chain rather than
    trusting a stale stamp; then the fresh authoritative chain fields are
    written.
    """
    now = datetime.now(UTC)
    bond_status = ProviderBondStatus.ACTIVE if amount >= required_amount else ProviderBondStatus.PENDING
    meta = dict(bond.meta or {})
    if bond.bond_id != bond_id or bond.status in _TERMINAL_BOND_STATUSES:
        meta.pop("suspension_event_id", None)
    meta.pop("chain_verified_at", None)
    meta.update(
        {
            "chain_bond_id": bond_id,
            "chain_provider": wallet,
            "chain_amount_units": int(entry.get("amount") or 0),
            "chain_status": entry.get("status"),
            # #5044: the entry is verified right here — capture its lock end so
            # a fresh bond carries coverage evidence from creation rather than
            # waiting on the first dispatch reconcile.
            "chain_locked_until": entry.get("locked_until"),
            "verified_at": now.isoformat(),
        }
    )
    return _commit_bond_projection(
        session,
        bond,
        bond_id=bond_id,
        status=bond_status.value,
        amount=amount,
        required_amount=required_amount,
        meta=meta,
    )


def _bond_response(bond: ProviderBond) -> BondResponse:
    return BondResponse(
        id=bond.id,
        provider_id=bond.provider_id,
        bond_id=bond.bond_id or None,
        status=projected_bond_status(bond),
        amount=str(bond.amount),
        required_amount=str(bond.required_amount),
        meta=bond.meta or {},
        created_at=bond.created_at.isoformat() if bond.created_at else "",
        updated_at=bond.updated_at.isoformat() if bond.updated_at else "",
    )


def _verified_active_chain_entry(wallet: str, bond_id: str) -> dict[str, Any]:
    """Return the provider's on-chain ``active`` bond entry, or raise.

    502 when the chain cannot be consulted, 400 when ``bond_id`` is absent
    from the provider's listing or is not ``active`` — both are verification
    failures the caller surfaces unchanged.
    """
    try:
        chain = BlockchainService().list_provider_bonds(wallet)
    except AITBCError as e:
        logger.warning("bond %s chain verification failed: %s", bond_id, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="could not verify bond against chain state",
        ) from e
    entry: dict[str, Any] | None = next(
        (b for b in chain.get("bonds", []) if str(b.get("bond_id")) == bond_id),
        None,
    )
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"bond {bond_id} is not an on-chain bond of this provider",
        )
    if entry.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"on-chain bond {bond_id} is {entry.get('status')}, not active",
        )
    return entry


@router.post("/providers/{provider_id}/bonds", summary="Create or update a provider bond")
@rate_limit(rate=20, per=60)
def create_bond(
    request: Request,
    provider_id: str,
    body: BondCreate,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondResponse:
    """Create or top-up a provider performance bond record.

    #1915: the record is a projection of VERIFIED chain state, not a
    self-declaration. ``bond_id`` must name an ``active`` on-chain bond the
    chain attributes to the provider's registered wallet; ``amount`` and
    ``status`` derive from that chain record (the body's ``amount`` is
    ignored). ``required_amount`` is raised to the global floor if the
    caller supplies a smaller value, and the bond is left ``PENDING`` until
    the chain-verified amount meets that floor. An omitted ``required_amount``
    preserves the stored bar on rebind/top-up (#4782); a supplied one is
    floor-raised and persisted.

    #1967: non-admin callers must also prove control of the provider's
    registered wallet — ``challenge_nonce`` + ``wallet_signature`` from
    ``POST .../bonds/challenge`` — and a ``bond_id`` may back only one
    provider (409 on a cross-provider claim).
    """
    _require_provider_access(session, user, provider_id)
    bond_id = (body.bond_id or "").strip()
    if not bond_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="bond_id is required: bonds activate only from a verified on-chain BOND_LOCK record",
        )
    miner = session.get(Miner, provider_id)
    wallet = miner_wallet_address(miner) if miner is not None else None
    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="provider has no registered wallet address; cannot bind an on-chain bond",
        )
    # #1967: the registered wallet is self-declared at miner registration —
    # prove key control before letting it claim an on-chain bond. Admin
    # bypasses, matching _require_provider_access; everyone else must post a
    # fresh single-use challenge signature.
    if not is_admin(user) and not verify_bond_wallet_proof(provider_id, wallet, body.challenge_nonce, body.wallet_signature):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid or expired bond wallet proof: request a challenge and sign it with the provider wallet",
        )
    # #1967: a chain bond_id may back exactly one provider — otherwise two
    # miners could share one on-chain bond. "" stays allowed: bondless
    # lock/release rows use it.
    claimed = session.exec(
        select(ProviderBond).where(
            ProviderBond.bond_id == bond_id,
            ProviderBond.provider_id != provider_id,
        )
    ).first()
    if claimed is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"bond {bond_id} is already bound to provider {claimed.provider_id}",
        )
    # #2245/#2966: a liquidated bond must not resurrect by re-verifying the
    # same on-chain binding, and a live suspension must not be bypassed by
    # swapping in a fresh lock — both guards run before the chain read, and
    # the returned row is the snapshot the persist below is CAS-guarded on.
    snapshot = _bond_for_rebind(session, provider_id, bond_id)
    entry = _verified_active_chain_entry(wallet, bond_id)
    amount = units_to_ait(int(entry.get("amount") or 0))
    floor = _default_bond_min_amount()
    if body.required_amount is None:
        # #4782: absent means keep the stored bar — `aitbc bond top-up` never
        # sends one, and silently lowering required_amount weakens the slash
        # guarantee without the provider's knowledge. A fresh row (or a
        # legacy zero) still takes the floor.
        stored = snapshot.required_amount if snapshot is not None else None
        required_amount = max(stored or Decimal("0"), floor)
    else:
        required_amount = max(_to_decimal(body.required_amount), floor)
    try:
        if snapshot is not None:
            bond = _persist_verified_binding(
                session,
                snapshot,
                bond_id=bond_id,
                wallet=wallet,
                amount=amount,
                required_amount=required_amount,
                entry=entry,
            )
        else:
            now = datetime.now(UTC)
            bond_status = ProviderBondStatus.ACTIVE if amount >= required_amount else ProviderBondStatus.PENDING
            bond = ProviderBond(
                provider_id=provider_id,
                bond_id=bond_id,
                status=bond_status.value,
                amount=amount,
                required_amount=required_amount,
                meta={
                    "chain_bond_id": bond_id,
                    "chain_provider": wallet,
                    "chain_amount_units": int(entry.get("amount") or 0),
                    "chain_status": entry.get("status"),
                    "verified_at": now.isoformat(),
                },
            )
            session.add(bond)
            session.commit()
            session.refresh(bond)
    except IntegrityError as e:
        # #1967: the partial unique index on bond_id is the race-safe backstop
        # for the pre-check above — two concurrent creates for different
        # providers must not both land.
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"bond {bond_id} is already bound to another provider",
        ) from e
    return _bond_response(bond)


@router.post("/providers/{provider_id}/bonds/challenge", summary="Issue a bond wallet-ownership challenge")
@rate_limit(rate=20, per=60)
def create_bond_challenge(
    request: Request,
    provider_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondChallengeResponse:
    """Issue a single-use nonce the provider wallet must sign (#1967).

    Returns the canonical message to sign; post the nonce and resulting
    EIP-191 signature as ``challenge_nonce``/``wallet_signature`` on
    ``POST .../bonds``. The nonce is bound to this provider and its
    registered wallet, expires after 300s, and burns on first use.
    """
    _require_provider_access(session, user, provider_id)
    miner = session.get(Miner, provider_id)
    wallet = miner_wallet_address(miner) if miner is not None else None
    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="provider has no registered wallet address; cannot bind an on-chain bond",
        )
    try:
        challenge = issue_bond_challenge(provider_id, wallet)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e)) from e
    return BondChallengeResponse(**challenge)


@router.get("/providers/{provider_id}/eligibility", summary="Check provider bond eligibility")
def get_eligibility(
    request: Request,
    provider_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondStatusResponse:
    """Return whether a provider is eligible for high-value jobs."""
    statement = select(ProviderBond).where(ProviderBond.provider_id == provider_id)
    bond = session.exec(statement).first()
    if bond is not None:
        # #1926: best-effort chain refresh — this is a read path, not a
        # money-moving decision, so the local answer stands when the chain
        # can't be consulted.
        reconcile_provider_bond(session, provider_id)
        bond = session.exec(statement).first()
    if bond is None:
        return BondStatusResponse(
            provider_id=provider_id,
            eligible=False,
            status=ProviderBondStatus.PENDING.value,
            amount="0",
            required_amount="0",
            bond_id=None,
        )
    return BondStatusResponse(
        provider_id=provider_id,
        eligible=is_provider_eligible(session, provider_id),
        status=projected_bond_status(bond),
        amount=str(bond.amount),
        required_amount=str(bond.required_amount),
        bond_id=bond.bond_id or None,
    )


@router.get("/bonds/{bond_id}", summary="Get a bond record by ID")
def get_bond_by_id(
    request: Request,
    bond_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondResponse:
    """Return a single bond record."""
    bond = session.get(ProviderBond, bond_id)
    if bond is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bond not found")
    return _bond_response(bond)


# #2245: terminal bond states must not re-enter the active lifecycle through
# the local lock/release bookkeeping endpoints — those carry no chain
# verification, so a liquidated/released bond could be flipped back to
# ACTIVE (lock then release) without any new on-chain lock.
_TERMINAL_BOND_STATUSES = frozenset({ProviderBondStatus.LIQUIDATED.value, ProviderBondStatus.RELEASED.value})


def _require_existing_bond(session: Session, provider_id: str, action: str) -> ProviderBond:
    """#2359: bond transitions act on an existing bond row.

    ``set_provider_bond_status`` upserts, so without this check a lock,
    release, or slash against a provider with no bond created a ghost row.
    """
    bond = session.exec(select(ProviderBond).where(ProviderBond.provider_id == provider_id)).first()
    if bond is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"provider {provider_id} has no bond to {action}",
        )
    return bond


def _require_lockable_bond(bond: ProviderBond, action: str) -> None:
    """#2245/#2966: only ACTIVE/LOCKED bonds accept local lock bookkeeping.

    PENDING and SHORTFALL rows sit below the required floor — letting them
    lock and release back to ACTIVE would launder an underfunded bond past
    the floor check — and terminal rows must never re-enter the lifecycle
    without a fresh verified on-chain lock.
    """
    if bond.status not in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"provider {bond.provider_id} bond is {bond.status}; {action} requires an active or locked bond"),
        )


@router.post("/providers/{provider_id}/bonds/lock", summary="Lock a provider bond")
@rate_limit(rate=20, per=60)
def lock_bond(
    request: Request,
    provider_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondResponse:
    """Lock a provider's bond while a high-value job is in flight."""
    _require_provider_access(session, user, provider_id)
    bond = _require_existing_bond(session, provider_id, "lock")
    _require_lockable_bond(bond, "lock")
    bond = _commit_bond_projection(session, bond, status=ProviderBondStatus.LOCKED.value)
    return _bond_response(bond)


@router.post("/providers/{provider_id}/bonds/release", summary="Release a locked provider bond")
@rate_limit(rate=20, per=60)
def release_bond(
    request: Request,
    provider_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondResponse:
    """Release a locked bond back to active status."""
    _require_provider_access(session, user, provider_id)
    bond = _require_existing_bond(session, provider_id, "release")
    _require_lockable_bond(bond, "release")
    bond = _commit_bond_projection(session, bond, status=ProviderBondStatus.ACTIVE.value)
    return _bond_response(bond)


@router.post("/providers/{provider_id}/bonds/suspend", summary="Suspend eligibility without moving bond funds")
@rate_limit(rate=20, per=60)
def suspend_bond(
    request: Request,
    provider_id: str,
    body: BondSuspension,
    session: Annotated[Session, Depends(get_session)],
    user: AdminDep,
) -> BondResponse:
    """Suspend a provider's bond eligibility pending governance review (#2966).

    Admin-only and local-only: the suspension is a meta flag
    (``suspension_event_id`` plus audit fields) overlaid on the stored
    ACTIVE/LOCKED status — never a ``ProviderBond.status`` — so the automatic
    slasher still selects the bond and in-flight violations stay punishable.
    No RPC and no funds move; ``is_provider_eligible`` reports False and the
    API projects ``status: "suspended"`` until a matching accepted slash
    appeal lifts the flag. Rebinding cannot bypass a live suspension while
    the original bond remains active; once it reconciles to a terminal
    state a genuinely new verified lock may replace it — that never
    resolves or reactivates the old bond.
    """
    bond = _require_existing_bond(session, provider_id, "suspend")
    if bond.bond_id != body.bond_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="bond_id does not match the provider's current bond",
        )
    meta = bond.meta or {}
    if not meta.get("chain_provider"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="bond has no verified chain provider to suspend",
        )
    if bond.status not in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"bond is {bond.status}; only active/locked bonds can be suspended",
        )
    if suspension_event_id(bond):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="bond eligibility is already suspended",
        )
    suspended_meta = {
        **meta,
        "suspension_event_id": f"bs_{uuid4().hex}",
        "suspended_at": datetime.now(UTC).isoformat(),
        "suspended_by": str(user["sub"]),
        "suspension_reason": body.reason,
    }
    bond = _commit_bond_projection(session, bond, meta=suspended_meta)
    return _bond_response(bond)


@router.post("/providers/{provider_id}/bonds/slash", summary="Manual bond slashing unavailable", deprecated=True)
@rate_limit(rate=20, per=60)
def slash_bond(
    request: Request,
    provider_id: str,
    body: BondAction,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[dict[str, Any], Depends(require_auth)],
) -> BondResponse:
    """Refuse manual slashes; the admin suspension + appeal workflow owns this now."""
    _require_provider_access(session, user, provider_id)
    _require_existing_bond(session, provider_id, "slash")
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Manual slashing is unavailable; use the admin bond suspension workflow. No bond state or funds changed.",
    )
