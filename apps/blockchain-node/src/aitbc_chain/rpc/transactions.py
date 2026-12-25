"""
Transaction-related RPC endpoints.
"""

import asyncio
import concurrent.futures
import json
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..mempool import PendingTransaction

from fastapi import HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlmodel import col, select
from sqlalchemy import func, literal_column, or_

from aitbc.env_compat import market_getenv
from aitbc.rate_limiting import rate_limit
from aitbc.utils import DEFAULT_TX_FEE_UNITS

from ..base_models import Bond, _to_ait_address
from ..database import session_scope
from ..logger import get_logger
from ..models import Account, Block, Transaction
from .finality import finality_fields_enabled, finality_view, head_height_in_session
from .utils import (
    OFFER_ACTIONS,
    PREREGISTERED_CREDIT_TX_TYPES,
    _GOSSIP_ADMISSIBLE_PROTOCOL_TX_TYPES,
    _protocol_auth_nonce_present,
    _require_supported_chain,
    _resolved_tx_type,
    clamp_limit,
    get_chain_id,
    is_unsigned_protocol_transfer,
    normalize_transaction_data,
    unsigned_protocol_transfer_admissible,
    verify_transaction_signature,
    withdrawn_listing_ids,
)

_logger = get_logger(__name__)


class TransactionRequest(BaseModel):
    """Transaction request model"""

    chain_id: str | None = None
    sender: str = Field(..., alias="from")
    recipient: str = Field(..., alias="to")
    amount: int
    fee: int = Field(default=DEFAULT_TX_FEE_UNITS, ge=0, description="Transaction fee in compute-units")
    nonce: int = 0
    type: str = "TRANSFER"
    payload: dict[str, Any] = Field(default_factory=dict)
    sig: str = Field(..., alias="signature")

    @model_validator(mode="before")
    @classmethod
    def validate_payload(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Ensure payload contains recipient and amount"""
        payload = values.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}

        # Set recipient/to in payload if not present
        if "to" not in payload and "recipient" in values:
            payload["to"] = values["recipient"]
        if "amount" not in payload and "amount" in values:
            payload["amount"] = values["amount"]

        values["payload"] = payload
        return values


# Kept in step with migration b7f3c1a90d24, which builds ix_transaction_payload_job_id
# on exactly these expressions. If either side changes, the planner silently stops using
# the index -- verify with EXPLAIN QUERY PLAN, which should report SEARCH, not SCAN.
_JOB_ID_INDEX_EXPRESSIONS = {
    "sqlite": """json_extract(payload, '$."job_id"')""",
    "postgresql": """(payload ->> 'job_id')""",
}

# Same dialect split for the remaining payload filters (island_id / pair /
# status / order_id). These fields carry no expression index — migration
# b7f3c1a90d24 covers job_id only — so the literal path is inlined purely to
# keep the predicate dialect-correct; the searched value stays bound. The
# Python-side checks below remain as the exact-match guard.
_PAYLOAD_FILTER_EXPRESSIONS = {
    "sqlite": """json_extract(payload, '$."{field}"')""",
    "postgresql": """(payload ->> '{field}')""",
}

# order_id matches any of these payload fields (offer/bid rows key on their
# own id) — mirrors the Python check below exactly.
_ORDER_ID_PAYLOAD_FIELDS = ("order_id", "offer_id", "bid_id")


def _payload_field_clause(session: Any, field: str, value: str) -> Any:
    """SQL predicate ``payload ->> field == value`` for the session's dialect."""
    template = _PAYLOAD_FILTER_EXPRESSIONS.get(session.get_bind().dialect.name)
    if template is not None:
        return literal_column(template.format(field=field)) == value
    return Transaction.payload[field].as_string() == value


def _refuse_retired_gpu(tx_type: str, payload: Any) -> None:
    """Refuse a GPU_REGISTER / GPU_ALLOCATE that names a gpu_id listed in ``GPU_RETIRED_IDS`` (admission only)."""
    from ..config import settings
    from ..state.gpu_resources import retired_gpu_error

    error = retired_gpu_error(tx_type, payload, settings.gpu_retired_id_set())
    if error:
        raise ValueError(error)


def _admission_next_height(session: Any, chain_id: str) -> int:
    """Height the next sealed block on ``chain_id`` would carry."""
    head = session.exec(select(func.max(Block.height)).where(col(Block.chain_id) == chain_id)).first()
    return (head or 0) + 1


def _check_admission_account(session: Any, chain_id: str, tx_data: dict[str, Any], mempool: Any) -> None:
    """Sender existence, balance-vs-pending-cost, and nonce-window checks."""
    sender_account = session.get(Account, (chain_id, tx_data["from"]))
    if sender_account is None:
        raise ValueError(f"sender account not found on chain '{chain_id}'")

    total_cost = tx_data["amount"] + tx_data["fee"]
    # Charge the sender's other signed pending transactions against the
    # same balance so an account cannot queue more than it can ever pay.
    # The occupied (sender, nonce) slot is excluded — it can only be
    # displaced by this transaction, never paid alongside it.
    pending_cost = 0
    if mempool is not None:
        pending = mempool.pending_cost(chain_id, tx_data["from"], exclude_nonce=tx_data["nonce"])
        if isinstance(pending, int) and not isinstance(pending, bool):
            pending_cost = pending
    if sender_account.balance < total_cost + pending_cost:
        raise ValueError(
            f"insufficient balance for sender '{tx_data['from']}' on chain '{chain_id}': "
            f"has {sender_account.balance}, needs {total_cost} plus {pending_cost} already pending"
        )

    # Pending transactions may queue ahead of the account nonce within a
    # bounded window: execution still requires sequential nonces at apply
    # time, but admission no longer forces one-at-a-time submission.
    from ..config import settings

    # Unsigned protocol transfers carry nonce=0 as a placeholder the
    # proposer rewrites at seal time (use_account_nonce_override); the
    # freshness binding is the signed message's nonce, checked in
    # _admission_protocol_auth_gate — not this field.
    if is_unsigned_protocol_transfer(tx_data):
        return
    nonce = tx_data["nonce"]
    if nonce < sender_account.nonce:
        raise ValueError(
            f"stale nonce for sender '{tx_data['from']}' on chain '{chain_id}': "
            f"account is at {sender_account.nonce}, got {nonce}"
        )
    lookahead = settings.mempool_nonce_lookahead
    if nonce > sender_account.nonce + lookahead:
        raise ValueError(
            f"nonce too far ahead for sender '{tx_data['from']}' on chain '{chain_id}': "
            f"account nonce {sender_account.nonce} + lookahead {lookahead}, got {nonce}"
        )


def _evict_apply_rejected_occupant(session: Any, chain_id: str, tx_data: dict[str, Any], mempool: Any) -> None:
    """R14-M1 (#1248): evict a terminally apply-rejected occupant of this nonce slot."""
    slot_occupant = getattr(mempool, "slot_occupant", None) if mempool is not None else None
    if slot_occupant is None:
        return
    nonce = tx_data["nonce"]
    occupant_hash = slot_occupant(chain_id, tx_data["from"], nonce)
    if not occupant_hash:
        return
    dead = session.exec(
        select(Transaction.tx_hash).where(
            Transaction.chain_id == chain_id,
            Transaction.tx_hash == occupant_hash,
            Transaction.status == "rejected",
        )
    ).first()
    if dead:
        mempool.remove(occupant_hash, chain_id)
        _logger.info(
            "Evicted apply-rejected occupant %s from slot (%s, %d)",
            occupant_hash,
            tx_data["from"],
            nonce,
        )


def _admission_authority_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    # Refuse here what a proposer would refuse at apply (V-8): a sender outside the on-chain authority for the
    # type. Last, so every earlier rejection keeps its message. Version and parameters are those a block at the
    # next height would apply; this door is shared by REST, gossip ingest and the p2p transport.
    from ..state.admission_authority import AUTHORITY_GATED_TYPES, sender_authority_error
    from ..state.state_transition import get_block_version_for_height

    if tx_type not in AUTHORITY_GATED_TYPES:
        return
    next_height = _admission_next_height(session, chain_id)
    authority_error = sender_authority_error(
        session,
        chain_id,
        tx_type,
        tx_data["from"],
        block_version=get_block_version_for_height(next_height),
        block_height=next_height,
        recipient=tx_data.get("to", ""),
        payload=tx_data.get("payload"),
        fee=tx_data.get("fee", 0),
        value=tx_data.get("value", tx_data.get("amount", 0)) or 0,
    )
    if authority_error:
        raise ValueError(authority_error)


def _admission_governance_propose_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "GOVERNANCE_PROPOSE":
        return
    # v13 (see state_transition._v13_shadow_observe): apply
    # refuses a propose that does not carry the execution_payload it
    # commits to — refuse it at the door too. Below the armed height
    # the check only counts v13_would_reject_* and admission is
    # unchanged.
    from ..state.state_transition import (
        _governance_reproposal_sender_error,
        _v13_shadow_observe,
        get_block_version_for_height,
    )

    next_height = _admission_next_height(session, chain_id)
    propose_error = _v13_shadow_observe(
        session,
        chain_id,
        tx_type,
        tx_data.get("payload"),
        block_version=get_block_version_for_height(next_height),
        block_height=next_height,
        tx_hash=tx_data.get("tx_hash", ""),
    )
    if propose_error:
        raise ValueError(propose_error)
    # v42 (#5118): a re-proposal by anyone but the original sender refuses at
    # the door exactly as at apply — the attacker's re-propose never even
    # enters the pool, so honest proposers can never carry it.
    repropose_error = _governance_reproposal_sender_error(
        session,
        chain_id,
        tx_data.get("payload"),
        tx_data["from"],
        block_version=get_block_version_for_height(next_height),
        block_height=next_height,
    )
    if repropose_error:
        raise ValueError(repropose_error)


def _admission_bridge_lock_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "BRIDGE_LOCK":
        return
    # v14 (see state_transition.validate_transaction's lock branch):
    # apply refuses a lock whose leaf data is not derivable — refuse
    # it at the door too. Below the shared activation height the same
    # lock is only counted by the dry-run guard and admitted exactly
    # as before.
    from ..cross_chain.bridge_lock_guard import lock_derivation_source
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    if get_block_version_for_height(next_height) >= 14:
        payload = tx_data.get("payload")
        if lock_derivation_source(payload if isinstance(payload, dict) else {}, tx_data) == "unreadable":
            raise ValueError("BRIDGE_LOCK carries no derivable leaf data for the bridge event trie")


def _admission_escrow_fee_sweep_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "ESCROW_FEE_SWEEP":
        return
    # v11 (see state_transition.validate_transaction's sweep branch). Below the activation height the
    # type has no consensus meaning, so it is refused here rather than sealed as a plain transfer —
    # the sender/recipient gates above only apply once the type is live.
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    if get_block_version_for_height(next_height) < 11:
        raise ValueError("ESCROW_FEE_SWEEP is not active on this chain yet (state_transition_v11_height)")


def _admission_escrow_lock_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str, mempool: Any) -> None:
    """Refuse a second ESCROW_LOCK for a job that already has one pending or sealed.

    Every intake door shares this admission path, so the check covers REST,
    market, gossip and p2p submits alike. A job_id names one escrow: a second
    lock — even payload-identical, since a re-signed retry carries a new nonce
    and hash — would double-fund the custody account or leave an ambiguous
    beneficiary set (CHAIN-ESCROW-DOUBLE-LOCK-IDENTICAL-BINDING-1, #2673:
    job 97ac1ec8… locked 1.0 AIT against a 0.5 AIT job when both envelopes
    sealed on consecutive blocks). The first lock stands until it seals or
    expires; the create route adopts a pending identical-binding lock before
    it ever reaches this gate, so legitimate retries converge instead of
    erroring here.
    """
    if tx_type != "ESCROW_LOCK":
        return
    payload = tx_data.get("payload")
    job_id = payload.get("job_id") if isinstance(payload, dict) else None
    if not job_id:
        return
    from ..mempool import compute_tx_hash
    from ..state.state_transition_escrow import _escrow_lock_rows

    own_hash = compute_tx_hash(tx_data)
    if mempool is not None:
        for pending in mempool.list_transactions(chain_id):
            content = pending.content
            if not isinstance(content, dict) or content.get("type") != "ESCROW_LOCK":
                continue
            pending_payload = content.get("payload")
            if not isinstance(pending_payload, dict) or pending_payload.get("job_id") != job_id:
                continue
            if pending.tx_hash == own_hash:
                continue  # identical resubmit — mempool.add's hash dedup owns it
            raise ValueError(
                f"ESCROW_LOCK for job_id={job_id} already pending in mempool (tx {pending.tx_hash}); "
                "a job funds exactly one lock — wait for it to seal or expire"
            )
    for lock in _escrow_lock_rows(session, chain_id, str(job_id)):
        raise ValueError(f"ESCROW_LOCK for job_id={job_id} already sealed (tx {lock.tx_hash}); a job funds exactly one lock")


def _admission_gpu_deregister_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "GPU_DEREGISTER":
        return
    # v10 (see state/gpu_resources.py::gpu_deregister_error, the rule apply uses too). Below the activation
    # height the type has no consensus meaning, so it is refused here rather than sealed as a plain transfer.
    from ..state.gpu_resources import gpu_deregister_error
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    block_version = get_block_version_for_height(next_height)
    if block_version < 10:
        raise ValueError("GPU_DEREGISTER is not active on this chain yet (state_transition_v10_height)")
    deregister_error = gpu_deregister_error(
        session,
        chain_id,
        tx_data.get("payload"),
        _to_ait_address(tx_data["from"]),
        require_no_active_allocations=block_version >= 33,
    )
    if deregister_error:
        raise ValueError(deregister_error)


def _admission_gpu_deallocate_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "GPU_DEALLOCATE":
        return
    # v28 (see state/gpu_resources.py::gpu_deallocate_error, the rule apply uses too). Below the
    # activation height the type has no consensus meaning, so it is refused here rather than sealed
    # as a plain transfer — same door rule as GPU_DEREGISTER at v10.
    from ..state.gpu_resources import gpu_deallocate_error
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    if get_block_version_for_height(next_height) < 28:
        raise ValueError("GPU_DEALLOCATE is not active on this chain yet (state_transition_v28_height)")
    deallocate_error = gpu_deallocate_error(session, chain_id, tx_data.get("payload"), _to_ait_address(tx_data["from"]))
    if deallocate_error:
        raise ValueError(deallocate_error)


def _admission_gpu_allocate_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "GPU_ALLOCATE":
        return
    # v10 (see state/gpu_resources.py::gpu_allocate_deactivated_error, the rule apply uses too).
    # Unlike GPU_DEREGISTER the type itself predates v10, so below the activation height
    # admission stays exactly as it was and only the deactivated-row door applies.
    from ..state.gpu_resources import gpu_allocate_admission_error, gpu_allocate_deactivated_error
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    block_version = get_block_version_for_height(next_height)
    if block_version >= 10:
        deactivated_error = gpu_allocate_deactivated_error(session, chain_id, tx_data.get("payload"))
        if deactivated_error:
            raise ValueError(deactivated_error)
    if block_version >= 16:
        # v16 (GPU-ADMISSION-1 #384): allocation_id + existing gpu_id at the door
        # too — shared helper, same verdict as the block-time rule.
        allocate_error = gpu_allocate_admission_error(session, chain_id, tx_data.get("payload"))
        if allocate_error:
            raise ValueError(allocate_error)


def _admission_bond_lock_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "BOND_LOCK":
        return
    # v19 (see state_transition.validate_transaction's bond-lock
    # branch): a top-up on a bond row that is not status=active strands
    # the added funds — refuse it at the door too. Below the activation
    # height admission stays exactly as it was.
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    if get_block_version_for_height(next_height) >= 19:
        bond_id = (tx_data.get("payload") or {}).get("bond_id")
        if bond_id:
            existing_bond = session.exec(select(Bond).where(Bond.chain_id == chain_id, Bond.bond_id == bond_id)).first()
            if existing_bond is not None and existing_bond.status != "active":
                raise ValueError(f"BOND_LOCK top-up refused: bond {bond_id} is {existing_bond.status}, not active")


def _admission_bond_verdict_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type not in ("BOND_LOCK", "BOND_RELEASE"):
        return
    # v22 (BOND-RELEASE-001, BOND-LOCK-TOPUP-PROVIDER-MISMATCH,
    # #1166/#1167): refuse at the door what apply refuses — the
    # same shared verdict, judged at the version a block at the
    # next height would use. block_time is the door's advisory
    # estimate; the sealed block_time is authoritative at apply.
    # Below the activation height admission is unchanged.
    from ..state.state_transition import bond_tx_verdict, get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    block_version = get_block_version_for_height(next_height)
    if block_version >= 22:
        bond_error = bond_tx_verdict(
            session,
            chain_id,
            tx_type,
            tx_data.get("payload"),
            tx_data.get("from", ""),
            tx_data.get("to", ""),
            tx_data.get("value", tx_data.get("amount", 0)),
            block_version=block_version,
            block_time=datetime.now(UTC),
            block_height=next_height,
        )
        if bond_error:
            raise ValueError(bond_error)


def _admission_agent_spend_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    # v21 (AGENT-SPEND-B-1, #1142): refuse at the door what apply would
    # refuse — session lifecycle shape errors and session-bound spend
    # violations. Same verdict function apply runs at block_version of the
    # next height; admission stays inert below the gate.
    from ..state.state_transition import get_block_version_for_height as _gbv_v21

    next_height = _admission_next_height(session, chain_id)
    next_version = _gbv_v21(next_height)
    if next_version >= 21:
        from ..state.agent_spend import agent_spend_verdict

        spend_error = agent_spend_verdict(
            session,
            chain_id,
            _to_ait_address(tx_data["from"]),
            tx_type,
            tx_data.get("payload"),
            tx_data.get("amount", 0),
            next_height,
            block_version=next_version,
        )
        if spend_error:
            raise ValueError(spend_error)


def _admission_gpu_register_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "GPU_REGISTER":
        return
    # v44 (#5164): refuse at the door the strict-typing/overflow/surrogate
    # shapes the consensus verdict refuses at the same rung — one poisoned
    # registration should never reach the pool. Deliberately narrow: only
    # the v44 shapes, not the older presence checks — admission strictness
    # beyond the consensus verdict is out of scope here.
    from ..state.state_transition import get_block_version_for_height

    next_height = _admission_next_height(session, chain_id)
    if get_block_version_for_height(next_height) < 44:
        return
    from ..state.pure_state_transition_compute import _gpu_register_v44_field_error

    payload = tx_data.get("payload")
    strict_error = _gpu_register_v44_field_error(payload if isinstance(payload, dict) else {})
    if strict_error:
        raise ValueError(strict_error)


def _admission_message_gate(tx_data: dict[str, Any], tx_type: str) -> None:
    if tx_type != "MESSAGE":
        return
    # MSG-1: a payload claiming the forum namespace must be a valid
    # envelope — refuse it at the door so the signer hears why before
    # paying the fee. Opaque MESSAGE payloads (bridge internals, other
    # uses) are untouched. Index-time filtering enforces the same
    # predicate on anything a proposer seals anyway.
    from ..messaging_index import admission_error

    message_error = admission_error(tx_data.get("payload"), tx_data["from"])
    if message_error:
        from ..messaging_metrics import note_admission_rejected

        note_admission_rejected(message_error)
        raise ValueError(message_error)


def _admission_protocol_auth_gate(session: Any, chain_id: str, tx_data: dict[str, Any], tx_type: str) -> None:
    """Authoritative payload.auth check for unsigned staking-protocol transfers.

    ``gossip_transaction_drop_reason`` is a transport pre-filter; this gate
    re-verifies the same admissibility on the normalized envelope and adds
    the check that needs chain state: the signed message's nonce must equal
    the signer's live account nonce — the same rule the staking RPCs apply
    at request time — so a ``payload.auth`` captured from gossip traffic or
    a sealed block cannot be replayed once the account has moved on.
    """
    if tx_type not in _GOSSIP_ADMISSIBLE_PROTOCOL_TX_TYPES or not is_unsigned_protocol_transfer(tx_data):
        return
    if not unsigned_protocol_transfer_admissible(tx_data):
        raise ValueError("unsigned protocol transfer carries no admissible payload.auth")
    auth = (tx_data.get("payload") or {}).get("auth") or {}
    message = auth.get("message") or {}
    # The live-nonce replay check applies to the wallet-auth path only —
    # its signed message carries the account nonce it was minted against.
    # Operator-signed bodies carry no account nonce (#2457); their replay
    # bound is the one-shot auth signature (#2480): ``auth_nonce`` presence
    # was already enforced inside ``unsigned_protocol_transfer_admissible``,
    # and a signature already carried by a sealed transaction can never be
    # admitted again — envelope nonce/fee changes mint a new tx hash, so
    # hash dedup alone cannot see the replay.
    if not _protocol_auth_nonce_present(message):
        from ..protocol_escrow import (
            protocol_auth_identity_pending,
            protocol_auth_identity_sealed,
            tx_auth_identity,
        )

        identity = tx_auth_identity(tx_data)
        if identity is not None and (
            protocol_auth_identity_sealed(session, chain_id, identity) or protocol_auth_identity_pending(chain_id, identity)
        ):
            raise ValueError("payload.auth authorization already used")
        return
    signer = _to_ait_address(str(auth.get("signer")))
    account = session.get(Account, (chain_id, signer))
    if account is None or (account.nonce or 0) != message.get("nonce"):
        raise ValueError(f"stale payload.auth nonce for '{signer}' on chain '{chain_id}'")


def _validate_transaction_admission(tx_data: dict[str, Any], mempool: Any, *, tx_hash: str | None = None) -> None:
    """Validate transaction can be admitted to mempool

    ``tx_hash`` lets a caller that already hashed this exact body (the p2p
    relay computes it for its seen-key, #3875) skip the duplicate
    serialize+sha256; the value is only a serializability probe, never
    used downstream.
    """
    from ..mempool import compute_tx_hash, unencodable_text_path

    # #5248: unencodable text is refused in EVERY field at intake, before any
    # other gate — a lone surrogate is a valid str that passes every shape
    # check and then raises UnicodeEncodeError at the driver's strict UTF-8
    # bind, where one pooled entry used to kill every block-building turn for
    # an hour at zero cost. The scan is node-local admission policy, not a
    # consensus verdict: it tightens what this node accepts, never what it
    # computes for sealed history.
    bad_path = unencodable_text_path(tx_data)
    if bad_path is not None:
        raise ValueError(f"transaction field '{bad_path}' must be UTF-8 encodable")

    tx_type = _resolved_tx_type(tx_data)
    if tx_type in PREREGISTERED_CREDIT_TX_TYPES:
        raise ValueError(f"transaction type '{tx_type}' is reserved for internal issuance")

    chain_id = tx_data["chain_id"]
    _require_supported_chain(chain_id)

    if tx_hash is None:
        compute_tx_hash(tx_data)

    with session_scope() as session:
        _admission_protocol_auth_gate(session, chain_id, tx_data, tx_type)
        _check_admission_account(session, chain_id, tx_data, mempool)
        _evict_apply_rejected_occupant(session, chain_id, tx_data, mempool)
        _admission_authority_gate(session, chain_id, tx_data, tx_type)
        _admission_governance_propose_gate(session, chain_id, tx_data, tx_type)
        _admission_bridge_lock_gate(session, chain_id, tx_data, tx_type)
        _admission_escrow_fee_sweep_gate(session, chain_id, tx_data, tx_type)
        _admission_escrow_lock_gate(session, chain_id, tx_data, tx_type, mempool)
        _admission_gpu_deregister_gate(session, chain_id, tx_data, tx_type)
        _admission_gpu_deallocate_gate(session, chain_id, tx_data, tx_type)
        _admission_gpu_allocate_gate(session, chain_id, tx_data, tx_type)
        _admission_bond_lock_gate(session, chain_id, tx_data, tx_type)
        _admission_bond_verdict_gate(session, chain_id, tx_data, tx_type)
        _admission_agent_spend_gate(session, chain_id, tx_data, tx_type)
        _admission_gpu_register_gate(session, chain_id, tx_data, tx_type)
        _admission_message_gate(tx_data, tx_type)
        # Last, like the authority gate: every earlier rejection keeps its message. Off unless GPU_RETIRED_IDS is set.
        _refuse_retired_gpu(tx_type, tx_data.get("payload"))


def _fanout_dial_plan(chain_id: str) -> tuple[list[str], str]:
    """Peers and the chain to bind the dial to for a tx on ``chain_id`` (#1258).

    A peer serving several chains rejects a dial with no ``?chain=`` (1008), so
    the fan-out always says which chain it is dialling for. The peer set is the
    strict #1260 convention (``mesh_peer_urls_for_service``): the default
    chain's peers are the untagged mesh entries, any other chain's peers are
    the entries tagged for it, with no union. A non-default chain with no
    tagged peers therefore has an empty set and the caller's no-peers warning
    fires, instead of routing the tx through the default chain's peers.
    """
    from ..config import settings

    return settings.mesh_peer_urls_for_service(chain_id), chain_id


# MEM-RPC-TX-FANOUT-1 (#3837): fan-out backends are cached per
# (peer URL, dial chain) instead of constructed per transaction. The old
# path dialled a fresh websocket + auth handshake + publish-with-ack per
# peer PER SUBMIT, iterated sequentially, then shut the socket down —
# ~60s of task/socket churn per tx and unbounded concurrent dials under
# submit bursts. The wire contract is unchanged: same
# ``WebsocketGossipBackend`` class, same constructor args, same
# ``transactions.<chain>`` topic and ``new_transaction`` envelope — only
# the handshake is amortized. Entries are bound to the event loop that
# created them (websocket primitives are loop-affine); a fan-out running
# on a different loop simply misses and rebuilds. Concurrent publishes to
# one peer already serialise on the backend's per-topic connect lock, so
# in-flight fan-out work stays bounded at one publish per peer.
_FANOUT_BACKENDS: "dict[tuple[str, str], tuple[asyncio.AbstractEventLoop, Any]]" = {}
_FANOUT_BACKENDS_MAX = 256


def _reset_peer_fanout_backends() -> None:
    """Drop every cached fan-out backend (tests; shutdown uses the async close)."""
    _FANOUT_BACKENDS.clear()


async def close_peer_fanout_backends() -> None:
    """Shut down every cached fan-out backend — app lifespan shutdown hook."""
    entries = list(_FANOUT_BACKENDS.values())
    _FANOUT_BACKENDS.clear()
    for _loop, backend in entries:
        try:
            await backend.shutdown()
        # shutdown failure during fan-out teardown
        except Exception as e:  # noqa: BLE001
            _logger.debug("tx fan-out backend shutdown failed: %s", type(e).__name__)


async def _fanout_transaction_to_peers(chain_id: str, tx_data: dict[str, Any]) -> dict[str, Any]:
    """Best-effort relay of a locally submitted transaction to mesh peers.

    Each validator's mempool is a localhost DB and nothing on this host
    republishes local-bus messages to the mesh — the mesh fan-out only happens
    inside the node process's ``MeshGossipBackend.publish``. A tx submitted
    over REST therefore reaches a block only if *this* host happens to propose
    (the 8 Sep governance tx sat in hub's mempool while node1/node2/hub2
    produced empty blocks). Push the envelope to every peer's public
    ``transactions.<chain>`` gossip endpoint so each validator's own mempool
    picks it up. One hop, tx-hash deduped downstream — no loop risk.

    #2361: returns a relay summary so the submit response can say whether
    the tx actually reached a proposing host's mempool — a silent fan-out
    failure on a non-proposing host strands the tx (and its nonce slot)
    until mempool expiry.

    #3837: peers are served by cached backends (see ``_FANOUT_BACKENDS``)
    so a submit burst reuses one authenticated socket per peer instead of
    dialling per transaction. Routing through ``gossip_broker`` was
    rejected: the default-chain mesh backend covers only the untagged peer
    set (non-default chains resolve via ``_broker_for_chain``, which has
    no backend without a ``GOSSIP_BACKENDS`` local-bus entry even though
    chain-tagged peers exist), its publish also writes the local bus and
    fires per-peer tasks with no accept signal — the ``peer_relay``
    summary below could no longer be computed — and broker dedup could
    skip a resubmitted identical envelope.
    """
    from ..gossip.backends.websocket import WebsocketGossipBackend

    peer_urls, dial_chain = _fanout_dial_plan(chain_id)
    if not peer_urls:
        # The only logging below is per-URL inside the loop, so an empty peer
        # list produced no output at all and was indistinguishable from a
        # successful fan-out. Say it once: with no peers a tx submitted to a
        # non-proposing host is stranded in that host's local mempool.
        _logger.warning(
            "tx fan-out skipped for chain %s: GOSSIP_MESH_PEER_URLS is empty, so this "
            "transaction reaches a block only if this host proposes",
            chain_id,
        )
        return {"status": "skipped", "attempted": 0, "accepted": 0}

    accepted = 0
    loop = asyncio.get_running_loop()
    for url in peer_urls:
        key = (url, dial_chain)
        entry = _FANOUT_BACKENDS.get(key)
        backend = entry[1] if entry is not None and entry[0] is loop else None
        if backend is None:
            candidate = WebsocketGossipBackend(url, chain_id=dial_chain)
            try:
                await candidate.start()
            # pluggable gossip backend start surface is untyped
            except Exception as e:  # noqa: BLE001
                _logger.warning("tx fan-out to %s failed: %s", url, e)
                continue
            if len(_FANOUT_BACKENDS) >= _FANOUT_BACKENDS_MAX:
                _FANOUT_BACKENDS.clear()
            _FANOUT_BACKENDS[key] = (loop, candidate)
            backend = candidate
        try:
            await backend.publish(f"transactions.{chain_id}", {"type": "new_transaction", "tx": tx_data})
            accepted += 1
        # pluggable gossip backend publish surface is untyped
        except Exception as e:  # noqa: BLE001
            # A failed publish leaves the backend cached: its own reconnect
            # path re-dials on the next submit, which is exactly the
            # resilience the per-tx construction used to buy expensively.
            _logger.warning("tx fan-out to %s failed: %s", url, e)
    attempted = len(peer_urls)
    status = "ok" if accepted == attempted else ("failed" if accepted == 0 else "partial")
    return {"status": status, "attempted": attempted, "accepted": accepted}


# The app's main event loop, captured by the FastAPI lifespan. Sync ``def``
# endpoints run on the anyio threadpool where ``get_running_loop`` raises —
# without this registry every REST-submitted tx skipped peer fan-out and sat
# in the local mempool until this host happened to propose (#1215).
_PEER_FANOUT_LOOP: "asyncio.AbstractEventLoop | None" = None

# Strong refs for in-flight peer fan-out tasks. The event loop only holds
# scheduled tasks weakly, so a bare ``loop.create_task`` under burst could be
# GC'd mid-flight; done tasks self-discard so the set stays bounded to live
# work (#3868).
_PEER_FANOUT_TASKS: "set[asyncio.Task[dict[str, Any]]]" = set()

# Cap concurrent fan-outs under submit bursts; over the cap the relay is
# skipped with a warning (the tx still lands in the local mempool and the
# submit response reports the relay outcome, #2361).
_PEER_FANOUT_MAX_INFLIGHT = int(os.getenv("TX_FANOUT_MAX_INFLIGHT", "256"))


def set_peer_fanout_loop(loop: "asyncio.AbstractEventLoop | None") -> None:
    """Register the app's main loop for cross-thread fan-out scheduling."""
    global _PEER_FANOUT_LOOP
    _PEER_FANOUT_LOOP = loop


def _fanout_done(task: "asyncio.Task[dict[str, Any]]") -> None:
    try:
        task.result()
    # observability only
    except Exception as e:  # noqa: BLE001
        _logger.warning("tx fan-out task raised: %s", e)


def _queue_peer_fanout(
    chain_id: str, tx_data: dict[str, Any]
) -> "concurrent.futures.Future[dict[str, Any]] | asyncio.Task[dict[str, Any]] | None":
    """Fire-and-forget peer relay; never blocks or fails the submit path.

    Runs on the caller's loop when one exists (async handlers); from a sync
    handler's thread it schedules onto the lifespan-registered main loop via
    ``run_coroutine_threadsafe``. With neither, it warns — a stranded tx is a
    liveness gap, not a correctness one, so submission still succeeds.

    #2361: returns the scheduled future so the submit path can await the
    relay summary (bounded) and report whether the tx actually reached a
    proposing host's mempool.
    """
    coro = _fanout_transaction_to_peers(chain_id, tx_data)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        fallback = _PEER_FANOUT_LOOP
        if fallback is None or fallback.is_closed():
            _logger.warning("tx fan-out not scheduled for chain %s (no event loop)", chain_id)
            coro.close()
            return None
        try:
            return asyncio.run_coroutine_threadsafe(coro, fallback)
        # observability only
        except Exception as e:  # noqa: BLE001
            _logger.warning("tx fan-out scheduling failed for chain %s: %s", chain_id, e)
            coro.close()
            return None
    if len(_PEER_FANOUT_TASKS) >= _PEER_FANOUT_MAX_INFLIGHT:
        _logger.warning(
            "tx fan-out skipped for chain %s: %d fan-outs already in flight (cap %d)",
            chain_id,
            len(_PEER_FANOUT_TASKS),
            _PEER_FANOUT_MAX_INFLIGHT,
        )
        coro.close()
        return None
    task = loop.create_task(coro)
    _PEER_FANOUT_TASKS.add(task)
    task.add_done_callback(_PEER_FANOUT_TASKS.discard)
    task.add_done_callback(_fanout_done)
    return task


def _await_peer_fanout(
    future: "concurrent.futures.Future[dict[str, Any]] | asyncio.Task[dict[str, Any]] | None",
    chain_id: str,
) -> dict[str, Any] | None:
    """Bounded wait for the peer-relay summary (#2361).

    Only ``concurrent.futures.Future`` (the sync-endpoint path) can be waited
    on without deadlocking the event loop; an ``asyncio.Task`` means the
    caller is already on the loop and gets ``None`` — the relay keeps running
    fire-and-forget as before.
    """
    if future is None or not isinstance(future, concurrent.futures.Future):
        return None
    wait_seconds = float(os.getenv("TX_FANOUT_WAIT_SECONDS", "8"))
    try:
        return future.result(timeout=wait_seconds)
    except TimeoutError:
        return {"status": "pending", "attempted": None, "accepted": None}
    # observability only
    except Exception as e:  # noqa: BLE001
        _logger.warning("tx fan-out result unavailable for chain %s: %s", chain_id, e)
        return {"status": "unknown", "attempted": None, "accepted": None}


def _fanout_response_fields(relay: dict[str, Any] | None) -> dict[str, Any]:
    """Response fields reporting the peer relay outcome (#2361).

    On a non-proposing host a tx whose relay reached zero peers is stranded
    in the local mempool — it occupies its nonce slot until mempool expiry
    and rejects same-nonce replacements. Say so in the response instead of
    letting "Submitted" imply the tx can seal.

    Callers only invoke this after local mempool admission succeeded; a
    ``pending`` summary means the bounded wait timed out — informational,
    not confirmation and not proof of peer delivery.
    """
    if relay is None:
        return {}
    out: dict[str, Any] = {"peer_relay": relay}
    status = relay.get("status")
    accepted = relay.get("accepted")
    if status == "pending":
        out["info"] = (
            "transaction accepted into the local mempool; peer relay is still pending "
            "(summary wait timed out), so peer delivery is unknown; "
            "not confirmed - check transaction status for sealing"
        )
    elif status in ("failed", "skipped") and accepted == 0 and not _proposes_blocks():
        out["warning"] = (
            "transaction relay reached no mesh peers; on this non-proposing host it "
            "cannot reach a block and will hold its nonce slot until mempool expiry — "
            "retry the submit or relay it to a proposing node"
        )
    elif status == "partial":
        out["warning"] = "transaction relay reached only some mesh peers; verify it seals"
    return out


def _proposes_blocks() -> bool:
    from ..config import settings

    return bool(getattr(settings, "enable_block_production", True))


@rate_limit(rate=50, per=60)
def submit_transaction(request: Request, tx_data: TransactionRequest) -> dict[str, Any]:
    """Submit a new transaction to the mempool"""
    from ..mempool import get_mempool

    try:
        mempool = get_mempool()
        chain_id = get_chain_id(tx_data.chain_id)

        # Convert TransactionRequest to dict for normalization
        # Use validated top-level fields instead of reading from payload
        # chain_id is included so the signature verifier covers it (v0.5.17 B4:
        # prevents cross-chain replay — a tx signed for chain A cannot be
        # replayed on chain B because the signed message differs).
        tx_data_dict = {
            "from": tx_data.sender,
            "to": tx_data.recipient,
            "amount": tx_data.amount,
            "fee": tx_data.fee,
            "nonce": tx_data.nonce,
            "payload": tx_data.payload,
            "type": tx_data.type,
            "chain_id": chain_id,
            "signature": tx_data.sig,
        }

        # Verify transaction signature (Bug 4: signature was never verified)
        if not verify_transaction_signature(tx_data_dict, tx_data.sig, tx_data.sender):
            raise HTTPException(status_code=403, detail="Invalid transaction signature")

        tx_data_dict = normalize_transaction_data(tx_data_dict, chain_id)
        _validate_transaction_admission(tx_data_dict, mempool)

        tx_hash = mempool.add(tx_data_dict, chain_id=chain_id)
        fanout = _queue_peer_fanout(chain_id, tx_data_dict)

        return {
            "success": True,
            "transaction_hash": tx_hash,
            "message": "Transaction submitted to mempool",
            **_fanout_response_fields(_await_peer_fanout(fanout, chain_id)),
        }
    except HTTPException:
        # Raised deliberately above (invalid signature, etc.). HTTPException is an
        # Exception, so without this it is caught below and reissued as a 400, and
        # the caller cannot tell "you did not sign this" from "this transaction is
        # malformed".
        raise
    except ValueError as e:
        # Admission refusals (malformed amount/fee/nonce, unknown sender,
        # insufficient balance, wrong nonce) are client errors — the detail
        # is the refusal text, never internals.
        _logger.warning("Transaction rejected: %s", e)
        raise HTTPException(status_code=400, detail=f"Failed to submit transaction: {e}") from e
    except Exception as e:
        # Anything else is a node-side failure (db, mempool backend, bug): a
        # generic 5xx — echoing str(e) leaked SQL text and bound parameters
        # to unauthenticated callers (#2664).
        _logger.error("Failed to submit transaction: %s", e)
        _logger.exception("Unhandled exception")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@rate_limit(rate=200, per=60)
def get_mempool(
    request: Request,
    chain_id: str | None = None,
    limit: int = 100,
    *,
    nonce_view: bool = False,
    sender: str | None = None,
) -> dict[str, Any]:
    """Get pending transactions from mempool

    ``nonce_view`` is an opt-in read for nonce selection (#2745): pending
    entries whose exact hash already carries a durable ``rejected`` row (or
    a confirmed seal) do not occupy their nonce slot, so a retry can sign
    the freed nonce instead of sliding into the future. The default view is
    unchanged for every existing caller.

    ``sender`` scopes the listing to one sender's pending entries (#4216):
    the fee-desc top-N can push a low-fee entry past ``limit``, where a
    dedup read would mistake it for absent. The filter applies before the
    limit slice inside the mempool. ``nonce_view`` honours it too (#4446):
    completeness is then judged over the SENDER's pending set, so a
    chain-wide backlog above the page cap cannot make every per-sender
    nonce read "incomplete".

    The default listing fetches one row of lookahead and reports
    ``raw_window_truncated``/``raw_window_size`` for the pre-eviction
    window. Sealed entries are evicted after the limit slice, so the
    post-eviction transaction count alone cannot prove completeness.
    """
    from ..mempool import get_mempool

    # A negative limit used to slice every entry but the last (#1057).
    limit = max(1, min(limit, 500))
    sender_key = sender.strip().lower() if isinstance(sender, str) and sender.strip() else None

    try:
        mempool = get_mempool()
        # Hand an unspecified chain through as None so the mempool applies its
        # own settings.chain_id default. Coercing to "" defeated that default
        # ("" is not None) and filtered on a chain_id no entry carries, so a
        # populated mempool reported count: 0.
        # The opt-in view reads stored entry identities with a one-row
        # lookahead: a page plus the extra row proves the listing was
        # truncated, and a truncated view must not advertise the omitted
        # slots as free. ``entry.tx_hash`` is authoritative — recomputing
        # from content can differ for entries admitted with an explicit hash.
        if nonce_view:
            if sender_key is not None:
                # #4446: judge completeness over the sender's pending set —
                # filter before the limit+1 lookahead so a chain-wide
                # backlog cannot mark every scoped nonce view incomplete.
                # A mempool double without the sender kwarg cannot prove
                # the scoped window — "cannot classify", never a partial
                # view advertised as complete.
                get_scoped = getattr(mempool, "get_pending_entries", None)
                if get_scoped is None:
                    return _incomplete_nonce_view()
                entries = get_scoped(chain_id or None, limit=limit + 1, sender=sender_key)
            else:
                entries = mempool.list_transactions(chain_id or None, limit=limit + 1)
            if len(entries) > limit:
                return _incomplete_nonce_view()
            return _nonce_mempool_view(chain_id or None, entries)
        # Prefer entries so the stored tx_hash rides along to the response
        # (#3875): the sealed-pending probe and every /mempool client then
        # read the authoritative hash instead of re-serializing each body.
        # Mempool doubles without get_pending_entries keep the old path —
        # _drop_sealed_pending hashes each body once either way.
        #
        # Completeness must be judged BEFORE sealed-entry eviction. Fetch one
        # row of lookahead and keep the pre-eviction truncation bit: a full
        # raw page can lose rows to eviction and would otherwise read as a
        # complete short page, which is exactly the fail-open money-proof
        # shape mempool scans must never trust.
        get_entries = getattr(mempool, "get_pending_entries", None)
        if get_entries is not None:
            raw_entries = list(get_entries(chain_id=chain_id or None, limit=limit + 1, sender=sender_key))
            raw_source_len = len(raw_entries)
        else:
            raw_entries = list(mempool.get_pending_transactions(chain_id=chain_id or None, limit=limit + 1))
            raw_source_len = len(raw_entries)
            if sender_key is not None:
                # Mempool doubles without the sender kwarg: post-filter is
                # the best a top-N-only backend can do. The lookahead length
                # still bounds the unfiltered source window; a truncated
                # source window is never advertised complete.
                raw_entries = [tx for tx in raw_entries if str(tx.get("from") or tx.get("sender") or "").lower() == sender_key]
        raw_window_truncated = raw_source_len > limit
        pending_entries = raw_entries[:limit]
        pending_txs = _drop_sealed_pending(chain_id or None, mempool, pending_entries)

        return {
            "success": True,
            "transactions": pending_txs,
            "count": len(pending_txs),
            "raw_window_size": len(pending_entries),
            "raw_window_truncated": raw_window_truncated,
        }
    except Exception as e:
        if nonce_view:
            # An unreadable opt-in view must read as "cannot classify", never
            # as an empty pool — the caller's fallback would sign a nonce the
            # chain may still hold.
            return _incomplete_nonce_view()
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


def _incomplete_nonce_view() -> dict[str, Any]:
    """Explicit "cannot classify" answer for the opt-in nonce view (#2745)."""
    return {"success": False, "nonce_view_complete": False, "transactions": [], "count": 0}


def _nonce_mempool_view(chain_id: str | None, entries: "list[PendingTransaction]") -> dict[str, Any]:
    """Classify nonce occupants against the local chain without mutating the pool."""
    from ..config import settings

    resolved_chain = chain_id or settings.chain_id
    try:
        # Stored identities, not recomputed hashes: admission accepts an
        # explicit tx_hash (bridge/rollback paths), so only entry.tx_hash is
        # guaranteed to match the durable Transaction row.
        by_hash = {entry.tx_hash: entry.content for entry in entries}
        excluded: set[str] = set()
        if by_hash:
            with session_scope(resolved_chain) as session:
                tx_hash = col(Transaction.tx_hash)
                tx_status = col(Transaction.status)
                excluded = set(
                    session.exec(
                        select(tx_hash).where(
                            col(Transaction.chain_id) == resolved_chain,
                            tx_hash.in_(list(by_hash)),
                            (tx_status == "rejected")
                            | ((tx_status == "confirmed") & col(Transaction.block_height).is_not(None)),
                        )
                    ).all()
                )
        eligible = [
            {**tx, "state": "pending", "tx_hash": tx_hash} for tx_hash, tx in by_hash.items() if tx_hash not in excluded
        ]
    # inability to classify must not advertise a free slot
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Nonce mempool classification failed: %s", type(exc).__name__)
        return _incomplete_nonce_view()
    return {"success": True, "nonce_view_complete": True, "transactions": eligible, "count": len(eligible)}


def _drop_sealed_pending(
    chain_id: str | None,
    mempool: Any,
    pending_entries: "list[Any]",
) -> list[dict[str, Any]]:
    """Evict and hide pending rows the chain has already sealed (#2457).

    Block import removes included txs by hash, but protocol transfers can
    linger until the periodic reconcile sweep — and any entry whose hash
    the chain confirms must never read as ``pending``. Each entry's stored
    ``tx_hash`` is authoritative (#3875 — recomputing from content can
    differ for explicit-hash admissions and costs a serialization per tx);
    raw content dicts fall back to one canonical hash each. Ask the
    transaction table which are confirmed, evict those from the pool, tag
    the survivors ``state: "pending"`` and return their ``tx_hash`` so
    clients never re-hash the body. Best-effort: a lookup failure returns
    the unfiltered list rather than breaking the endpoint.
    """
    if not pending_entries:
        return []
    from ..config import settings
    from ..mempool import compute_tx_hash

    resolved_chain = chain_id or settings.chain_id
    # Normalize PendingTransaction entries and raw content dicts to
    # (content, stored_hash) pairs; the hash is computed lazily below only
    # for dicts that do not carry one.
    rows: list[tuple[dict[str, Any], str | None]] = []
    for item in pending_entries:
        content: Any = item if isinstance(item, dict) else getattr(item, "content", None)
        declared: Any = item.get("tx_hash") if isinstance(item, dict) else getattr(item, "tx_hash", None)
        if isinstance(content, dict):
            rows.append((content, declared if isinstance(declared, str) and declared else None))
    try:
        # One hash per entry, reused for the sealed probe, the filter and
        # the response field — was two dumps+sha256 per tx per request.
        pairs = [(content, stored or compute_tx_hash(content)) for content, stored in rows]
        with session_scope(resolved_chain) as session:
            sealed = set(
                session.exec(
                    select(Transaction.tx_hash).where(
                        Transaction.chain_id == resolved_chain,
                        Transaction.status == "confirmed",
                        Transaction.block_height.is_not(None),  # type: ignore[union-attr]
                        Transaction.tx_hash.in_([tx_hash for _, tx_hash in pairs]),  # type: ignore[attr-defined]
                    )
                ).all()
            )
        if sealed:
            mempool.reconcile_sealed(resolved_chain, sealed)
        return [{**content, "state": "pending", "tx_hash": tx_hash} for content, tx_hash in pairs if tx_hash not in sealed]
    # read-path filter is best-effort
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Sealed-pending filter skipped: %s", exc)
        return [{**content, "state": "pending", **({"tx_hash": stored} if stored else {})} for content, stored in rows]


def _market_bond_min_amount() -> int:
    return int(market_getenv("MARKET_BOND_MIN_AMOUNT", "0"))


def _has_active_bond(session, chain_id: str, provider: str, min_amount: int) -> bool:
    if min_amount <= 0:
        return True
    now = datetime.now(UTC)
    bond = session.exec(
        select(Bond).where(
            Bond.chain_id == chain_id,
            Bond.provider == _to_ait_address(provider),
            Bond.status == "active",
            Bond.amount >= min_amount,
        )
    ).first()
    if not bond:
        return False
    if bond.locked_until:
        locked_until = bond.locked_until
        if locked_until.tzinfo is None:
            locked_until = locked_until.replace(tzinfo=UTC)
        if now > locked_until:
            return False
    return True


def _enforce_market_offer_rules(
    tx_data: dict[str, Any],
    chain_id: str,
    sender: Any,
    payload: dict[str, Any],
    is_offer: bool,
    is_hardware_offer: bool,
) -> None:
    """Offer-listing preconditions: sender present, amount=0, hardware bond."""
    if not is_offer:
        return
    if not sender:
        raise HTTPException(status_code=400, detail="Sender required")
    # Offers are value-zero listings: consensus has no GPU_MARKET branch,
    # so a nonzero amount would execute as a plain transfer.
    try:
        offer_amount = int(tx_data.get("amount", 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="transaction.amount must be an integer") from None
    if offer_amount != 0:
        raise HTTPException(status_code=403, detail="Offer transactions must have amount=0")
    # P2.5: software service offers (Whisper, FFmpeg, Ollama) do not require a prior
    # on-chain bond to list; hardware bundle offers still do if the bond minimum is set.
    if is_hardware_offer:
        min_bond = _market_bond_min_amount()
        if min_bond > 0:
            with session_scope(chain_id) as session:
                if not _has_active_bond(session, chain_id, sender, min_bond):
                    raise HTTPException(
                        status_code=403,
                        detail=f"Active bond of at least {min_bond} compute-units required to list",
                    )


def _verify_market_signature(tx_data: dict[str, Any], signature: Any, sender: Any) -> dict[str, Any]:
    """Require a signature on every market tx and verify it against ``from``.

    Returns the tx dict stripped of signature/sig keys, with ``signature``
    set to the resolved signature for the verifier and normalizer.
    """
    # The V23-90 unsigned-offer exemption is closed: every transaction here
    # — offer or not — carries a secp256k1 signature verified against `from`.
    if not signature:
        raise HTTPException(status_code=403, detail="Signature required")
    if not sender:
        raise HTTPException(status_code=400, detail="Sender required")
    tx_for_verify = {k: v for k, v in tx_data.items() if k not in ("signature", "sig")}
    tx_for_verify["signature"] = signature
    if not verify_transaction_signature(tx_for_verify, signature, sender):
        raise HTTPException(status_code=403, detail="Invalid transaction signature")
    return tx_for_verify


def _admit_market_transaction(tx_data_dict: dict[str, Any], mempool: Any, chain_id: str) -> None:
    """Route a normalized market tx through admission (or the GPU_REGISTER door)."""
    # For GPU registration, use GPU_REGISTER transaction type
    if tx_data_dict.get("type") == "GPU_REGISTER":
        # This branch skips _validate_transaction_admission, so the checks it
        # owns are repeated at their admission-door order: the undecodable
        # scan first (#5274 — it is the very first verdict in the shared
        # funnel, and without it a surrogate or over-deep payload entered the
        # pool here unscanned: the audit's chain-stall payload rides exactly
        # this branch), then supported chain (an unchecked request chain_id
        # used to reach mempool.add unfiltered, minting foreign-chain mempool
        # entries and gauge series), then the retired-id door check.
        from ..mempool import unencodable_text_path

        bad_path = unencodable_text_path(tx_data_dict)
        if bad_path is not None:
            raise ValueError(f"transaction field '{bad_path}' must be UTF-8 encodable")
        _require_supported_chain(chain_id)
        _refuse_retired_gpu("GPU_REGISTER", tx_data_dict.get("payload"))
        tx_data_dict["type"] = "GPU_REGISTER"
        # GPU registration doesn't require amount transfer, only fee
        tx_data_dict["amount"] = 0
    else:
        _validate_transaction_admission(tx_data_dict, mempool)


@rate_limit(rate=50, per=60)
def submit_market_transaction(request: Request, tx_data: dict[str, Any]) -> dict[str, Any]:
    """Submit a market transaction"""
    from ..mempool import get_mempool

    try:
        mempool = get_mempool()
        chain_id_arg = tx_data.get("chain_id") or ""
        chain_id = get_chain_id(chain_id_arg)

        # Verify transaction signature before normalization
        signature = tx_data.get("signature") or tx_data.get("sig")
        sender = tx_data.get("from")
        payload = tx_data.get("payload") or {}
        is_offer = tx_data.get("type") == "GPU_MARKET" and payload.get("action") in OFFER_ACTIONS
        is_hardware_offer = is_offer and payload.get("action") == "offer"
        _enforce_market_offer_rules(tx_data, chain_id, sender, payload, is_offer, is_hardware_offer)
        tx_for_verify = _verify_market_signature(tx_data, signature, sender)

        # Normalize transaction data
        tx_data_dict = normalize_transaction_data(tx_for_verify, chain_id)

        _admit_market_transaction(tx_data_dict, mempool, chain_id)

        tx_hash = mempool.add(tx_data_dict, chain_id=chain_id)
        fanout = _queue_peer_fanout(chain_id, tx_data_dict)

        return {
            "success": True,
            "transaction_hash": tx_hash,
            "message": "Market transaction submitted to mempool",
            **_fanout_response_fields(_await_peer_fanout(fanout, chain_id)),
        }
    except HTTPException:
        # Raised deliberately above (403 for missing/invalid signature or bond).
        # Re-raise so callers can distinguish "not signed" from "malformed".
        raise
    except ValueError as e:
        # Admission refusals are client errors — see submit_transaction (#2664).
        _logger.warning("Market transaction rejected: %s", e)
        raise HTTPException(status_code=400, detail=f"Failed to submit market transaction: {e}") from e
    except Exception as e:
        _logger.error("Failed to submit market transaction: %s", e)
        _logger.exception("Unhandled exception")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


# GPU_MARKET rows that can affect /transactions/market/match (#1623): rows
# that are purchasable offers, withdrawals (cancel action, cancelled payload
# status, or a `replaces` list), or both. Everything else the type carries —
# job settlements, ratings — is dead weight the endpoint used to hydrate on
# every call. The predicate is an exact superset of what the Python logic
# below inspects: offers via OFFER_ACTIONS, self-withdrawal via the same
# is_cancel rule as withdrawn_listing_ids, and `replaces` on any non-cancel
# row. The Python checks remain the exact-match guard.
_MARKET_MATCH_CANDIDATE_EXPRESSIONS = {
    "sqlite": (
        # json_valid must gate the json_* calls through CASE: SQLite does not
        # guarantee AND/OR evaluation order, and json_type/json_extract raise
        # "malformed JSON" on corrupt payloads.
        "CASE WHEN json_valid(payload) THEN ("
        "json_extract(payload, '$.\"action\"') IN ('offer','software_offer','cancel','cancelled')"
        " OR lower(json_extract(payload, '$.\"status\"')) = 'cancelled'"
        " OR json_type(payload, '$.\"replaces\"') IS NOT NULL)"
        " ELSE 0 END"
    ),
    "postgresql": (
        "(json_typeof(payload) = 'object') AND ("
        "(payload ->> 'action') IN ('offer','software_offer','cancel','cancelled')"
        " OR lower(payload ->> 'status') = 'cancelled'"
        " OR payload -> 'replaces' IS NOT NULL)"
    ),
}


def _market_match_candidate_clause(session: Any) -> Any:
    """SQL predicate restricting GPU_MARKET rows to match-relevant payloads.

    Returns None on dialects without a JSON expression mapping — the caller
    then keeps the unfiltered scan rather than guessing at semantics.
    """
    template = _MARKET_MATCH_CANDIDATE_EXPRESSIONS.get(session.get_bind().dialect.name)
    if template is None:
        return None
    return literal_column(template)


@rate_limit(rate=10, per=60)
def match_market(request: Request, chain_id: str | None = None, limit: int = 500) -> dict[str, Any]:
    """Return active market listings that could be matched against bids."""
    from ..config import settings

    chain_id = get_chain_id(chain_id)
    # Same clamp as the other list endpoints (#1057). The semantic bound is
    # the payload predicate in SQL — a bare LIMIT on the candidate scan
    # would hide listings whose withdrawals arrive later (#1623).
    limit = clamp_limit(limit, default=500, maximum=500)
    with session_scope(chain_id) as session:
        # The semantic bound is the payload predicate in SQL — a bare LIMIT
        # on the candidate scan would hide listings whose withdrawals arrive
        # later (#1623). The #1511 newest-N window stays as a second bound so
        # an unsupported dialect (clause=None) can never scan unbounded.
        query = (
            select(Transaction)
            .where(Transaction.chain_id == chain_id)
            .where(Transaction.type == "GPU_MARKET")
            .where(Transaction.status == "confirmed")
            # Newest first so the output cap drops the oldest listings,
            # matching the /market/listings convention (bbeb9879d).
            .order_by(Transaction.id.desc())  # type: ignore[union-attr]
            .limit(max(1, settings.market_scan_max_rows))
        )
        clause = _market_match_candidate_clause(session)
        if clause is not None:
            query = query.where(clause)
        offers = session.exec(query).all()
        # Only a seller's own cancel or `replaces` hides a listing (M-1).
        withdrawn = withdrawn_listing_ids((tx.id, tx.sender, tx.payload or {}) for tx in offers)
        matches = [
            {
                "listing_id": f"tx_{tx.id}",
                "offer_tx_hash": tx.tx_hash,
                "seller": tx.sender,
                "description": (tx.payload or {}).get("description", ""),
                "service_type": (tx.payload or {}).get("service_type", ""),
                "model": (tx.payload or {}).get("model", ""),
                "price": (tx.payload or {}).get("price", 0),
                "price_unit": (tx.payload or {}).get("price_unit", ""),
                "gpu_name": (tx.payload or {}).get("gpu_name", ""),
                "gpu_device": (tx.payload or {}).get("gpu_device", ""),
                "gpu_uuid": (tx.payload or {}).get("gpu_uuid", ""),
                "gpu_model": (tx.payload or {}).get("gpu_model") or (tx.payload or {}).get("gpu_name", ""),
                "memory_gb": (tx.payload or {}).get("memory_gb"),
                "compute_capability": (tx.payload or {}).get("compute_capability", ""),
            }
            for tx in offers
            # Only listings. Excluding the cancelled ones was never enough: the
            # query selects on type alone, so every settled job came back as a
            # "match" too, projecting to a row of empty strings and price 0.
            # That inflated "total" -- eight matches where five were buyable --
            # and gave the CLI three rows of N/A to print.
            if (tx.payload or {}).get("action") in OFFER_ACTIONS
            and str((tx.payload or {}).get("status", "")).lower() != "cancelled"
            and f"tx_{tx.id}" not in withdrawn
        ]
        total = len(matches)
        return {
            "chain_id": chain_id,
            "matches": matches[:limit],
            "total": total,
            # Honest truncation flag: `total` stays the true match count so a
            # capped page never silently looks complete (#1623).
            "truncated": total > limit,
        }


def _job_id_payload_clause(session: Any, job_id: str) -> Any:
    """SQL predicate for ``payload.job_id == job_id`` on the session's dialect.

    Filter in SQL, not in Python: the other payload filters below load every
    transaction on the chain first. Settlement asks this question before paying
    a provider, so it has to stay cheap.

    The JSON *path* is inlined rather than bound. SQLModel's
    `payload["job_id"].as_string()` binds the path as a parameter, and neither
    SQLite nor Postgres can match a parameterised path against an expression
    index built on a literal one -- the plan degrades to a full scan. The
    searched value stays bound; only the fixed path is inline.
    """
    expression = _JOB_ID_INDEX_EXPRESSIONS.get(session.get_bind().dialect.name)
    if expression is not None:
        return literal_column(expression) == job_id
    return Transaction.payload["job_id"].as_string() == job_id


def _payload_filter_clauses(
    session: Any,
    island_id: str | None,
    pair: str | None,
    status: str | None,
    order_id: str | None,
    user_id: str | None = None,
) -> list[Any]:
    """SQL predicates for the island_id/pair/status/order_id/user_id payload filters."""
    clauses: list[Any] = []
    if island_id:
        clauses.append(_payload_field_clause(session, "island_id", island_id))
    if pair:
        clauses.append(_payload_field_clause(session, "pair", pair))
    if status:
        clauses.append(_payload_field_clause(session, "status", status))
    if user_id:
        clauses.append(_payload_field_clause(session, "user_id", user_id))
    if order_id:
        clauses.append(or_(*(_payload_field_clause(session, f, order_id) for f in _ORDER_ID_PAYLOAD_FIELDS)))
    return clauses


def _transaction_query(
    session: Any,
    resolved_chain_id: str,
    *,
    before_id: int | None,
    address: str | None,
    sender: str | None,
    recipient: str | None,
    transaction_type: str | None,
    job_id: str | None,
    island_id: str | None,
    pair: str | None,
    status: str | None,
    order_id: str | None,
    user_id: str | None = None,
    limit: int | None = None,
) -> Any:
    """Build the filtered, bounded newest-first transaction query."""
    # Newest first. `limit` is applied after the payload filters below, so with the
    # natural (ascending id) order a bounded query returned the OLDEST rows and
    # silently omitted recent ones -- a caller asking for "the last 40 releases" got
    # the first 40 instead. Settlement depended on that answer to decide whether a job
    # had already been paid.
    query = (
        select(Transaction).where(Transaction.chain_id == resolved_chain_id).order_by(Transaction.id.desc())  # type: ignore[union-attr]
    )
    if before_id is not None:
        # Cursor paging: rows are newest-first, so a caller walks history
        # with before_id = the lowest transaction_id it already saw.
        query = query.where(col(Transaction.id) < before_id)
    if address:
        from ..base_models import address_spellings

        spellings = address_spellings(address)
        query = query.where(col(Transaction.sender).in_(spellings) | col(Transaction.recipient).in_(spellings))

    if sender:
        from ..base_models import address_spellings

        query = query.where(col(Transaction.sender).in_(address_spellings(sender)))

    if recipient:
        from ..base_models import address_spellings

        query = query.where(col(Transaction.recipient).in_(address_spellings(recipient)))

    if transaction_type:
        # Column filter in SQL. It used to live in the Python loop below,
        # so a type-filtered call still read every row on the chain.
        query = query.where(Transaction.type == transaction_type)

    if job_id is not None:
        query = query.where(_job_id_payload_clause(session, job_id))

    # TX-QUERY-PAYLOAD-FILTER-UNBOUNDED (#1599): the payload filters used
    # to run only in the Python loop below, which forced the LIMIT to be
    # skipped — a filtered call materialised every transaction on the
    # chain. They now also bind in SQL (JSON-path predicate per dialect),
    # so the limit composes with the filters exactly like the column
    # filters above. The Python checks stay: they are the exact-match
    # guard for payload values whose JSON type is not a plain string.
    for clause in _payload_filter_clauses(session, island_id, pair, status, order_id, user_id):
        query = query.where(clause)

    # Bind the limit in SQL unconditionally — every filter above is now a
    # SQL predicate, so the bounded newest-first window IS the final
    # result set's superset and must not materialise the whole table to
    # slice it in Python (RPC-TX-QUERY-UNBOUNDED-1).
    if limit is not None:
        # An omitted/0/huge limit loaded the whole chain table (#1057);
        # `if limit` let 0 skip the clamp entirely.
        query = query.limit(max(1, min(limit or 100, 500)))
    return query


def _sealing_block_map(session: Any, resolved_chain_id: str, transactions: list[Transaction]) -> dict[int, Block]:
    """Batch-fetch sealing blocks so callers get hash/proposer without N+1
    lookups (marketplace offer confirmation reads these per anchor tx)."""
    heights = {tx.block_height for tx in transactions if tx.block_height is not None}
    block_map: dict[int, Block] = {}
    if heights:
        for b in session.exec(
            select(Block).where(
                Block.chain_id == resolved_chain_id,
                col(Block.height).in_(heights),
            )
        ).all():
            block_map[b.height] = b
    return block_map


def _tx_matches_payload_filters(
    tx: Transaction,
    island_id: str | None,
    pair: str | None,
    status: str | None,
    order_id: str | None,
    user_id: str | None = None,
) -> bool:
    """Python-side exact-match guard for the payload filters."""
    # Filter by island_id in payload
    if island_id and tx.payload.get("island_id") != island_id:
        return False

    # Filter by pair in payload
    if pair and tx.payload.get("pair") != pair:
        return False

    # Filter by status in payload
    if status and tx.payload.get("status") != status:
        return False

    # Filter by user_id in payload (#2349 — exchange-island orders --user)
    if user_id and tx.payload.get("user_id") != user_id:
        return False

    # Filter by order_id in payload
    if (
        order_id
        and tx.payload.get("order_id") != order_id
        and tx.payload.get("offer_id") != order_id
        and tx.payload.get("bid_id") != order_id
    ):
        return False
    return True


def _tx_result_row(
    tx: Transaction,
    block_map: dict[int, Block],
    finality_on: bool,
    head_for_finality: int | None,
) -> dict[str, Any]:
    sealing_block = block_map.get(tx.block_height) if tx.block_height is not None else None
    row = {
        "transaction_id": tx.id,
        "tx_hash": tx.tx_hash,
        "block_height": tx.block_height,
        "block_hash": sealing_block.hash if sealing_block else None,
        "block_proposer": sealing_block.proposer if sealing_block else None,
        "sender": tx.sender,
        "recipient": tx.recipient,
        "payload": tx.payload,
        "type": tx.type,
        "status": tx.status,
        "created_at": tx.created_at.isoformat(),
        "timestamp": tx.timestamp,
        "nonce": tx.nonce,
        "value": tx.value,
        "fee": tx.fee,
    }
    if finality_on:
        row.update(finality_view(tx.block_height, head_for_finality))
    return row


@rate_limit(rate=200, per=60)
def query_transactions(
    request: Request,
    transaction_type: str | None = None,
    island_id: str | None = None,
    pair: str | None = None,
    status: str | None = None,
    order_id: str | None = None,
    user_id: str | None = None,
    limit: int | None = 100,
    chain_id: str | None = None,
    address: str | None = None,
    job_id: str | None = None,
    sender: str | None = None,
    recipient: str | None = None,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    """Query transactions with optional filters"""
    resolved_chain_id = get_chain_id(chain_id)

    # Per-request chatter (~1.6k lines/hour under routine polling): DEBUG so the
    # default journal stays readable; the access log still records the request.
    _logger.debug(f"Query transactions for chain {resolved_chain_id}")

    with session_scope() as session:
        query = _transaction_query(
            session,
            resolved_chain_id,
            before_id=before_id,
            address=address,
            sender=sender,
            recipient=recipient,
            transaction_type=transaction_type,
            job_id=job_id,
            island_id=island_id,
            pair=pair,
            status=status,
            order_id=order_id,
            user_id=user_id,
            limit=limit,
        )

        _logger.debug(f"Query: {query}")

        # Apply filters based on payload fields
        transactions = session.exec(query).all()
        block_map = _sealing_block_map(session, resolved_chain_id, transactions)

        _logger.debug(f"Found {len(transactions)} transactions for chain {resolved_chain_id}")

        # #1268: additive finality fields (flag-guarded); one head read per call.
        finality_on = finality_fields_enabled()
        head_for_finality = head_height_in_session(session, resolved_chain_id) if finality_on else None

        results = []
        for tx in transactions:
            if not _tx_matches_payload_filters(tx, island_id, pair, status, order_id, user_id):
                continue
            results.append(_tx_result_row(tx, block_map, finality_on, head_for_finality))

        # #2632: no Python-side slice — every filter is a SQL predicate and
        # _transaction_query already clamped limit to [1, 500]. A second
        # results[:limit] reinterpreted negatives as "all but last N" and
        # emptied single-row results.

        _logger.debug(f"Returning {len(results)} transactions for chain {resolved_chain_id}")

        return results


def _mempool_pending_lookup(chain_id: str, tx_hash: str) -> dict[str, Any] | None:
    """Pending-view fallback for ``get_transaction`` (#2457).

    A transaction that is pooled but not yet sealed has no ``Transaction``
    row, so the lookup 404'd and callers could not distinguish "unknown"
    from "waiting for a block". Returns a ``state: "pending"`` view built
    from the pooled envelope, or None when the hash is not pooled here.
    """
    try:
        from ..mempool import compute_tx_hash, get_mempool

        for entry in get_mempool().list_transactions(chain_id):
            entry_hash = getattr(entry, "tx_hash", None)
            content = getattr(entry, "content", entry)
            if entry_hash == tx_hash or (
                entry_hash is None and isinstance(content, dict) and compute_tx_hash(content) == tx_hash
            ):
                view = dict(content) if isinstance(content, dict) else {"envelope": content}
                view.update({"tx_hash": tx_hash, "chain_id": chain_id, "state": "pending"})
                return view
    # lookup fallback is best-effort
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Mempool pending lookup failed for %s: %s", tx_hash, exc)
    return None


def _rejected_resubmission_view(tx: Transaction, chain_id: str, tx_hash: str) -> dict[str, Any] | None:
    """Pending mempool view for ``tx_hash`` when its durable row is rejected (#2745).

    Returns ``None`` for non-rejected rows and when nothing is pending — the
    caller then answers from the stored row as before.
    """
    if tx.status != "rejected":
        return None
    pending = _mempool_pending_lookup(chain_id, tx_hash)
    if pending is None:
        return None
    pending["previously_rejected"] = True
    return pending


def _rejection_metadata_fields(tx: Transaction) -> dict[str, Any]:
    """``rejected_*`` fields parsed from ``tx_metadata`` for rejected rows.

    Apply-time rejections carry their reason in ``tx_metadata`` (#669);
    callers (e.g. the agent-coordinator escrow reconcile, #2744) use it to
    tell *why* a hash will never seal. Gated on status so a resurrected
    confirmed row never advertises its earlier rejection (#2745), and
    tolerant of the plain-text notes import-side rejection rows carry.
    """
    if tx.status != "rejected" or not tx.tx_metadata:
        return {}
    try:
        meta = json.loads(tx.tx_metadata)
    except (TypeError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    return {key: meta[key] for key in ("rejected_reason", "rejected_at_height", "rejected_at") if key in meta}


@rate_limit(rate=200, per=60)
def get_transaction(request: Request, tx_hash: str, chain_id: str | None = None) -> dict[str, Any]:
    """Look up one transaction by hash (V23-66).

    The chain could describe its transactions in bulk but could not answer "do you have
    this one", so nothing outside it could check a hash it had recorded. That matters for
    any record kept beside the chain rather than in it — the coin-request database stores
    a `transaction_hash` against every executed request, and a chain reset leaves those
    hashes pointing at transactions that no longer exist, with no way to find out.
    """
    # `get_chain_id` falls back to this node's own chain only for None — an empty string is
    # returned as-is, and `chain_id == ""` matches no transaction, so an omitted parameter
    # 404'd every hash on the chain until this said `or None`.
    resolved_chain_id = get_chain_id(chain_id or None)
    with session_scope() as session:
        tx = session.exec(
            select(Transaction).where(Transaction.chain_id == resolved_chain_id, Transaction.tx_hash == tx_hash)
        ).first()
        if tx is None:
            pending = _mempool_pending_lookup(resolved_chain_id, tx_hash)
            if pending is not None:
                return pending
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Transaction {tx_hash} not found")
        # #2745: the tx hash is content-deterministic, so resubmitting a
        # previously rejected transaction rebuilds the identical hash and
        # mempool admission accepts it again. A live pending entry must win
        # over the stale rejected row — otherwise every status read reports
        # a dead letter while a valid resubmission waits to seal (apply
        # resurrects the row to confirmed). Once the resubmission dies or
        # seals, the rejected/confirmed row is the answer again.
        live = _rejected_resubmission_view(tx, resolved_chain_id, tx_hash)
        if live is not None:
            return live
        body: dict[str, Any] = {
            "transaction_id": tx.id,
            "tx_hash": tx.tx_hash,
            "chain_id": tx.chain_id,
            "block_height": tx.block_height,
            "sender": tx.sender,
            "recipient": tx.recipient,
            "payload": tx.payload,
            "type": tx.type,
            "status": tx.status,
            "created_at": tx.created_at.isoformat(),
            "timestamp": tx.timestamp,
            "nonce": tx.nonce,
            "value": tx.value,
            "fee": tx.fee,
        }
        # Apply-time rejections carry their reason in tx_metadata (#669);
        # surface it so callers (e.g. the agent-coordinator escrow reconcile,
        # #2744) can tell *why* a hash will never seal instead of seeing a
        # bare "rejected". Gated on status so a resurrected confirmed row
        # never advertises its earlier rejection (#2745).
        body.update(_rejection_metadata_fields(tx))
        if finality_fields_enabled():
            body.update(finality_view(tx.block_height, head_height_in_session(session, resolved_chain_id)))
        return body


@rate_limit(rate=200, per=60)
def get_sealed_governance_proposal(request: Request, proposal_id: str, chain_id: str | None = None) -> dict[str, Any]:
    """Look up the sealed GOVERNANCE_PROPOSE transaction for ``proposal_id``
    (GAP-PROPOSAL-SHOW-1).

    The v13 EXECUTE binds to the ``execution_payload`` its PROPOSE sealed, and
    until now the only way to see that payload was a chain-DB read. The
    transaction table is canonical — every node resolves the same row — so the
    answer is identical wherever it is asked. Returns the full sealed payload
    (which carries ``execution_payload`` inside it) plus whether an EXECUTE
    for the proposal already sealed.
    """
    resolved_chain_id = get_chain_id(chain_id or None)
    with session_scope() as session:
        # #5162: the route resolves through the same helper the execution
        # binding uses — the informational answer can never disagree with
        # validation. The version is the one a block at the next height would
        # carry, since a client reading this builds an EXECUTE that lands
        # there; the unbounded scan is exactly the bounded scan at that
        # height, because everything sealed is strictly below it. Pre-rung
        # chains resolve with the legacy single-term order, byte-identical.
        from ..state.state_transition import _sealed_propose_row, get_block_version_for_height

        head = head_height_in_session(session, resolved_chain_id)
        propose = _sealed_propose_row(
            session,
            resolved_chain_id,
            proposal_id,
            None,
            block_version=get_block_version_for_height((head or 0) + 1),
        )
        if propose is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No sealed GOVERNANCE_PROPOSE for proposal_id={proposal_id}",
            )
        from ..state.state_transition import evaluate_governance_executions

        executed_rows = evaluate_governance_executions(session, resolved_chain_id, proposal_id)
        applied_execute = next((row for row, applied in executed_rows if applied), None)
        # #5118: the lineage facts a signing layer needs to detect a stranger
        # re-proposal before it signs the newest payload. The set mirrors the
        # v42 gate exactly — sealed-history rows only (``block_height`` not
        # NULL, never ``rejected``/``failed``). ``original_sender`` is the
        # sender of the earliest such row; ``reproposal_sender_consistent``
        # compares every row's sender against it (canonical EIP-55 both
        # sides) and stays None when a single propose exists — there is
        # nothing to be inconsistent with. Pre-v42 chains may carry a
        # stranger row; the fields expose it instead of hiding it.
        from ..base_models import _to_ait_address

        lineage = session.exec(
            select(Transaction)
            .where(
                Transaction.chain_id == resolved_chain_id,
                Transaction.type == "GOVERNANCE_PROPOSE",
                Transaction.payload["proposal_id"].as_string() == proposal_id,
                col(Transaction.block_height).isnot(None),
                col(Transaction.status).notin_(("rejected", "failed")),
            )
            .order_by(Transaction.block_height.asc())  # type: ignore[union-attr]
        ).all()
        original_sender = lineage[0].sender if lineage else None
        original_canonical = _to_ait_address(original_sender or "")
        senders = {_to_ait_address(row.sender or "") for row in lineage}
        consistent: bool | None = None
        if len(lineage) > 1:
            consistent = len(senders) == 1 and (not senders or senders == {original_canonical})
        return {
            "proposal_id": proposal_id,
            "tx_hash": propose.tx_hash,
            "block_height": propose.block_height,
            "sender": propose.sender,
            "type": propose.type,
            "status": propose.status,
            "created_at": propose.created_at.isoformat() if propose.created_at else None,
            "payload": propose.payload,
            "execution_payload": (propose.payload or {}).get("execution_payload"),
            "original_sender": original_sender,
            "propose_count": len(lineage),
            "reproposal_sender_consistent": consistent,
            # #5252: ``executed`` is apply-truth, not transaction existence.
            # The handler declines executions silently while the transaction
            # seals normally, so existence never was execution truth — a
            # sealed-but-declined EXECUTE flipped this flag and every consumer
            # (the cross-chain reconcile, the direct execution path, manual
            # probes) reported a refused execution as executed. The evaluation
            # below is the same canonical-rows reconstruction the handler's
            # v48 duplicate check runs, so this informational answer can never
            # diverge from what the chain actually did (#5155).
            "executed": applied_execute is not None,
            "execute_tx_hash": applied_execute.tx_hash if applied_execute else None,
            "execute_block_height": applied_execute.block_height if applied_execute else None,
        }
