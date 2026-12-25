"""Island IPFS access control.

Queries the on-chain IPFS subscription table and serves the private swarm key
only to paid, signature-proving island members.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aitbc.aitbc_logging import get_logger

from aitbc.crypto.signature_recovery import (  # PYTHONPATH makes this available
    canonical_address,
    verify_signature,
)

logger = get_logger(__name__)

_OPS_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)


def _to_ait_address(address: str) -> str:
    """Normalise to the EIP-55 ``0x`` spelling stored in the chain DB.

    ``ipfs_subscription.member_address`` is written verbatim from the
    transaction's ``sender_addr``, which is the canonical ``0x`` form. The
    legacy ``ait1`` spelling never matches those rows, so this helper now just
    applies ``canonical_address``; the name is kept for readability at the two
    call sites that refer to the "chain-side" spelling.
    """
    return canonical_address(address)


def _chain_db_path(chain_id: str) -> Path:
    """Return the path to the chain database for the given chain_id."""
    data_dir = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))
    path = data_dir / chain_id / "chain.db"
    if path.exists():
        return path
    fallback = data_dir / "chain.db"
    if fallback.exists():
        return fallback
    return path


def _connect_chain_db(db_path: Path) -> sqlite3.Connection:
    """Open chain.db read-only with a sane lock-wait budget.

    chain.db is owned by aitbc_chain.database (busy_timeout=60000, WAL); these
    read paths used sqlite's 5 s default in read-write mode.
    """
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA query_only=ON")
    return conn


def get_current_block_height(chain_id: str) -> int | None:
    """Return the current chain head height, or None when it cannot be proven.

    #4394: a missing chain DB, any read exception or a NULL head used to
    collapse to 0 — and ``0 >= expires_at_block`` is false, so every expired
    subscription compared as still active and ``/v1/ipfs/island/swarm-key``
    served the private swarm key. An unreadable head must stay unknown so
    callers can refuse instead of guessing height zero.
    """
    db_path = _chain_db_path(chain_id)
    if not db_path.exists():
        return None
    try:
        with closing(_connect_chain_db(db_path)) as conn:
            row = conn.execute(
                "SELECT MAX(height) FROM block WHERE chain_id = ?",
                (chain_id,),
            ).fetchone()
            return row[0] if row is not None and row[0] is not None else None
    except Exception:
        logger.exception("Failed to read chain head for %s", chain_id)
        return None


def get_ipfs_subscription(
    chain_id: str,
    island_id: str,
    member_address: str,
) -> dict[str, Any] | None:
    """Return the active on-chain IPFS subscription, or None if missing/expired."""
    db_path = _chain_db_path(chain_id)
    if not db_path.exists():
        return None
    ait_addr = _to_ait_address(member_address)
    try:
        with closing(_connect_chain_db(db_path)) as conn:
            row = conn.execute(
                """
                SELECT expires_at_block, quota_bytes, used_bytes
                FROM ipfs_subscription
                WHERE chain_id = ? AND island_id = ? AND member_address = ?
                """,
                (chain_id, island_id, ait_addr),
            ).fetchone()
            if not row:
                return None
            return {
                "expires_at_block": row[0],
                "quota_bytes": row[1],
                "used_bytes": row[2],
            }
    except Exception:
        logger.exception("Failed to read IPFS subscription for %s on %s", member_address, island_id)
        return None


_GIB = 1024**3


def _island_price_config() -> dict[str, dict[str, Any]]:
    """Per-island subscription price config (#5037).

    ``ISLAND_IPFS_PRICE_CONFIG`` is a JSON object keyed by island id::

        {"bc-2-island": {"cu_per_gib_per_1000_blocks": 360000,
                         "payee": "0x4aF8…",
                         "activation_block": 69000}}

    Price and payee are set on the hub (operator decision, 23 Dec): the hub
    IS the island operator and the key is its own secret, so the check lives
    here and not in consensus. An island absent from the config stays open,
    as today. Malformed entries are skipped loudly — a price that cannot be
    read cannot be enforced, and silently treating it as "open" would widen
    access by accident, so the whole entry is dropped and the island falls
    back to open *visibly*.
    """
    raw = os.environ.get("ISLAND_IPFS_PRICE_CONFIG", "")
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("ISLAND_IPFS_PRICE_CONFIG is not valid JSON — no island price enforced")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("ISLAND_IPFS_PRICE_CONFIG must be a JSON object — no island price enforced")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for island, entry in parsed.items():
        if not isinstance(entry, dict):
            logger.warning("price config for island %s is not an object — island stays open", island)
            continue
        rate = entry.get("cu_per_gib_per_1000_blocks")
        payee = entry.get("payee")
        activation = entry.get("activation_block")
        if (
            not isinstance(rate, int)
            or isinstance(rate, bool)
            or rate <= 0
            or not isinstance(payee, str)
            or not payee
            or not isinstance(activation, int)
            or isinstance(activation, bool)
        ):
            logger.warning("price config for island %s is malformed — island stays open", island)
            continue
        out[island] = {"rate": rate, "payee": payee, "activation_block": activation}
    return out


def subscription_price_cu(quota_bytes: int, duration_blocks: int, rate_cu_per_gib_per_1000: int) -> int:
    """Price of a booking in compute-units (#5037).

    The operator rate is 0.01 AIT per GiB per 1000 blocks. Storage rounds up
    to whole GiB with a one-GiB minimum, so a small booking never costs 0 —
    but a zero booking (no storage or no time) costs exactly 0, which is what
    keeps the renewal arithmetic from inventing a charge on an empty pool.
    """
    if quota_bytes <= 0 or duration_blocks <= 0:
        return 0
    q_gib = max(1, -(-quota_bytes // _GIB))
    return (rate_cu_per_gib_per_1000 * q_gib * duration_blocks + 999) // 1000


def _scan_subscription_payments(
    conn: sqlite3.Connection,
    chain_id: str,
    island_id: str,
    ait_member: str,
) -> list[tuple[int, int, str, dict[str, Any]]]:
    """The member's sealed IPFS_SUBSCRIPTION payments for this island, oldest first.

    Returns (block_height, value_cu, recipient, payload) per row. Payments are
    the subscription transactions themselves — the tx value is the payment and
    the recipient the payee. Rows whose payload does not parse or lacks the
    booking fields are dropped: the apply handler ignores exactly those, so
    they never booked anything.
    """
    rows = conn.execute(
        'SELECT block_height, value, recipient, payload FROM "transaction"'
        " WHERE chain_id = ? AND sender = ? AND type = 'IPFS_SUBSCRIPTION'"
        " ORDER BY block_height, id",
        (chain_id, ait_member),
    ).fetchall()
    out = []
    for height, value, recipient, payload in rows:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, dict) or payload.get("island_id") != island_id:
            continue
        duration = payload.get("duration_blocks")
        quota = payload.get("quota_bytes")
        if (
            not isinstance(duration, int)
            or isinstance(duration, bool)
            or not isinstance(quota, int)
            or isinstance(quota, bool)
        ):
            continue
        if height is None:
            continue
        out.append((int(height), int(value or 0), str(recipient or ""), {"duration": duration, "quota": quota}))
    return out


def _rung_activation_height(conn: sqlite3.Connection, chain_id: str, rung: int) -> int | None:
    """The height the v44 renewal semantics activated on this chain, or None.

    #5265: v44 (#5189) changed what a renewal books — quota re-books instead of
    accumulating, so the carried-quota extension charge the pre-v44 pricing
    demands can never be the right price again. The version a block applied
    under is height-derived from operator config the scanning service does not
    hold (coordinator-api loads the main chain's blockchain.env, never the
    island schedule), but the proposer stamps exactly that height-derived
    version into block metadata — so the chain speaks for itself: the earliest
    block stamped v44-or-higher IS the activation height. Errors in the
    derivation only ever run in the denial direction, never the exploit one:
    if the first post-activation blocks lost their stamps (the VC re-seal
    republishes pre-stamp bodies), the derived height sits a few blocks late
    and renewals in the gap are overcharged — they can simply pay again —
    while a too-early activation is impossible because honest proposers cannot
    stamp a version before its height. The stamp's consensus-side warning does
    not apply here: this scan already trusts the sealed local chain db for the
    payments themselves, and an attacker who could rewrite its metadata could
    rewrite the payments directly.
    """
    try:
        row = conn.execute(
            "SELECT MIN(height) FROM block WHERE chain_id = ?"
            " AND CAST(json_extract(block_metadata, '$.state_transition_version') AS INTEGER) >= ?",
            (chain_id, rung),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row and row[0] is not None:
        return int(row[0])
    return None


def payment_covered_expiry(
    payments: list[tuple[int, int, str, dict[str, Any]]],
    *,
    activation_block: int,
    payee: str,
    rate: int,
    replace_activation: int | None = None,
    stack_activation: int | None = None,
) -> int:
    """Replay the payment history: the expiry the VALID payments actually cover (#5037).

    Mirrors the apply handler's pooling exactly — ``expires = max(booked,
    purchase_height + duration)`` with ``purchase_height = block_height - 1``
    (#5043) and quota accumulating — but judges every post-activation payment
    before crediting it:

    - the payee must be the configured one exactly (canonicalised), and
    - the value must cover the price of what the payment books: the new
      storage for its booked time (purchase to the new pool expiry) **plus
      the storage already booked for the added time** — the renewal rule
      without which large-and-short-then-small-and-long is nearly free.

    Legacy payments (sealed below the activation block) are exempt from the
    price judgment but book normally — subscriptions from before the change
    run until they expire. An invalid post-activation payment books NOTHING:
    the minimum is per payment, partial credit does not accumulate.

    The quota-booking and expiry rules mirror the apply handler at the
    payment's own height: pre-v44 quota accumulates, expiry pools by max, and
    renewals must also pay the carried booking's extension; at v44 (#5189,
    ``replace_activation``) quota re-books; at v47 (#5038, ``stack_activation``)
    the paid time stacks — the expiry extends from the later of the old
    expiry and the purchase by exactly the paid duration. In the replace
    world the renewal price is the coverage newly booked: the extension at
    the new quota plus any overlap upgrade; under v47 stacking that is the
    normal price exactly, which is the whole point of the row.
    The
    covered expiry can therefore only ever be the chain-recorded expiry or
    earlier, and case six of the done-when matrix falls out: an underpaid
    extension leaves service at the old expiry.
    """
    payee_canon = canonical_address(payee)
    booked_expiry = 0
    booked_quota = 0
    # v47 strictly postdates v44 and implies the same replace semantics, so
    # the effective replace boundary is the earlier of the two derived
    # heights — a chain whose v44-era blocks all lost their stamps still
    # mirrors correctly once any v47 block is stamped.
    boundaries = [h for h in (replace_activation, stack_activation) if h is not None]
    replace_at = min(boundaries) if boundaries else None
    for height, value, recipient, booking in payments:
        purchase = height - 1
        duration = booking["duration"]
        quota_new = booking["quota"]
        replacing = replace_at is not None and height >= replace_at
        stacking = stack_activation is not None and height >= stack_activation
        if stacking:
            # v47 (#5038): the renewal stacks the paid time — the expiry
            # extends from the later of the old expiry and now by exactly the
            # paid duration, mirroring the apply handler exactly.
            new_expires = max(booked_expiry, purchase) + duration
        else:
            new_expires = max(booked_expiry, purchase + duration)
        if replacing:
            # #5265: in the replace world the honest renewal price is the
            # coverage the payment newly books, nothing else:
            #  - the extension: the new quota over the time coverage actually
            #    grows (exactly `duration` under v47 stacking — which is why a
            #    renewal at the normal price must book there);
            #  - the overlap upgrade: the quota delta over the time coverage
            #    already existed, when the replacement is larger — without
            #    this term the long-small-then-short-big shape upgrades its
            #    overlap for free. A smaller replacement forfeits without
            #    credit: the member chose to re-book, the check does not
            #    refund.
            extension = max(0, new_expires - max(booked_expiry, purchase))
            overlap = max(0, booked_expiry - purchase)
            price = subscription_price_cu(quota_new, extension, rate)
            if quota_new > booked_quota and overlap:
                price += subscription_price_cu(quota_new - booked_quota, overlap, rate)
        else:
            time_new = max(0, new_expires - purchase)
            added = max(0, new_expires - max(booked_expiry, purchase))
            carried_quota = subscription_price_cu(booked_quota, added, rate)
            price = subscription_price_cu(quota_new, time_new, rate) + carried_quota
        if height >= activation_block:
            try:
                recipient_canon = canonical_address(recipient)
            # a recipient that cannot canonicalise can never equal the payee
            except Exception:  # noqa: BLE001
                recipient_canon = ""
            if recipient_canon != payee_canon or value < price:
                logger.info(
                    "IPFS subscription payment at height %s does not cover its price "
                    "(value %s, price %s, recipient %s) — books nothing",
                    height,
                    value,
                    price,
                    recipient,
                )
                continue
        booked_expiry = new_expires
        if replacing:
            booked_quota = quota_new
        else:
            booked_quota += quota_new
    return booked_expiry


def get_payment_covered_expiry(chain_id: str, island_id: str, member_address: str, cfg: dict[str, Any]) -> int | None:
    """The expiry the member's valid payments cover, or None when the scan fails.

    None is the fail-closed answer: payment that cannot be read cannot be
    proven, exactly the #4394 doctrine for the chain head.
    """
    db_path = _chain_db_path(chain_id)
    if not db_path.exists():
        return None
    ait_addr = _to_ait_address(member_address)
    try:
        with closing(_connect_chain_db(db_path)) as conn:
            payments = _scan_subscription_payments(conn, chain_id, island_id, ait_addr)
            return payment_covered_expiry(
                payments,
                activation_block=cfg["activation_block"],
                payee=cfg["payee"],
                rate=cfg["rate"],
                replace_activation=_rung_activation_height(conn, chain_id, 44),
                stack_activation=_rung_activation_height(conn, chain_id, 47),
            )
    except Exception:
        logger.exception("Failed to scan IPFS subscription payments for %s on %s", member_address, island_id)
        return None


def is_ipfs_subscription_active(
    chain_id: str,
    island_id: str,
    member_address: str,
) -> bool:
    """Return True if the member has a paid, unexpired IPFS subscription."""
    subscription = get_ipfs_subscription(chain_id, island_id, member_address)
    if not subscription:
        return False
    current_height = get_current_block_height(chain_id)
    if current_height is None:
        # #4394: fail closed — an unreadable chain head cannot prove the
        # subscription is unexpired, so the swarm key must not be served.
        logger.warning("IPFS subscription check refused: chain head unreadable for %s", chain_id)
        return False
    if current_height >= subscription["expires_at_block"]:
        logger.info(
            "IPFS subscription expired for %s on %s (expires %s, current %s)",
            member_address,
            island_id,
            subscription["expires_at_block"],
            current_height,
        )
        return False
    price_cfg = _island_price_config().get(island_id)
    if price_cfg is None:
        # Operator decision: an island without a price stays open, as today —
        # with a line in the log.
        logger.info("island %s has no subscription price configured — serving open as before #5037", island_id)
    else:
        covered = get_payment_covered_expiry(chain_id, island_id, member_address, price_cfg)
        if covered is None:
            logger.warning(
                "IPFS subscription payment scan unreadable for %s on %s — refusing the key (fail closed)",
                member_address,
                island_id,
            )
            return False
        if current_height >= covered:
            logger.info(
                "IPFS subscription unpaid for %s on %s (payments cover until %s, current %s)",
                member_address,
                island_id,
                covered,
                current_height,
            )
            return False
    # used_bytes is never written on-chain -- no path increments it, so this
    # gate is a dormant backstop. Live quota accounting happens at the
    # market layer: MarketService.get_market_job_usage sums
    # active job sizes and `aitbc market host` rejects uploads that would
    # exceed the offer's disk quota.
    if subscription["used_bytes"] >= subscription["quota_bytes"]:
        logger.info(
            "IPFS subscription quota exhausted for %s on %s (%s >= %s)",
            member_address,
            island_id,
            subscription["used_bytes"],
            subscription["quota_bytes"],
        )
        return False
    return True


# V13-RES2-IPFS-SWARM-1 (#1712): the swarm-key challenge used a
# client-chosen nonce that was never stored, so a captured
# (nonce, signature) pair replayed for the subscription's lifetime. The
# coordinator now issues the nonce: single-use, short-lived, and bound to
# (chain_id, island_id, member_address). The signed message covers
# chain_id too, so a signature cannot be moved across chains.
#
# #1771: the store must be shared across processes — coordinator-api runs
# ``uvicorn --workers 2``, so an in-process dict issued the nonce on one
# worker and consumed it on the other ~50% of the time ("Invalid or
# expired swarm-key challenge nonce"). Nonces live in a small sqlite file
# beside the swarm keys under AITBC_DATA_DIR: every worker and every
# restart sees the same single-use, expiring records. This module already
# keeps its state as files there (swarm.key, chain.db reads), so a
# dedicated nonce DB matches the local pattern without adding a dependency
# on the coordinator DB being reachable for this endpoint.
_SWARM_NONCE_TTL_SECONDS = 300
_SWARM_NONCE_MAX_PENDING = 10_000

_SWARM_NONCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_key_nonce (
    nonce TEXT PRIMARY KEY,
    chain_id TEXT NOT NULL,
    island_id TEXT NOT NULL,
    member_address TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL
)
"""


def _swarm_nonce_db_path() -> Path:
    """Shared nonce store, next to the island swarm keys."""
    data_dir = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))
    return data_dir / "ipfs-island" / "swarm-nonces.db"


def _connect_swarm_nonce_db() -> sqlite3.Connection:
    """Open the shared nonce DB, creating schema on first use.

    ``isolation_level=None`` gives explicit transaction control so the
    issue path can hold a write lock (``BEGIN IMMEDIATE``) across the
    expiry sweep, the pending cap and the insert — two workers cannot
    both pass the cap check or lose each other's rows.
    """
    path = _swarm_nonce_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(_SWARM_NONCE_SCHEMA)
    return conn


def issue_swarm_key_nonce(chain_id: str, island_id: str, member_address: str) -> dict[str, Any]:
    """Issue a single-use swarm-key challenge nonce bound to the requester."""
    now = time.time()
    expires_at = now + _SWARM_NONCE_TTL_SECONDS
    nonce = secrets.token_urlsafe(24)
    with closing(_connect_swarm_nonce_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM swarm_key_nonce WHERE expires_at <= ?", (now,))
            pending = conn.execute("SELECT COUNT(*) FROM swarm_key_nonce").fetchone()
            if pending is not None and int(pending[0]) >= _SWARM_NONCE_MAX_PENDING:
                conn.execute("ROLLBACK")
                raise PermissionError("Too many pending swarm-key challenges")
            conn.execute(
                "INSERT INTO swarm_key_nonce"
                " (nonce, chain_id, island_id, member_address, expires_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (nonce, chain_id, island_id, _to_ait_address(member_address), expires_at, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    return {"nonce": nonce, "expires_at": int(expires_at)}


def _consume_swarm_nonce(chain_id: str, island_id: str, member_address: str, nonce: str) -> bool:
    """Atomically validate and burn a swarm-key nonce (single-use).

    The DELETE...RETURNING runs under BEGIN IMMEDIATE, so exactly one
    worker/process can burn a given nonce — the row is gone before the
    binding/expiry checks run, preserving the original burn-on-present
    semantics (a nonce presented with the wrong binding is still spent).
    """
    if not nonce:
        return False
    now = time.time()
    with closing(_connect_swarm_nonce_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "DELETE FROM swarm_key_nonce WHERE nonce = ? RETURNING chain_id, island_id, member_address, expires_at",
                (nonce,),
            ).fetchone()
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    if row is None:
        return False
    rec_chain_id, rec_island_id, rec_member, expires_at = row
    if float(expires_at) <= now:
        return False
    return bool(rec_chain_id == chain_id and rec_island_id == island_id and rec_member == _to_ait_address(member_address))


def _swarm_key_dir(island_id: str) -> Path:
    """Directory where island IPFS swarm keys are stored.

    `island_id` arrives from the request body, so it is checked before it is
    used as a path segment.
    """
    if not island_id or "/" in island_id or "\\" in island_id or island_id in (".", ".."):
        raise PermissionError("Invalid island id")
    data_dir = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))
    return data_dir / "ipfs-island" / island_id


def get_island_swarm_key(island_id: str) -> str:
    """Return the island swarm key. Never creates one.

    This used to generate and persist a key when the directory was empty, using
    the island id from the request. An id naming no island therefore did not
    fail -- it minted a second island whose key nobody else holds, and handed it
    to the caller as if it were the real one. Provisioning belongs to
    `aitbc-island-ipfs.service`, which writes the key once under
    `ISLAND_IPFS_HUB=true`; a read must stay a read.

    The key is stored on disk and must be kept readable only by the hub.
    """
    key_file = _swarm_key_dir(island_id) / "swarm.key"
    if not key_file.exists():
        logger.warning("No swarm key on disk for island %s (%s)", island_id, key_file)
        raise PermissionError("Unknown island")
    return key_file.read_text()


def verify_member_signature(
    chain_id: str,
    island_id: str,
    member_address: str,
    nonce: str,
    signature: str,
) -> bool:
    """Verify that member_address signed the swarm-key challenge message.

    The challenge binds chain_id, island_id, member address and the
    server-issued nonce (#1712) — a signature captured for one chain or one
    nonce cannot be replayed elsewhere.
    """
    if not signature or not member_address:
        return False
    from eth_utils import keccak

    message = f"{chain_id}:{island_id}:{member_address}:{nonce}".encode()
    msg_hash = keccak(message)
    try:
        return verify_signature(msg_hash, signature, member_address)
    except _OPS_ERRORS:
        logger.warning("Swarm-key signature verification failed for %s", member_address)
        return False


def _island_chain_bindings() -> dict[str, str]:
    """Operator-declared island -> chain bindings for swarm-key serving (#5041).

    ``ISLAND_IPFS_CHAIN_BINDINGS`` is a comma-separated list of
    ``island_id:chain_id`` pairs. The swarm-key endpoint reads payment proof
    from whichever chain database the request's ``chain_id`` names — without
    a binding the *caller* chooses which chain proves payment, so a cheap
    chain's subscription could collect another island's key. Malformed
    entries are skipped loudly; an island with no binding is never served.
    """
    raw = os.environ.get("ISLAND_IPFS_CHAIN_BINDINGS", "")
    bindings: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        island, sep, chain = part.partition(":")
        if not sep or not island or not chain:
            logger.warning("ignoring malformed ISLAND_IPFS_CHAIN_BINDINGS entry %r", part)
            continue
        bindings[island] = chain
    return bindings


def get_member_swarm_key(
    chain_id: str,
    island_id: str,
    member_address: str,
    nonce: str,
    signature: str,
) -> dict[str, Any]:
    """Return the swarm key and hub multiaddr for a paid, verified member."""
    bindings = _island_chain_bindings()
    bound_chain = bindings.get(island_id)
    if bound_chain is None:
        logger.warning("Swarm-key request for unbound island %s refused", island_id)
        raise PermissionError("Island is not configured for swarm-key serving")
    if bound_chain != chain_id:
        logger.warning(
            "Swarm-key request chain mismatch for island %s: got %s, bound %s",
            island_id,
            chain_id,
            bound_chain,
        )
        raise PermissionError("chain_id does not match the island's configured chain")
    if not verify_member_signature(chain_id, island_id, member_address, nonce, signature):
        raise PermissionError("Invalid signature")
    if not _consume_swarm_nonce(chain_id, island_id, member_address, nonce):
        raise PermissionError("Invalid or expired swarm-key challenge nonce")
    if not is_ipfs_subscription_active(chain_id, island_id, member_address):
        raise PermissionError("No active IPFS subscription for this island")
    key = get_island_swarm_key(island_id)
    hub_host = os.environ.get("ISLAND_IPFS_HUB_HOST", "hub.aitbc.invalid")
    hub_port = os.environ.get("ISLAND_IPFS_HUB_SWARM_PORT", "4002")
    hub_peer_id = os.environ.get("ISLAND_IPFS_HUB_PEER_ID", "<hub_peer_id>")
    multiaddr = f"/dns4/{hub_host}/tcp/{hub_port}/p2p/{hub_peer_id}"
    return {
        "island_id": island_id,
        "chain_id": chain_id,
        "member_address": _to_ait_address(member_address),
        "swarm_key": key,
        "hub_multiaddr_template": multiaddr,
        "issued_at": datetime.now(UTC).isoformat(),
    }
