"""
Staking-related RPC endpoints.
"""

import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, Request
from sqlmodel import Session, col, func, select

from aitbc.rate_limiting import rate_limit

from ..base_models import _to_ait_address
from ..config import settings
from ..database import session_scope
from ..logger import get_logger
from ..mempool import get_mempool
from ..models import Account, AgentIdentity, Block, GovernanceProposal, GovernanceVote, Stake
from ..protocol_escrow import (
    LockSelectionRefusal,
    confirmed_lock_txs,
    protocol_transfer_pending,
    protocol_transfers_active,
    queue_protocol_transfer,
    release_consumes_locks,
    select_row_locks,
    stake_escrow_address,
    stake_row_lock_confirmed,
)
from ..state.state_transition import _STAKE_LOCK_BLOCKS_PER_DAY
from .retired import raise_for_unarmed
from .utils import (
    _require_supported_chain,
    get_chain_id,
    sign_transaction_data,
    validate_chain_id,
    verify_request_signature,
)

_logger = get_logger(__name__)


def _request_address(value: str) -> str:
    """Normalize a request-supplied address to its canonical storage form.

    Adds the ``0x`` prefix when the caller omitted it — the contract the old
    inline ``lower().strip()`` blocks had — then delegates to
    :func:`_to_ait_address`, which returns the EIP-55 checksum for 40-hex
    addresses and the lowercased input for anything else. One spelling per
    address on every node: an aux row written here can never twin with a
    different-cased spelling written elsewhere (the governance_vote
    lowercase/checksum duplicates of 2026-09-29).
    """
    value = value.strip()
    if not value.lower().startswith("0x"):
        value = "0x" + value
    canonical: str = _to_ait_address(value)
    return canonical


# Upper bound on the stake lock period. Bounds `timedelta(days=lock_days)` so a caller
# cannot push `locked_until` past datetime.max and turn the request into a 500.
MAX_LOCK_DAYS = 3650

# Maximum accepted age of a signed staking request. The client signs a
# timestamped, nonce-bound message so a captured signature expires with the
# window and dies for good once the account's next transaction lands — the
# message used to carry no freshness data at all, which made it a permanent
# bearer token for any same-amount stake on the chain.
STAKE_AUTH_MAX_AGE_SECONDS = 300


def _freshness_fields(data: dict[str, Any], *, action: str) -> tuple[int, int | float]:
    """Validate and return (nonce, timestamp) from a signed staking request.

    Both fields are part of the signed message; raising here means the
    request either omits them or they fail the freshness checks.
    """
    timestamp = data.get("timestamp")
    if (
        not isinstance(timestamp, (int, float))
        or isinstance(timestamp, bool)
        # #2768: NaN makes ``abs(now - ts) > MAX_AGE`` False — the freshness
        # window never expires for a signed request carrying it.
        or not math.isfinite(timestamp)
        or abs(time.time() - float(timestamp)) > STAKE_AUTH_MAX_AGE_SECONDS
    ):
        raise HTTPException(status_code=400, detail=f"A fresh timestamp is required for {action}")
    nonce = data.get("nonce")
    if not isinstance(nonce, int) or isinstance(nonce, bool) or nonce < 0:
        raise HTTPException(status_code=400, detail=f"The account nonce is required for {action}")
    # Returned verbatim: both values ride inside the signed message, so they
    # must be echoed into the verification payload exactly as the client sent
    # them.
    return nonce, timestamp


# Action vocabulary shared by the two mutating endpoints: the signed
# ``action`` verb, plus the nouns the 4xx details have always carried.
_STAKE_ACTION_WORDS = {"stake": ("staking", "staker"), "unstake": ("unstaking", "unstaker")}


def _verified_staking_request(
    data: dict[str, Any], *, action: str, extra_sign_fields: dict[str, Any], optional_sign_fields: tuple[str, ...] = ()
) -> tuple[str, str, dict[str, Any], str]:
    """Resolve the chain, canonicalize the staker and verify the signature.

    Returns ``(chain_id, address, sign_data, signature)`` — ``sign_data`` is
    the exact message that was verified, so it can ride into the queued
    transfer's ``payload.auth`` verbatim. Field-presence checks that precede
    this stay in the callers (stake's amount/lock_days, unstake's stake_id).
    """
    gerund, signer_noun = _STAKE_ACTION_WORDS[action]
    chain_id = get_chain_id(data.get("chain_id"))
    address = data.get("address")
    if not address:
        raise HTTPException(status_code=400, detail="address is required")
    address = _request_address(address)
    # The signed message keeps the lowercase spelling: the wallet CLI signs
    # ``hex_address.lower()`` while submitting the checksummed form, so the
    # reconstructed message must use that exact spelling or every existing
    # client signature breaks. Storage and lookups use the canonical form.
    signed_address = address.lower()

    # Bug 13: Validate chain_id is supported
    if not validate_chain_id(chain_id):
        raise HTTPException(status_code=400, detail=f"Unsupported chain_id: {chain_id}")

    # Bug 8: Verify staker signature
    signature = data.get("signature")
    if not signature:
        raise HTTPException(status_code=403, detail=f"Signature required for {gerund}")
    nonce, timestamp = _freshness_fields(data, action=gerund)
    sign_data = {
        "address": signed_address,
        "chain_id": chain_id,
        "action": action,
        "nonce": nonce,
        "timestamp": timestamp,
        **extra_sign_fields,
    }
    if verify_request_signature(address, signature, sign_data):
        return chain_id, address, sign_data, signature
    if optional_sign_fields:
        # #5031 rollout compat: clients predating the lock_days binding sign
        # without it. Retry the reconstruction minus the optional fields —
        # whichever shape actually verifies is the one that rides into
        # ``payload.auth``, so the binding downstream sees exactly what was
        # signed. Legacy-shaped auths stay unbound on the optional fields
        # (accepted pre-rung residue); new-style auths are fully bound.
        legacy_sign_data = {k: v for k, v in sign_data.items() if k not in optional_sign_fields}
        if verify_request_signature(address, signature, legacy_sign_data):
            return chain_id, address, legacy_sign_data, signature
    raise HTTPException(status_code=403, detail=f"Invalid {signer_noun} signature")


def _verified_governance_actor(
    data: dict[str, Any], *, action: str, actor_noun: str, address_field: str, extra_sign_fields: dict[str, Any]
) -> tuple[str, str]:
    """Resolve ``(chain_id, canonical actor address)`` for a governance write.

    Governance rows are node-local, but a vote's weight comes from the named
    address's stake — an API-key holder naming a whale must not inherit its
    voting power, so the claimed actor must sign (#2773). Same freshness
    contract as signed staking requests: fresh timestamp + nonce inside the
    signed message.
    """
    chain_id = get_chain_id(data.get("chain_id"))
    address = data.get(address_field)
    if not address:
        raise HTTPException(status_code=400, detail=f"{address_field} is required")
    address = _request_address(address)
    signature = data.get("signature")
    if not signature:
        raise HTTPException(status_code=403, detail=f"Signature required for {action}")
    nonce, timestamp = _freshness_fields(data, action=action)
    sign_data = {
        "action": action,
        "chain_id": chain_id,
        address_field: address.lower(),
        "nonce": nonce,
        "timestamp": timestamp,
        **extra_sign_fields,
    }
    if not verify_request_signature(address, signature, sign_data):
        raise HTTPException(status_code=403, detail=f"Invalid {actor_noun} signature")
    return chain_id, address


def _record_lock_hash_best_effort(stake_id: Any, tx_hash: str) -> None:
    """#5069: record the lock's hash on the row so the release names exactly it.

    Best-effort and never fatal — the lock is already queued, so a failed
    write must not error the stake; the row simply stays legacy and falls
    back to exact-sum disambiguation at unstake time.
    """
    try:
        with session_scope() as record_session:
            row = record_session.get(Stake, stake_id)
            if row is not None:
                row.lock_tx_hashes = [tx_hash]
                record_session.add(row)
                record_session.commit()
    except Exception:  # noqa: BLE001
        _logger.warning("Stake %s lock hash not recorded; row falls back to exact-sum selection", stake_id)


def _assert_no_live_release(
    session: Session, chain_id: str, stake: Stake, stake_id: Any, address: str, own_hashes: set[str] | None
) -> None:
    """The status/release-state half of ``_withdrawable_stake`` (#2629/#5069).

    A withdrawn row is retryable while no release for it is sealed or
    pending; an active row whose release is already sealed heals to
    withdrawn (the payout happened) and either state refuses a duplicate.
    """
    if stake.status != "active":
        # #2629: a stake marked withdrawn before its release queued (the
        # pre-fix order) is retryable while no STAKE_RELEASE for it is
        # sealed or pending — the row flip used to strand it forever.
        retryable = (
            stake.status == "withdrawn"
            and _stake_release_state(session, chain_id, stake_id, address, own_hashes=own_hashes) is None
        )
        if not retryable:
            raise HTTPException(status_code=400, detail=f"Stake is not active: {stake.status}")
        return
    release_state = _stake_release_state(session, chain_id, stake_id, address, own_hashes=own_hashes)
    if release_state is not None:
        # #2629: queue-before-commit means a failed row commit can leave
        # an *active* stake whose release is already sealed or pending —
        # never emit a second one. A sealed release means the payout
        # already happened, so heal the row; a pending one is coming.
        if release_state == "sealed":
            stake.status = "withdrawn"
            session.add(stake)
            session.commit()
        raise HTTPException(status_code=409, detail=f"Stake {stake_id} release is already {release_state}")


def _withdrawable_stake(session: Session, chain_id: str, address: str, stake_id: Any) -> tuple[Stake, list[str]]:
    """Return the active, matured stake row and its confirmed lock tx hashes.

    Mirrors every refusal the release would hit later — ownership, status,
    wall-clock maturity, lock confirmation and the v4 block-height window —
    so the request fails here instead of marking the row withdrawn while the
    release dies silently at block time.
    """
    stake = session.get(Stake, stake_id)
    if not stake:
        raise HTTPException(status_code=404, detail=f"Stake {stake_id} not found")
    # Rows written before canonical-at-write may hold the lowercase
    # spelling — compare canonically so either storage form authorizes.
    if _to_ait_address(stake.address) != address:
        raise HTTPException(status_code=403, detail="Not authorized to unstake")
    # #5069: resolve the row's own locks up front — the release-state checks
    # below are scoped by them, because a sealed release under the same
    # number that consumed OTHER locks (a re-used per-node id) is not this
    # row's payout. The selection refusal is held back and raised after the
    # release-state logic so a sealed own-release still heals/409s first.
    # Recorded hashes are known even when selection refuses, so the scoping
    # stays exact for them either way.
    owner_address = _to_ait_address(stake.address)
    selection_error: LockSelectionRefusal | None = None
    own_hashes: set[str] | None
    try:
        selected = select_row_locks(
            session,
            chain_id,
            "stake_id",
            stake_id,
            sender=owner_address,
            amount=int(stake.amount),
            recorded_hashes=list(stake.lock_tx_hashes) if stake.lock_tx_hashes else None,
        )
        own_hashes = {tx.tx_hash for tx in selected}
    except LockSelectionRefusal as exc:
        selected = []
        selection_error = exc
        own_hashes = {str(h) for h in stake.lock_tx_hashes or ()} or None
    _assert_no_live_release(session, chain_id, stake, stake_id, address, own_hashes)
    now = datetime.now(UTC)
    locked_until = stake.locked_until
    if locked_until and locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=UTC)
    if locked_until and now < locked_until:
        raise HTTPException(status_code=400, detail=f"Lock period not expired. Locked until: {stake.locked_until.isoformat()}")
    # Never release against a lock that has not landed, is ambiguous, or
    # overshoots the row. The escrow is shared, so paying out an unfunded
    # or mis-selected stake would spend another staker's principal — and
    # from v36 anything but the exact-sum set dies at consensus after the
    # row already flipped (#5069).
    if selection_error is not None:
        raise HTTPException(status_code=409, detail=f"Stake {stake_id} {selection_error.detail}")
    # v4 consensus resolves the release against these replicated lock
    # records — they are server-derived (the client signed before they
    # were gathered) so they ride in the payload, not the signed message.
    lock_tx_hashes = [tx.tx_hash for tx in selected]
    # Mirror the v4 maturity window (height + lock_days*1440) so a
    # release that consensus would reject fails here with a clear 400 —
    # otherwise the stake row below is already marked withdrawn while
    # the release dies silently at block time when wall-clock
    # locked_until has expired but block-height maturity has not.
    _assert_v4_maturity(session, chain_id, selected)
    return stake, lock_tx_hashes


def _stake_release_state(
    session: Session, chain_id: str, stake_id: Any, address: str, own_hashes: set[str] | None = None
) -> str | None:
    """``"sealed"``/``"pending"``/``None`` for this stake's STAKE_RELEASE (#2629).

    ``stake_id`` is a per-node sqlite PK (#3000): a foreign staker's release
    under a colliding id must not count as this stake's — a sealed foreign
    release would wrongly heal a ``withdrawn`` row (or 409 an active one),
    and a pending one would block the retry path. Sealed rows are scoped by
    ``recipient`` (the payee — the sender is always the keyless escrow);
    pending mempool entries carry the full envelope, so ``to`` scopes them
    the same way.
    """
    owner = _to_ait_address(str(address))
    releases = confirmed_lock_txs(session, chain_id, "STAKE_RELEASE", "stake_id", stake_id)
    own = [tx for tx in releases if _to_ait_address(str(tx.recipient or "")) == owner]
    if own_hashes is not None:
        # #5069: a release under this number is only THIS row's when it spent
        # (part of) the row's own lock set — one owner can legitimately hold
        # two stakes under one per-node number, and the other row's payout
        # must not heal or block this one. Releases too old to carry
        # lock_tx_hashes cannot be disproven, so they still count.
        own = [tx for tx in own if release_consumes_locks(tx, own_hashes)]
    if own:
        return "sealed"
    if protocol_transfer_pending(
        chain_id,
        "STAKE_RELEASE",
        {"stake_id": str(stake_id)},
        tx_match={"to": owner},
    ):
        return "pending"
    return None


def _assert_v4_maturity(session: Session, chain_id: str, lock_txs: list[Any]) -> None:
    """Refuse when any named lock is still inside its v4 release window."""
    current_height = session.exec(select(func.max(Block.height)).where(Block.chain_id == chain_id)).first() or 0
    if current_height < settings.state_transition_v4_height:
        return
    next_height = current_height + 1
    for lock in lock_txs:
        lock_days = (lock.payload or {}).get("lock_days")
        if lock_days in (None, 0):
            continue  # legacy / agent / auto-stake locks carry no window
        try:
            unlock_height = int(lock.block_height or 0) + int(str(lock_days)) * _STAKE_LOCK_BLOCKS_PER_DAY
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"Lock {lock.tx_hash} has invalid lock_days") from None
        if next_height < unlock_height:
            raise HTTPException(
                status_code=400,
                detail=f"Lock {lock.tx_hash} matures at height {unlock_height}; current {next_height}",
            )


@rate_limit(rate=20, per=60)
def stake_tokens(request: Request, stake_data: dict[str, Any]) -> dict[str, Any]:
    """
    Stake tokens for consensus participation.

    Locks tokens for a specified period. Staked tokens earn rewards
    and provide voting power in consensus.
    """
    amount = stake_data.get("amount", 0)
    lock_days = stake_data.get("lock_days", 30)
    if not stake_data.get("address"):
        raise HTTPException(status_code=400, detail="address is required")
    # #2771: ``amount <= 0`` alone lets NaN through (every comparison is
    # False) and raises TypeError → 500 on str/dict input. Require a
    # positive finite integral number — the stake amount is denominated in
    # whole units and the signed message carries it verbatim.
    if (
        isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
        or amount <= 0
        or amount != int(amount)
    ):
        raise HTTPException(status_code=400, detail="amount must be a positive integer")
    amount = int(amount)
    if not isinstance(lock_days, int) or isinstance(lock_days, bool) or not 1 <= lock_days <= MAX_LOCK_DAYS:
        raise HTTPException(status_code=400, detail=f"lock_days must be an integer between 1 and {MAX_LOCK_DAYS}")
    chain_id, address, sign_data, signature = _verified_staking_request(
        stake_data,
        action="stake",
        extra_sign_fields={"amount": amount, "lock_days": lock_days},
        # Clients predating #5031 sign without lock_days; accept the legacy
        # shape during the rollout — new-style signatures bind it fully.
        optional_sign_fields=("lock_days",),
    )
    nonce = sign_data["nonce"]
    with session_scope() as session:
        if not protocol_transfers_active(session, chain_id):
            raise_for_unarmed("Staking (stake)")
        account = session.get(Account, (chain_id, address))
        if not account:
            raise HTTPException(status_code=404, detail=f"Account {address} not found")
        # The signed nonce must equal the account's nonce at request time: a
        # captured signature dies once the account's next transaction lands.
        if (account.nonce or 0) != nonce:
            raise HTTPException(status_code=400, detail=f"Stale nonce: expected {account.nonce}, got {nonce}")
        if account.balance < amount:
            raise HTTPException(status_code=400, detail=f"Insufficient balance: {account.balance} < {amount}")
        # The stake row is not part of the state root, so writing it here is
        # safe. The balance is, so it is not touched: the debit happens when
        # the STAKE_LOCK transfer is included in a block. Committing
        # ``account.balance -= amount`` here would put the account table out of
        # step with every block header and stall the proposer -- the failure
        # that froze the fleet on 2026-09-03. See ``protocol_escrow``.
        locked_until = datetime.now(UTC) + timedelta(days=lock_days)
        stake = Stake(chain_id=chain_id, address=address, amount=amount, locked_until=locked_until, status="active")
        session.add(stake)
        session.commit()
        session.refresh(stake)
        stake_id = stake.id

    try:
        tx_hash = queue_protocol_transfer(
            sender=address,
            recipient=stake_escrow_address(),
            amount=amount,
            chain_id=chain_id,
            tx_type="STAKE_LOCK",
            payload={"stake_id": str(stake_id), "lock_days": lock_days},
            # Carry the verified wallet signature into the block record so the
            # lock's authorization is provable on-chain, not just on this node.
            auth={"signer": address, "message": sign_data, "signature": signature},
        )
    # any queue refusal must not strand the row
    except Exception:  # noqa: BLE001
        # #2630: the Stake row is already committed — remove it so a refused
        # queue cannot leave an active stake (voting power) backed by no
        # STAKE_LOCK. The retry stakes cleanly instead of hitting an
        # orphaned row.
        with session_scope() as cleanup:
            orphan = cleanup.get(Stake, stake_id)
            if orphan is not None:
                cleanup.delete(orphan)
                cleanup.commit()
        raise
    _record_lock_hash_best_effort(stake_id, tx_hash)
    _logger.info("Stake lock queued: %s staking %s on %s (tx %s)", address, amount, chain_id, tx_hash)
    return {
        "success": True,
        "stake_id": stake_id,
        "address": address,
        "amount": amount,
        "chain_id": chain_id,
        "locked_until": locked_until.isoformat(),
        "status": "active",
        "transaction_hash": tx_hash,
        "message": "Stake lock submitted to mempool; the balance moves when the transaction is included in a block",
    }


@rate_limit(rate=10, per=60)
def unstake_tokens(request: Request, unstake_data: dict[str, Any]) -> dict[str, Any]:
    """
    Unstake tokens after lock period expires.

    Returns staked tokens to account balance.
    """
    stake_id = unstake_data.get("stake_id")
    if not unstake_data.get("address") or not stake_id:
        raise HTTPException(status_code=400, detail="address and stake_id are required")
    chain_id, address, sign_data, signature = _verified_staking_request(
        unstake_data, action="unstake", extra_sign_fields={"stake_id": stake_id}
    )
    nonce = sign_data["nonce"]

    with session_scope() as session:
        if not protocol_transfers_active(session, chain_id):
            raise_for_unarmed("Staking (unstake)")
        account = session.get(Account, (chain_id, address))
        if not account:
            raise HTTPException(status_code=404, detail=f"Account {address} not found")
        if (account.nonce or 0) != nonce:
            raise HTTPException(status_code=400, detail=f"Stale nonce: expected {account.nonce}, got {nonce}")
        stake, lock_tx_hashes = _withdrawable_stake(session, chain_id, address, stake_id)
        amount = stake.amount
        # #2629: queue BEFORE marking withdrawn — a refused queue must
        # leave the row active so the retry re-runs the release instead of
        # hitting "Stake is not active: withdrawn" forever.
        tx_hash = queue_protocol_transfer(
            sender=stake_escrow_address(),
            recipient=address,
            amount=amount,
            chain_id=chain_id,
            tx_type="STAKE_RELEASE",
            payload={"stake_id": str(stake_id), "lock_tx_hashes": lock_tx_hashes},
            # The keyless escrow cannot sign; the user's verified unstake
            # signature is embedded as the release's authorization evidence.
            auth={"signer": address, "message": sign_data, "signature": signature},
        )
        stake.status = "withdrawn"
        session.add(stake)
        session.commit()

    _logger.info("Stake release queued: %s recovering %s from stake %s (tx %s)", address, amount, stake_id, tx_hash)
    return {
        "success": True,
        "stake_id": stake_id,
        "address": address,
        "amount": amount,
        "chain_id": chain_id,
        "status": "withdrawn",
        "transaction_hash": tx_hash,
        "message": "Stake release submitted to mempool; the balance moves when the transaction is included in a block",
    }


@rate_limit(rate=100, per=60)
def get_staking_info(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get staking information for an address"""
    chain_id = get_chain_id(chain_id)
    address = _request_address(address)
    with session_scope() as session:
        # Pre-canonicalization rows may hold the lowercase spelling; match both.
        statement = (
            select(Stake)
            .where(Stake.chain_id == chain_id, func.lower(Stake.address) == address.lower())
            .order_by(col(Stake.id))
        )
        stakes = session.exec(statement).all()
        # #5075: "active" alone is not stake — the row's STAKE_LOCK must have
        # sealed. Rows whose lock was rejected at apply or evicted read
        # active forever otherwise (live recon: node0 carried 2.9 AIT of
        # never-locked stake).
        backed = [s for s in stakes if s.status == "active" and stake_row_lock_confirmed(session, chain_id, s)]
        total_staked = sum(s.amount for s in backed)
        active_stakes = [
            {
                "stake_id": s.id,
                "amount": s.amount,
                "locked_until": s.locked_until.isoformat() if s.locked_until else None,
                "status": s.status,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in backed
        ]
        return {
            "success": True,
            "address": address,
            "chain_id": chain_id,
            "total_staked": total_staked,
            "active_stake_count": len(active_stakes),
            "active_stakes": active_stakes,
        }


@rate_limit(rate=20, per=60)
def register_agent_identity(request: Request, identity_data: dict[str, Any]) -> dict[str, Any]:
    """
    Register an agent identity on the blockchain.

    Records agent metadata and verification status on-chain for cross-node verification.
    """
    chain_id = get_chain_id(identity_data.get("chain_id"))
    agent_id = identity_data.get("agent_id")
    agent_address = identity_data.get("agent_address")
    display_name = identity_data.get("display_name")
    agent_type = identity_data.get("agent_type", "general")
    capabilities = identity_data.get("capabilities", {})
    if not agent_id or not agent_address:
        raise HTTPException(status_code=400, detail="agent_id and agent_address are required")
    agent_address = _request_address(agent_address)
    with session_scope() as session:
        existing = session.exec(
            select(AgentIdentity).where(AgentIdentity.chain_id == chain_id, AgentIdentity.agent_id == agent_id)
        ).first()
        if existing:
            raise HTTPException(status_code=400, detail=f"Agent identity already exists: {agent_id}")
        identity = AgentIdentity(
            chain_id=chain_id,
            agent_id=agent_id,
            agent_address=agent_address,
            display_name=display_name,
            agent_type=agent_type,
            capabilities=capabilities,
            status="active",
            is_verified=False,
        )
        session.add(identity)
        session.commit()
        session.refresh(identity)
        _logger.info("Agent identity registered on-chain: %s -> %s", agent_id, agent_address)
        return {
            "success": True,
            "identity_id": identity.id,
            "agent_id": agent_id,
            "agent_address": agent_address,
            "chain_id": chain_id,
            "status": identity.status,
            "is_verified": identity.is_verified,
        }


@rate_limit(rate=50, per=60)
def get_agent_identity(request: Request, agent_id: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get agent identity from blockchain"""
    chain_id = get_chain_id(chain_id)
    with session_scope() as session:
        identity = session.exec(
            select(AgentIdentity).where(AgentIdentity.chain_id == chain_id, AgentIdentity.agent_id == agent_id)
        ).first()
        if not identity:
            raise HTTPException(status_code=404, detail=f"Agent identity not found: {agent_id}")
        return {
            "success": True,
            "identity_id": identity.id,
            "agent_id": identity.agent_id,
            "agent_address": identity.agent_address,
            "display_name": identity.display_name,
            "agent_type": identity.agent_type,
            "capabilities": identity.capabilities,
            "status": identity.status,
            "is_verified": identity.is_verified,
            "verified_at": identity.verified_at.isoformat() if identity.verified_at else None,
            "created_at": identity.created_at.isoformat() if identity.created_at else None,
            "chain_id": chain_id,
        }


@rate_limit(rate=50, per=60)
def verify_agent_identity(request: Request, verification_data: dict[str, Any]) -> dict[str, Any]:
    """
    Verify an agent identity on the blockchain.

    Marks an agent identity as verified after successful validation.
    """
    chain_id = get_chain_id(verification_data.get("chain_id"))
    agent_id = verification_data.get("agent_id")
    verifier_address = verification_data.get("verifier_address")
    if not agent_id or not verifier_address:
        raise HTTPException(status_code=400, detail="agent_id and verifier_address are required")
    # The row attests on behalf of verifier_address — an API-key holder must
    # not mark any agent verified and attribute it to an arbitrary address,
    # so the verifier signs the request (#2936). Same freshness contract as
    # the signed staking/governance writes.
    verifier_address = _request_address(verifier_address)
    signature = verification_data.get("signature")
    if not signature:
        raise HTTPException(status_code=403, detail="Signature required for agent verification")
    nonce, timestamp = _freshness_fields(verification_data, action="agent verification")
    sign_data = {
        "action": "agent_verify",
        "agent_id": agent_id,
        "chain_id": chain_id,
        "nonce": nonce,
        "timestamp": timestamp,
        "verifier_address": verifier_address.lower(),
    }
    if not verify_request_signature(verifier_address, signature, sign_data):
        raise HTTPException(status_code=403, detail="Invalid verifier signature")
    with session_scope() as session:
        identity = session.exec(
            select(AgentIdentity).where(AgentIdentity.chain_id == chain_id, AgentIdentity.agent_id == agent_id)
        ).first()
        if not identity:
            raise HTTPException(status_code=404, detail=f"Agent identity not found: {agent_id}")
        identity.is_verified = True
        identity.verified_at = datetime.now(UTC)
        # Record the verifier canonically too — verified_by is an address
        # field other aux writers would otherwise casing-twin with.
        identity.verified_by = _to_ait_address(verifier_address)
        session.add(identity)
        session.commit()
        _logger.info("Agent identity verified: %s by %s", agent_id, identity.verified_by)
        return {
            "success": True,
            "identity_id": identity.id,
            "agent_id": agent_id,
            "is_verified": True,
            "verified_at": identity.verified_at.isoformat(),
            "verified_by": identity.verified_by,
            "chain_id": chain_id,
        }


@rate_limit(rate=20, per=60)
def create_governance_proposal(request: Request, proposal_data: dict[str, Any]) -> dict[str, Any]:
    """
    Create a governance proposal on the blockchain.

    Voting on it is advisory (V-7): the tally informs execution but does not
    decide it — GOVERNANCE_EXECUTE is gated only by the governance_executors
    chain parameter.
    """
    proposal_id = proposal_data.get("proposal_id")
    proposer_address = proposal_data.get("proposer_address")
    title = proposal_data.get("title")
    description = proposal_data.get("description")
    category = proposal_data.get("category", "general")
    voting_starts = proposal_data.get("voting_starts")
    voting_ends = proposal_data.get("voting_ends")
    execution_payload = proposal_data.get("execution_payload", {})
    if not proposal_id or not proposer_address or (not title):
        raise HTTPException(status_code=400, detail="proposal_id, proposer_address, and title are required")
    chain_id, proposer_address = _verified_governance_actor(
        proposal_data,
        action="proposing",
        actor_noun="proposer",
        address_field="proposer_address",
        extra_sign_fields={"proposal_id": proposal_id},
    )
    with session_scope() as session:
        existing = session.exec(
            select(GovernanceProposal).where(
                GovernanceProposal.chain_id == chain_id, GovernanceProposal.proposal_id == proposal_id
            )
        ).first()
        if existing:
            raise HTTPException(status_code=400, detail=f"Proposal already exists: {proposal_id}")
        try:
            voting_starts_dt = datetime.fromisoformat(voting_starts) if voting_starts else datetime.now(UTC)
            voting_ends_dt = datetime.fromisoformat(voting_ends) if voting_ends else voting_starts_dt + timedelta(days=7)
        except (TypeError, ValueError):
            voting_starts_dt = datetime.now(UTC)
            voting_ends_dt = voting_starts_dt + timedelta(days=7)
        proposal = GovernanceProposal(
            chain_id=chain_id,
            proposal_id=proposal_id,
            proposer_address=proposer_address,
            title=title,
            description=description,
            category=category,
            status="active",
            execution_payload=execution_payload,
            voting_starts=voting_starts_dt,
            voting_ends=voting_ends_dt,
        )
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        _logger.info("Governance proposal created on-chain: %s by %s", proposal_id, proposer_address)
        return {
            "success": True,
            "proposal_id": proposal.proposal_id,
            "proposer_address": proposal.proposer_address,
            "title": proposal.title,
            "status": proposal.status,
            "voting_starts": proposal.voting_starts.isoformat(),
            "voting_ends": proposal.voting_ends.isoformat(),
            "chain_id": chain_id,
        }


@rate_limit(rate=50, per=60)
def cast_governance_vote(request: Request, vote_data: dict[str, Any]) -> dict[str, Any]:
    """
    Cast a vote on a governance proposal.

    Votes are advisory (V-7): the tally informs execution but does not decide
    it — apply never reads the vote count, and GOVERNANCE_EXECUTE is gated only
    by the governance_executors chain parameter. The vote row is written only
    on this node and never propagates.
    """
    proposal_id = vote_data.get("proposal_id")
    voter_address = vote_data.get("voter_address")
    vote_type = vote_data.get("vote_type")
    reason = vote_data.get("reason")
    if not proposal_id or not voter_address:
        raise HTTPException(status_code=400, detail="proposal_id and voter_address are required")
    if vote_type not in ("for", "against", "abstain"):
        raise HTTPException(status_code=400, detail="invalid vote_type: must be 'for', 'against', or 'abstain'")
    # The vote's weight comes from the named address's stake, so the voter
    # must prove control of it — a bare API-key call must not let a caller
    # vote as any whale (#2773).
    chain_id, voter_address = _verified_governance_actor(
        vote_data,
        action="voting",
        actor_noun="voter",
        address_field="voter_address",
        extra_sign_fields={"proposal_id": proposal_id, "vote_type": vote_type},
    )
    with session_scope() as session:
        # Voting power is the voter's active stake on this chain — the
        # request-supplied value is never trusted. Stake rows predating
        # canonical-at-write may hold the lowercase spelling, so compare
        # case-insensitively against the canonical request address.
        # #5075: phantom rows must not vote — the sum covers only rows
        # whose lock provably sealed. The per-row probe costs one indexed
        # query each; a voter's row count is small and votes are rare.
        voter_rows = session.exec(
            select(Stake).where(
                Stake.chain_id == chain_id,
                func.lower(Stake.address) == voter_address.lower(),
                Stake.status == "active",
            )
        ).all()
        voting_power = sum(int(s.amount) for s in voter_rows if stake_row_lock_confirmed(session, chain_id, s))
        proposal = session.exec(
            select(GovernanceProposal).where(
                GovernanceProposal.chain_id == chain_id, GovernanceProposal.proposal_id == proposal_id
            )
        ).first()
        if not proposal:
            raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_id}")
        # Case-insensitive duplicate check: rows written before canonical
        # storage may hold the lowercase twin of this voter, and the NOCASE
        # unique index (ux_governance_vote_voter_nocase) would turn a verbatim
        # miss into an IntegrityError 500 instead of the intended 400.
        existing_vote = session.exec(
            select(GovernanceVote).where(
                GovernanceVote.chain_id == chain_id,
                GovernanceVote.proposal_id == proposal_id,
                func.lower(GovernanceVote.voter_address) == voter_address.lower(),
            )
        ).first()
        if existing_vote:
            raise HTTPException(status_code=400, detail=f"Already voted on proposal: {proposal_id}")
        vote = GovernanceVote(
            chain_id=chain_id,
            proposal_id=proposal_id,
            voter_address=voter_address,
            vote_type=vote_type,
            voting_power=voting_power,
            reason=reason,
        )
        session.add(vote)
        if vote_type == "for":
            proposal.votes_for += voting_power
        elif vote_type == "against":
            proposal.votes_against += voting_power
        else:
            proposal.votes_abstain += voting_power

        # Determine proposal status after the vote
        total_votes = proposal.votes_for + proposal.votes_against + proposal.votes_abstain
        if total_votes > 0 and total_votes >= proposal.quorum_required:
            passing_votes = proposal.votes_for
            if passing_votes / total_votes >= proposal.passing_threshold:
                proposal.status = "succeeded"

        session.add(proposal)
        session.commit()
        _logger.info("Governance vote cast: %s voted %s on %s", voter_address, vote_type, proposal_id)
        return {
            "success": True,
            "vote_id": vote.id,
            "proposal_id": proposal_id,
            "voter_address": voter_address,
            "vote_type": vote_type,
            "voting_power": voting_power,
            "chain_id": chain_id,
        }


@rate_limit(rate=10, per=60)
def execute_governance_proposal(
    request: Request, proposal_id: str, executor_address: str = "", chain_id: str | None = None
) -> dict[str, Any]:
    """Execute a passed governance proposal on the blockchain.

    Creates and signs a ``GOVERNANCE_EXECUTE`` transaction from the chain's
    configured genesis/governance key, submits it to the mempool, and returns
    the transaction hash. The next block will then apply the proposal's
    ``execution_payload`` to the on-chain ``chain_parameter`` table and mark the
    proposal as executed.
    """
    chain_id = get_chain_id(chain_id)
    try:
        _require_supported_chain(chain_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    executor_key = getattr(settings, "genesis_private_key", None) or getattr(settings, "proposer_key", None)
    if not executor_key:
        raise HTTPException(status_code=403, detail="No governance executor key configured on this node")

    executor_address = (
        executor_address or getattr(settings, "genesis_address", None) or getattr(settings, "proposer_id", None) or ""
    )
    if not executor_address:
        raise HTTPException(status_code=403, detail="No governance executor address configured on this node")

    with session_scope() as session:
        proposal = session.exec(
            select(GovernanceProposal).where(
                GovernanceProposal.chain_id == chain_id, GovernanceProposal.proposal_id == proposal_id
            )
        ).first()
        if not proposal:
            raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_id}")
        if proposal.status in ("executed", "cancelled"):
            raise HTTPException(status_code=400, detail=f"Proposal already executed or cancelled: {proposal_id}")
        if proposal.status != "succeeded":
            raise HTTPException(status_code=400, detail=f"Proposal {proposal_id} has status {proposal.status}; cannot execute")

        sender_account = session.get(Account, (chain_id, _to_ait_address(executor_address)))
        if not sender_account:
            raise HTTPException(status_code=400, detail=f"Executor account not found: {executor_address}")

        execution_payload = proposal.execution_payload or {}
        tx_data = {
            "from": executor_address,
            "to": executor_address,
            "amount": 0,
            "fee": 0,
            "nonce": sender_account.nonce,
            "payload": {
                "proposal_id": proposal_id,
                "executor": executor_address,
                "execution_payload": execution_payload,
            },
            "type": "GOVERNANCE_EXECUTE",
            "chain_id": chain_id,
        }

        signature = sign_transaction_data(tx_data, executor_key)
        tx_data["signature"] = signature

        mempool = get_mempool()
        tx_hash = mempool.add(tx_data, chain_id=chain_id)

        from .transactions import _queue_peer_fanout

        _queue_peer_fanout(chain_id, tx_data)

        _logger.info(
            "Governance proposal %s queued for on-chain execution by %s (tx %s)",
            proposal_id,
            executor_address,
            tx_hash,
        )

        return {
            "success": True,
            "proposal_id": proposal.proposal_id,
            "status": "queued_for_execution",
            "executor_address": executor_address,
            "transaction_hash": tx_hash,
            "chain_id": chain_id,
        }


@rate_limit(rate=50, per=60)
def get_governance_proposal(request: Request, proposal_id: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get governance proposal from blockchain"""
    chain_id = get_chain_id(chain_id)
    with session_scope() as session:
        proposal = session.exec(
            select(GovernanceProposal).where(
                GovernanceProposal.chain_id == chain_id, GovernanceProposal.proposal_id == proposal_id
            )
        ).first()
        if not proposal:
            raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_id}")
        votes = session.exec(
            select(GovernanceVote).where(GovernanceVote.chain_id == chain_id, GovernanceVote.proposal_id == proposal_id)
        ).all()
        return {
            "success": True,
            "proposal_id": proposal.proposal_id,
            "proposer_address": proposal.proposer_address,
            "title": proposal.title,
            "description": proposal.description,
            "category": proposal.category,
            "status": proposal.status,
            "votes_for": proposal.votes_for,
            "votes_against": proposal.votes_against,
            "votes_abstain": proposal.votes_abstain,
            "quorum_required": proposal.quorum_required,
            "passing_threshold": proposal.passing_threshold,
            "voting_starts": proposal.voting_starts.isoformat(),
            "voting_ends": proposal.voting_ends.isoformat(),
            "executed_at": proposal.executed_at.isoformat() if proposal.executed_at else None,
            "total_votes": len(votes),
            "chain_id": chain_id,
        }
