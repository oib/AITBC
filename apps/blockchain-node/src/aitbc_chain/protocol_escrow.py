"""Protocol-owned escrow addresses and the queue helper for protocol transfers.

Staking and bounty balances used to be moved by the RPC handlers themselves:
the handler opened a session, did ``account.balance -= amount`` and committed.
That is the same defect class that froze the fleet on 2026-09-03. The block
header ``state_root`` is a full scan of the ``account`` table
(``state.state_root_utils.compute_state_root_full``), so any balance committed
outside block processing makes the computed root disagree with the parent
header and the proposer refuses to build with "Parent state mismatch".

The fix is the one the bond subsystem already uses: value moves only inside a
block, by an ordinary transfer to or from a protocol escrow address.

* A *lock* is a transfer ``user -> escrow``.
* A *release* is a transfer ``escrow -> user``.

Both are ordinary transfers as far as consensus is concerned, so they need no
new transaction type in the state transition: ``poa`` fills in the sender's
nonce from the account, the state transition creates the recipient on first
credit, and followers replay the identical transfer through
``sync_block_import``. The ``type`` field is descriptive only -- it exists so
the transaction is legible in explorers and logs.

The escrow addresses are derived from a keccak label and therefore have **no
private key**. Nobody can produce a signature that recovers to one, so a
release can never be forged through ``/rpc/transaction`` (which verifies the
signature against the sender before admitting anything to the mempool). Only
this node's own code can originate one. That is the same property that makes
pre-registered credit magic senders safe.
"""

from __future__ import annotations

import os
import re
from typing import Any

from aitbc.crypto.signature_recovery import canonical_address

from .base_models import _to_ait_address
from .logger import get_logger

_logger = get_logger(__name__)


def _derive(env_var: str, default_address: str) -> str:
    configured = os.getenv(env_var, "")
    if configured:
        return canonical_address(configured)
    return default_address


# Consensus staking (/rpc/staking/stake) and the agent-economy stake records
# share one escrow: both hold user principal that is returned on withdrawal.
# The defaults are precomputed canonical forms of
# ``canonical_address("0x" + keccak(<label>).hex()[:40])`` — literals so this
# module does not import eth_utils at load time (#3851); the env vars still
# override. Pinned against the derivation by
# tests/test_eth_utils_lazy_import_3851.py.
_STAKE_ESCROW_ADDRESS = _derive(
    "STAKE_ESCROW_ADDRESS", "0x52917d68ae08046c8CC90E7f0cD158Bf182b0249"
)  # keccak(b"aitbc.stake.escrow")
_BOUNTY_ESCROW_ADDRESS = _derive(
    "BOUNTY_ESCROW_ADDRESS", "0xca3DE80a4E5f2F6784a5ca3D66F61350A5d71641"
)  # keccak(b"aitbc.bounty.escrow")
_HTLC_ESCROW_ADDRESS = _derive(
    "HTLC_ESCROW_ADDRESS", "0xEFe92E1E02046855CbE561B2c9f3B5c1e266EFd1"
)  # keccak(b"aitbc.htlc.escrow")


def stake_escrow_address() -> str:
    """AIT-form address of the staking escrow."""
    return _to_ait_address(_STAKE_ESCROW_ADDRESS)


def bounty_escrow_address() -> str:
    """AIT-form address of the bounty escrow."""
    return _to_ait_address(_BOUNTY_ESCROW_ADDRESS)


def htlc_escrow_address() -> str:
    """AIT-form address of the cross-chain HTLC escrow."""
    return _to_ait_address(_HTLC_ESCROW_ADDRESS)


def is_protocol_escrow(address: str) -> bool:
    """Return True if ``address`` is one of the keyless protocol escrows."""
    try:
        canonical = canonical_address(address)
    except (TypeError, ValueError):
        return False
    return canonical in {_STAKE_ESCROW_ADDRESS, _BOUNTY_ESCROW_ADDRESS, _HTLC_ESCROW_ADDRESS}


def queue_protocol_transfer(
    *,
    sender: str,
    recipient: str,
    amount: int,
    chain_id: str,
    tx_type: str,
    payload: dict[str, Any] | None = None,
    auth: dict[str, Any] | None = None,
) -> str:
    """Queue a protocol-initiated transfer and return its transaction hash.

    The balance change happens when the transaction is included in a block --
    never here. Callers must not touch the ``account`` table themselves.

    The transaction carries no top-level signature. That is deliberate and
    safe: the state transition only verifies a signature when one is present,
    and the public submit endpoint rejects anything whose signature does not
    recover to the sender, so an unsigned transfer cannot be injected from
    outside. The fee is 0 because these are protocol-internal movements of the
    user's own principal, matching BOND_RELEASE and BOND_SLASH.

    ``auth`` carries the authorization evidence the RPC layer verified into
    the block record: ``{"signer", "message", "signature"}`` where ``message``
    is the exact dict the signer signed (canonical JSON, keccak, secp256k1 —
    ``verify_request_signature``). ``validate_transaction`` re-verifies it
    when present, so the ledger records *who approved* a lock/release rather
    than trusting the serving node. Protocol-initiated transfers with no
    requesting user (e.g. AUTO_STAKE reinvestment) carry no auth.
    """
    if amount <= 0:
        raise ValueError(f"Protocol transfer amount must be positive, got {amount}")

    from .mempool import get_mempool

    sender_address = _to_ait_address(sender)
    tx_data: dict[str, Any] = {
        "from": sender_address,
        "to": _to_ait_address(recipient),
        "amount": int(amount),
        "fee": 0,
        # The sender's current account nonce at admission (#2457) so
        # pending/status surfaces show a real value instead of the old 0
        # placeholder. Consensus still rewrites it to the live nonce at
        # apply time (unsigned protocol writes are nonce-exempt), and peers
        # adopt the gossiped envelope verbatim, so the stamped value only
        # needs to be a faithful snapshot — never authoritative.
        "nonce": _sender_account_nonce(chain_id, sender_address),
        "type": tx_type,
        "payload": payload or {},
        "chain_id": chain_id,
    }
    if auth is not None:
        tx_data["payload"]["auth"] = dict(auth)
    # #2728: every other intake (REST, ai_services, P2P relay) runs
    # normalize_transaction_data before mempool admission — it adds the
    # "value" alias and an explicit "signature": null, both of which feed
    # compute_tx_hash. This path used to hash the raw dict, so the hash it
    # returned matched only a local seal: any peer sealed the normalized
    # content under a different hash and the reported transaction_hash
    # 404'd forever. Normalize first so local and peer envelopes — and
    # therefore the sealed tx hash — are identical everywhere.
    from .rpc.utils import normalize_transaction_data

    tx_data = normalize_transaction_data(tx_data, chain_id)
    tx_hash = get_mempool().add(tx_data, chain_id=chain_id)
    _relay_protocol_transfer(chain_id, tx_data)
    return tx_hash


def _sender_account_nonce(chain_id: str, address: str) -> int:
    """Current confirmed nonce of ``address`` on ``chain_id`` (#2457).

    Best-effort: an unreadable account table or missing row yields 0, which
    is exactly the placeholder value this replaced — stamping can never be
    worse than the status quo.
    """
    try:
        from sqlmodel import select

        from .base_models import Account
        from .database import session_scope

        with session_scope(chain_id) as session:
            account = session.exec(select(Account).where(Account.chain_id == chain_id, Account.address == address)).first()
            return int(account.nonce or 0) if account is not None else 0
    # display-only stamp; apply rewrites regardless
    except Exception:  # noqa: BLE001
        return 0


def _relay_protocol_transfer(chain_id: str, tx_data: dict[str, Any]) -> None:
    """Best-effort peer fan-out for a queued protocol transfer (#2396).

    ``get_mempool().add`` writes only this host's local mempool — nothing
    republishes it. The REST submit path relays via ``_queue_peer_fanout``
    (#2361), but this helper bypassed it, so a stake/unstake/bounty request
    served by a non-proposing host returned a tx hash for a transaction no
    proposer ever saw. Schedule the same relay; the local entry remains as
    fallback for the case where this host does propose.
    """
    try:
        from .rpc.transactions import _queue_peer_fanout
    except ImportError:
        return
    try:
        _queue_peer_fanout(chain_id, tx_data)
    except (RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
        _logger.debug("protocol transfer peer fan-out not scheduled: %s", e)


def protocol_transfers_active(session: Any, chain_id: str) -> bool:
    """Whether a protocol-escrow transfer queued now could seal.

    True only when the v17 ``payload.auth`` admission is armed for the
    block that would seal next. The BNT-2 surfaces refuse up front while
    this is False so a request can never again queue a transfer that sits
    pending forever — the same honesty the unconditional 410 gave at v9–16.
    """
    from sqlmodel import func, select

    from .models import Block
    from .state.state_transition import get_block_version_for_height

    head = session.exec(select(func.max(Block.height)).where(Block.chain_id == chain_id)).first()
    next_height = (head or 0) + 1
    return get_block_version_for_height(next_height) >= 17


# Payload keys are inlined into the SQL text below (a bound path cannot use
# the expression index, see _JOB_ID_INDEX_EXPRESSIONS in rpc/transactions.py),
# so only plain identifiers may reach the f-string. Callers pass fixed
# strings like "stake_id"/"agent_stake_id"/"bounty_id".
_PAYLOAD_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _payload_text_expr(session: Any, payload_key: str) -> Any | None:
    """SQL expression for ``str(payload.get(payload_key, ""))`` semantics.

    Returns a ``literal_column`` comparing-ready text expression, or None on
    dialects/keys where the SQL form is unsafe — callers then keep the
    Python-side filter over the unfiltered candidate set (the old behaviour).

    ``->>``/``json_extract`` yield SQL NULL for a missing key, while the Python
    match treats missing as ``""`` — ``coalesce(..., '')`` keeps the two
    equivalent for the id values callers actually pass. A JSON ``null``
    payload value reads as SQL NULL too (``""`` here vs ``"None"`` in Python);
    no caller passes ``"None"``/``""`` as ``payload_value``, so the divergence
    is unreachable.
    """
    if not _PAYLOAD_KEY_RE.fullmatch(payload_key):
        return None
    from sqlalchemy import literal_column

    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        # CAST keeps numeric payload values comparable as text, matching the
        # Python-side str() comparison.
        return literal_column(f"""coalesce(CAST(json_extract(payload, '$."{payload_key}"') AS TEXT), '')""")
    if dialect == "postgresql":
        return literal_column(f"""coalesce((payload ->> '{payload_key}'), '')""")
    return None


def _confirmed_lock_candidates(
    session: Any,
    chain_id: str,
    tx_type: str,
    payload_key: str,
    payload_value: Any,
) -> list[Any]:
    """Sealed transactions of ``tx_type`` tagged with the payload key/value.

    The payload predicate is pushed into SQL when the dialect supports the
    text extraction (#1519) so a lookup does not hydrate every sealed lock of
    the type; the Python ``str()`` comparison still runs on the (now small)
    candidate set, keeping semantics identical on every dialect.
    """
    from sqlmodel import select

    from .models import Transaction

    stmt = select(Transaction).where(
        Transaction.chain_id == chain_id,
        Transaction.type == tx_type,
        Transaction.block_height.is_not(None),  # type: ignore[union-attr]
    )
    expr = _payload_text_expr(session, payload_key)
    if expr is not None:
        stmt = stmt.where(expr == str(payload_value))
    candidates = session.exec(stmt).all()
    return [tx for tx in candidates if str((tx.payload or {}).get(payload_key, "")) == str(payload_value)]


def protocol_transfer_confirmed(
    session: Any,
    chain_id: str,
    tx_type: str,
    payload_key: str,
    payload_value: Any,
    *,
    sender: str | None = None,
    recipient: str | None = None,
) -> bool:
    """Return True once the identified lock transaction is in a block.

    A release must never be queued against a lock that has not landed. The
    domain rows (``stake``, ``agent_stake``, ``bounty_contract``) are written by
    the RPC handler as soon as the lock is queued, because they are not part of
    the state root and so cannot desynchronise it -- but that means a row can
    exist while its funds are still in the mempool, or while the lock has been
    dropped outright (the proposer skips a transfer whose sender has since spent
    the balance). Releasing on the strength of the row alone would pay out of
    the shared escrow, taking principal that belongs to other stakers.

    Matching is by payload key rather than a stored hash so that no column has
    to be added to tables the migration chain cannot rebuild.
    """
    candidates = _confirmed_lock_candidates(session, chain_id, tx_type, payload_key, payload_value)
    return bool(_scope_lock_txs(candidates, sender, recipient))


def _scope_lock_txs(txs: list[Any], sender: str | None, recipient: str | None) -> list[Any]:
    """Narrow confirmed lock candidates to envelope sender/recipient (#3025).

    Payload ids like ``bounty_id``/``agent_stake_id`` are caller-chosen and
    only unique per node, so a bare payload match also returns *foreign*
    locks under a colliding id. ``sender``/``recipient`` compare canonically
    on both sides — same convention as the #3000 stake scoping.
    """
    if sender is None and recipient is None:
        return txs
    want_sender = _to_ait_address(str(sender)) if sender is not None else None
    want_recipient = _to_ait_address(str(recipient)) if recipient is not None else None
    out = []
    for tx in txs:
        if want_sender is not None and _to_ait_address(str(tx.sender or "")) != want_sender:
            continue
        if want_recipient is not None and _to_ait_address(str(tx.recipient or "")) != want_recipient:
            continue
        out.append(tx)
    return out


def confirmed_lock_txs(
    session: Any,
    chain_id: str,
    tx_type: str,
    payload_key: str,
    payload_value: Any,
    *,
    sender: str | None = None,
    recipient: str | None = None,
) -> list[Any]:
    """Confirmed lock transactions tagged with ``payload_key == payload_value``.

    Returns the Transaction rows themselves so callers can name them in a
    release's ``lock_tx_hashes`` — the v4 consensus check resolves the release
    against these replicated records rather than node-local domain rows.

    ``sender``/``recipient`` optionally scope the claim set to one envelope
    party — required when the payload key is not globally unique (#3025).
    """
    candidates = _confirmed_lock_candidates(session, chain_id, tx_type, payload_key, payload_value)
    return _scope_lock_txs(candidates, sender, recipient)


def stake_row_lock_confirmed(session: Any, chain_id: str, row: Any) -> bool:
    """#5075: positive sealed proof that this Stake row's lock landed.

    ``stake_tokens`` writes the row active before the STAKE_LOCK seals; a
    lock rejected at apply or evicted from the mempool leaves the row
    reading as real stake — consensus weight, governance voting power,
    balance-tracker "staked" — backed by nothing (#2630 covers only the
    refused-queue case). Every counting site must require this proof.

    Resolution order:

    * Rows carrying recorded ``lock_tx_hashes`` (#5069) are backed when any
      recorded hash resolves to a money-sealed STAKE_LOCK. The recorded set
      is authoritative — no payload fallback — exactly as in the release
      selection, because the payload ``stake_id`` is a per-node number that
      collides across nodes.
    * Rows predating recording (NULL) fall back to the legacy match: a
      confirmed STAKE_LOCK whose payload names this row id, sent by the
      row's owner, for exactly the row's amount. The cross-node collision
      residual (same owner, same row number, same amount on two nodes) is
      accepted for legacy rows exactly as in #5069 — the row is local and
      votes never propagate, so a false positive cannot compound anywhere.
    """
    from sqlmodel import col, select

    from .models import Transaction

    recorded = list(getattr(row, "lock_tx_hashes", None) or [])
    if recorded:
        found = session.exec(
            select(Transaction).where(
                Transaction.chain_id == chain_id,
                col(Transaction.tx_hash).in_(recorded),
                Transaction.type == "STAKE_LOCK",
                Transaction.status == "confirmed",
                Transaction.block_height.is_not(None),  # type: ignore[union-attr]
            )
        ).first()
        return found is not None
    locks = confirmed_lock_txs(session, chain_id, "STAKE_LOCK", "stake_id", str(row.id), sender=row.address)
    # Belt and suspenders: confirmed_lock_txs keys on the block-height
    # presence, which today implies confirmed because rejected writebacks
    # are height-less by contract (poa_proposal_gates) — the explicit
    # status check keeps the backing proof correct even if that writeback
    # shape ever changes.
    return any(int(tx.value or 0) == int(row.amount) and tx.status == "confirmed" for tx in locks)


def confirmed_lock_total(
    session: Any,
    chain_id: str,
    tx_type: str,
    payload_key: str,
    payload_value: Any,
    *,
    sender: str | None = None,
    recipient: str | None = None,
) -> int:
    """Total value of the confirmed lock transfers tagged with this key.

    A stake can be topped up, so a single boolean is not enough to authorise a
    release: the escrow must actually hold the full principal being returned.
    Callers compare this against the record amount before queueing a release.
    """
    return sum(
        int(tx.value or 0)
        for tx in confirmed_lock_txs(
            session, chain_id, tx_type, payload_key, payload_value, sender=sender, recipient=recipient
        )
    )


def release_consumes_locks(release_tx: Any, own_hashes: set[str]) -> bool:
    """#5069: True when a sealed STAKE_RELEASE spent any of the row's own locks.

    Both release producers scope their "is this row already released" reads
    by lock consumption, because the id the read keys on is not globally
    unique — a colliding row's payout must not heal or block this one. A
    release too old to carry ``payload.lock_tx_hashes`` cannot be disproven,
    so it still counts (legacy semantics).
    """
    claimed = (release_tx.payload or {}).get("lock_tx_hashes")
    if not isinstance(claimed, list) or not claimed:
        return True
    return any(str(h) in own_hashes for h in claimed)


class LockSelectionRefusal(Exception):
    """#5069: a release must not be built for this row right now.

    ``retryable`` marks the cases that clear on their own — a lock still
    waiting for inclusion — versus an inconsistent or ambiguous lock set
    that only an operator can untangle.
    """

    def __init__(self, detail: str, *, retryable: bool) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retryable = retryable


def _exact_sum_subsets(candidates: list[Any], amount: int) -> list[list[Any]]:
    """Every subset of candidates whose values sum exactly to ``amount``.

    Only called when the full set overshoots, so proper subsets are the
    interesting ones. Lock counts in this pathological territory are tiny
    in practice; the caller caps the candidate count before enumerating.
    """
    from itertools import combinations

    matches: list[list[Any]] = []
    for r in range(1, len(candidates) + 1):
        for combo in combinations(candidates, r):
            if sum(int(tx.value or 0) for tx in combo) == amount:
                matches.append(list(combo))
    return matches


def select_row_locks(
    session: Any,
    chain_id: str,
    payload_key: str,
    payload_value: Any,
    *,
    sender: str,
    amount: int,
    recorded_hashes: list[str] | None = None,
) -> list[Any]:
    """#5069: the exact STAKE_LOCK transactions this row's release must name.

    ``stake_id``/``agent_stake_id`` is not globally unique, so one owner can
    hold two stakes under one number on two nodes. Naming every owner lock
    carrying the number — the pre-fix behaviour — burned the other stake's
    principal below v36 and dies at consensus exact-sum from v36, either way
    after the row already flipped.

    With ``recorded_hashes`` the selection is exactly that set: every hash
    must resolve to a confirmed lock the owner sent, and their sum must
    equal the row amount. Without it (legacy rows) the owner-scoped
    candidates are disambiguated by exact sum — a unique matching subset
    wins, zero or several is a refusal. Raises ``LockSelectionRefusal`` in
    every case where building the release would strand value.
    """
    if recorded_hashes:
        return _recorded_row_locks(session, chain_id, recorded_hashes, sender=sender, amount=amount)
    return _legacy_row_locks(session, chain_id, payload_key, payload_value, sender=sender, amount=amount)


def _recorded_row_locks(
    session: Any,
    chain_id: str,
    recorded_hashes: list[str],
    *,
    sender: str,
    amount: int,
) -> list[Any]:
    """The recorded half of ``select_row_locks``: exactly the named hashes,
    each confirmed, owner-sent, and summing exactly to the row amount."""
    from sqlmodel import select

    from .models import Transaction

    locks: list[Any] = []
    missing: list[str] = []
    for h in recorded_hashes:
        lock = session.exec(
            select(Transaction).where(
                Transaction.chain_id == chain_id,
                Transaction.tx_hash == h,
                Transaction.type == "STAKE_LOCK",
                Transaction.block_height.is_not(None),  # type: ignore[union-attr]
            )
        ).first()
        if lock is None:
            missing.append(h)
        else:
            locks.append(lock)
    if missing:
        raise LockSelectionRefusal(
            f"lock transaction{'s' if len(missing) != 1 else ''} not yet confirmed on-chain; "
            "retry once the lock is included in a block",
            retryable=True,
        )
    owner = _to_ait_address(str(sender))
    if any(_to_ait_address(str(tx.sender or "")) != owner for tx in locks):
        raise LockSelectionRefusal(
            "recorded lock set does not belong to this stake's owner; operator review required",
            retryable=False,
        )
    total = sum(int(tx.value or 0) for tx in locks)
    if total != amount:
        raise LockSelectionRefusal(
            f"recorded lock total {total} does not equal the stake amount {amount}; operator review required",
            retryable=False,
        )
    return locks


def _legacy_row_locks(
    session: Any,
    chain_id: str,
    payload_key: str,
    payload_value: Any,
    *,
    sender: str,
    amount: int,
) -> list[Any]:
    """The legacy half of ``select_row_locks``: exact-sum disambiguation over
    the owner-scoped candidates, refusing when the set cannot be proven."""
    candidates = confirmed_lock_txs(session, chain_id, "STAKE_LOCK", payload_key, payload_value, sender=sender)
    if not candidates:
        raise LockSelectionRefusal(
            "lock is not yet confirmed on-chain; retry once it is included in a block",
            retryable=True,
        )
    total = sum(int(tx.value or 0) for tx in candidates)
    if total == amount:
        # Positive values make the full set the unique exact subset — the
        # normal single-lock and clean top-up shapes land here.
        return candidates
    if total < amount:
        raise LockSelectionRefusal(
            f"stake is not fully confirmed on-chain ({total} of {amount} locked); "
            "retry once the lock transactions are in a block",
            retryable=True,
        )
    if len(candidates) > 16:
        raise LockSelectionRefusal(
            f"{len(candidates)} locks share this stake number; too many to disambiguate safely — operator review required",
            retryable=False,
        )
    matches = _exact_sum_subsets(candidates, amount)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LockSelectionRefusal(
            f"no combination of the confirmed locks sums exactly to the stake amount {amount}; operator review required",
            retryable=False,
        )
    raise LockSelectionRefusal(
        f"several lock combinations sum exactly to the stake amount {amount}; refusing to guess — operator review required",
        retryable=False,
    )


def tx_auth_signature(tx_data: dict[str, Any]) -> str | None:
    """The ``payload.auth.signature`` of an envelope, if any.

    Retained for diagnostics only — the one-shot burn no longer keys on
    the raw signature string (#2485): hex re-encodings (case, ``0x``
    prefix) verify identically but compare unequal, which let a copied
    auth replay past the #2480 dedup. The burn identity is
    ``tx_auth_identity``.
    """
    payload = tx_data.get("payload")
    if not isinstance(payload, dict):
        return None
    auth = payload.get("auth")
    if not isinstance(auth, dict):
        return None
    signature = auth.get("signature")
    return str(signature) if signature else None


def tx_auth_identity(tx_data: dict[str, Any]) -> str | None:
    """The one-shot identity of an operator authorization (#2480/#2485).

    ``"<signer-lower>:<auth_nonce>"`` — both fields live *inside* the
    signed message, so a replayed ``payload.auth`` cannot alter them
    without invalidating the signature, and signature re-encodings are
    irrelevant because the signature itself is never the key. Returns
    ``None`` for auths without ``auth_nonce`` (legacy/wallet shapes) —
    those are refused at admission and at v29+ apply anyway, so they
    have no admissible replay path to dedup.
    """
    payload = tx_data.get("payload")
    if not isinstance(payload, dict):
        return None
    auth = payload.get("auth")
    if not isinstance(auth, dict):
        return None
    message = auth.get("message")
    if not isinstance(message, dict):
        return None
    nonce = message.get("auth_nonce")
    signer = auth.get("signer")
    if not isinstance(nonce, str) or not nonce.strip() or not signer:
        return None
    return f"{str(signer).strip().lower()}:{nonce.strip()}"


def _payload_auth_identity_expr(session: Any) -> Any | None:
    """SQL expression for ``tx_auth_identity`` over a stored payload (#2485).

    ``lower(signer) || ':' || auth_nonce`` mirrors the Python helper so a
    sealed row can be found by authorization identity rather than the
    re-encodable signature string. Both fields sit inside the signed
    message/signer pair, so they are as tamper-evident as the signature
    itself.
    """
    from sqlalchemy import literal_column

    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        return literal_column(
            """lower(coalesce(json_extract(payload, '$.auth.signer'), '')) || ':' || coalesce(json_extract(payload, '$.auth.message.auth_nonce'), '')"""
        )
    if dialect == "postgresql":
        return literal_column(
            """lower(coalesce(payload -> 'auth' ->> 'signer', '')) || ':' || coalesce(payload -> 'auth' -> 'message' ->> 'auth_nonce', '')"""
        )
    return None


# Types whose envelopes may carry ``payload.auth`` — mirrors the gossip
# admission sets in ``rpc/utils.py`` (kept here so the state layer can query
# sealed rows without importing the RPC package).
AUTH_PROTOCOL_TX_TYPES = (
    "STAKE_LOCK",
    "STAKE_RELEASE",
    "BOUNTY_LOCK",
    "BOUNTY_PAYOUT",
    "BOUNTY_REFUND",
    "STAKE_UNBOND",
    # A ``TRANSFER`` envelope can still resolve to one of the above through
    # ``payload.type``; its stored row keeps whichever label apply used.
    "TRANSFER",
)


def _auth_identity_of_payload(payload: Any) -> str | None:
    """``tx_auth_identity`` over a stored ``payload`` dict."""
    if not isinstance(payload, dict):
        return None
    auth = payload.get("auth")
    if not isinstance(auth, dict):
        return None
    message = auth.get("message")
    if not isinstance(message, dict):
        return None
    nonce = message.get("auth_nonce")
    signer = auth.get("signer")
    if not isinstance(nonce, str) or not nonce.strip() or not signer:
        return None
    return f"{str(signer).strip().lower()}:{nonce.strip()}"


def protocol_auth_identity_sealed(session: Any, chain_id: str, identity: str) -> bool:
    """True when a sealed transaction already carries this auth identity (#2485).

    Keys on ``(signer, auth_nonce)`` — both inside the signed message —
    so signature re-encodings cannot mint a fresh burn key, and honest
    producers' unique per-request ``auth_nonce`` keeps legitimate repeats
    admissible. Covers every auth-bearing row sealed since #2480 deployed
    (all carry ``auth_nonce``); pre-#2480 rows have no admissible replay
    path (admission and v29+ apply both refuse nonce-less operator auths).
    """
    from sqlmodel import col, select

    from .models import Transaction

    if not identity or ":" not in identity:
        return False
    stmt = select(Transaction).where(
        Transaction.chain_id == chain_id,
        Transaction.block_height.is_not(None),  # type: ignore[union-attr]
        col(Transaction.type).in_(AUTH_PROTOCOL_TX_TYPES),
    )
    expr = _payload_auth_identity_expr(session)
    if expr is not None:
        stmt = stmt.where(expr == str(identity))
    for tx in session.exec(stmt).all():
        if _auth_identity_of_payload(tx.payload) == str(identity):
            return True
    return False


def protocol_auth_identity_pending(chain_id: str, identity: str) -> bool:
    """True when a mempool entry already carries this auth identity (#2485).

    Closes the pending-copy race at admission: a second envelope reusing a
    still-unsealed authorization is refused at the door instead of riding
    the mempool beside the original until a proposer pairs them in one
    block. First-come-first-served — the pending row is not burned, so if
    it later drops the authorization is free again; the authoritative
    one-shot burn stays with sealed rows (``protocol_auth_identity_sealed``)
    and the v29 same-block set.

    #4379: probes the *active* mempool (``get_mempool()``), not the
    chain.db session — the live pool is Postgres on most hosts and the
    chain.db ``mempool`` table is empty there. A read failure fails closed
    (True): callers cannot prove no pending copy exists, so they must
    refuse rather than risk a double-submit.
    """
    if not identity or ":" not in identity:
        return False
    try:
        from .mempool import get_mempool

        rows = get_mempool().pending_tx_contents(chain_id)
    # mempool unreadable: cannot prove absence of a pending copy — fail closed
    except Exception:  # noqa: BLE001
        return True
    for tx in rows:
        if _auth_identity_of_payload(tx.get("payload")) == str(identity):
            return True
    return False


def protocol_transfer_pending(
    chain_id: str,
    tx_type: str,
    payload_match: dict[str, Any],
    *,
    tx_match: dict[str, Any] | None = None,
) -> bool:
    """True when a mempool entry already carries this protocol transfer (#2629).

    Generic sibling of ``protocol_auth_identity_pending`` for callers that
    need "is this exact flow already queued" — e.g. a stake release retry
    deciding whether a ``withdrawn`` row still owes its STAKE_RELEASE.
    ``payload_match`` maps payload keys to values; every pair must match
    (``str()``-compared like ``confirmed_lock_txs``).

    ``tx_match`` optionally narrows on top-level envelope fields (e.g.
    ``{"to": payee}``) for payload keys that are not globally unique —
    ``stake_id`` is a per-node sqlite PK, so a bare payload match also hits
    foreign stakers' transfers under a colliding id (#3000). An envelope
    field the entry does not carry cannot disprove ownership, so a missing
    field still counts as a match — failing toward "pending" is the safe
    direction (a spurious 409 is retryable; a missed own-release match is a
    double payout).

    #4379: probes the *active* mempool (``get_mempool()``), not the
    chain.db session — the live pool is Postgres on most hosts and the
    chain.db ``mempool`` table is empty there. A read failure fails closed
    (True): callers cannot prove no pending copy exists.
    """
    if not payload_match or any(not _PAYLOAD_KEY_RE.fullmatch(str(k)) for k in payload_match):
        return False
    if tx_match is not None and any(not _PAYLOAD_KEY_RE.fullmatch(str(k)) for k in tx_match):
        return False
    try:
        from .mempool import get_mempool

        rows = get_mempool().pending_tx_contents(chain_id)
    # mempool unreadable: cannot prove absence of a pending copy — fail closed
    except Exception:  # noqa: BLE001
        return True
    for tx in rows:
        if tx.get("type") != tx_type:
            continue
        if tx_match and any(tx.get(k) is not None and str(tx.get(k)) != str(v) for k, v in tx_match.items()):
            continue
        payload = tx.get("payload") or {}
        if all(str(payload.get(k, "")) == str(v) for k, v in payload_match.items()):
            return True
    return False


_BOUNTY_FLOW_TYPES = ("BOUNTY_LOCK", "BOUNTY_PAYOUT", "BOUNTY_REFUND")


def _bounty_lock_counts(tx: Any, only_escrow_locks: bool) -> bool:
    """#5048 (v38): whether a BOUNTY_LOCK row counts toward the outflow bound.

    A lock paying anyone but the bounty escrow never put value under
    protocol control and must not raise the bound. The caller passes the
    rung flag; pre-rung replay sums every lock byte-identically.
    """
    if not only_escrow_locks:
        return True
    try:
        recipient = _to_ait_address(str(tx.recipient or ""))
    except (TypeError, ValueError):
        return False
    return recipient == bounty_escrow_address()


def bounty_flow_state(
    session: Any,
    chain_id: str,
    bounty_id: str,
    *,
    before_height: int | None = None,
    only_escrow_locks: bool = False,
) -> tuple[int, int, set[str]]:
    """Sealed bounty money-flow totals for the v30 apply invariants (#2484).

    Returns ``(locked_total, outflow_total, paid_submissions)`` computed
    purely from replicated ``Transaction`` rows — never the node-local
    ``BountyContract`` domain row, which RPC handlers mutate outside block
    apply and which followers need not carry identically.

    ``locked_total`` sums ``BOUNTY_LOCK`` values (every top-up lock counts);
    ``outflow_total`` sums ``BOUNTY_PAYOUT`` + ``BOUNTY_REFUND`` values —
    the honest lifecycle pays XOR refunds the full remaining amount, so a
    combined bound is what actually protects the shared escrow from a
    signed payout+refund pair. ``paid_submissions`` collects the
    ``submission_id`` of every sealed payout for the one-payout-per-
    submission rule.

    ``before_height`` excludes rows stamped at or above it — the block
    currently being applied — so same-block applications are accounted by
    the caller's per-block accumulators instead of being counted twice
    (staged rows are session-visible on the proposer path).
    """
    from sqlmodel import col, select

    from .models import Transaction

    stmt = select(Transaction).where(
        Transaction.chain_id == chain_id,
        col(Transaction.type).in_(_BOUNTY_FLOW_TYPES),
        Transaction.block_height.is_not(None),  # type: ignore[union-attr]
    )
    expr = _payload_text_expr(session, "bounty_id")
    if expr is not None:
        stmt = stmt.where(expr == str(bounty_id))
    locked = 0
    outflow = 0
    submissions: set[str] = set()
    for tx in session.exec(stmt).all():
        if str((tx.payload or {}).get("bounty_id", "")) != str(bounty_id):
            continue
        if before_height is not None and tx.block_height is not None and int(tx.block_height) >= int(before_height):
            continue
        tx_type = str(tx.type or "")
        value = int(tx.value or 0)
        if tx_type == "BOUNTY_LOCK":
            if _bounty_lock_counts(tx, only_escrow_locks):
                locked += value
        elif tx_type in ("BOUNTY_PAYOUT", "BOUNTY_REFUND"):
            outflow += value
            if tx_type == "BOUNTY_PAYOUT":
                sub = (tx.payload or {}).get("submission_id")
                if sub is not None and str(sub):
                    submissions.add(str(sub))
    return locked, outflow, submissions
