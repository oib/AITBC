"""V-3 per-block side-table root shadow computation — compare-only, never consensus.

After a block is sealed this hook computes the canonical digest of the
13 apply-written tables (the V-3 committed set), stores the fingerprint in
the node-local ``shadow_side_root`` table, logs it, and bumps observability
counters. The rules are byte-identical to ``scripts/genesis/side-root-probe.py
--canonical`` — the executable reference for
``docs/design/v3-side-table-root-shadow.md``.

**What enabling it does:** the hook *creates and writes* the node-local
``shadow_side_root`` table inside the chain database after each block
commit — one row per shadowed height (chain_id, block_height, fingerprint,
per-table digests, local write time). The table is node-local bookkeeping
(like ``escrow``): it is *not* part of the committed set and is never
hashed into a block, so it cannot diverge consensus. Retention keeps the
newest ``settings.side_root_shadow_retention`` rows (default 10_000);
``settings.side_root_shadow_interval`` (default 1 = every block) thins the
per-block cost by shadowing only heights that are multiples of it.

Guarantees (enforced by construction and pinned by tests):

- gated by ``settings.side_root_shadow_enabled`` — **default off**, and when
  off the hook returns before issuing a single query;
- never touches the block header, the block hash, validation or apply;
- any failure is caught, logged as a warning and swallowed — a failing
  shadow computation can never raise into the seal path.

**v14 (shared ACT-1 activation):** ``committed_fingerprint`` is also the
source of the ``aux_state_root`` the proposer commits into the block hash at
``settings.state_transition_v14_height`` and that ``sync_block_import``
recomputes at verification. The shadow table stays observational either way —
only the fingerprint formula is shared.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from sqlmodel import Session

from ..metrics import metrics_registry

logger = logging.getLogger(__name__)


class _DbConn(Protocol):
    """The DBAPI surface this module needs: a sqlite3 connection or the
    SQLAlchemy pool-proxied equivalent (``session.connection().connection``)."""

    def execute(self, sql: str, parameters: Any = ...) -> Any: ...
    def commit(self) -> None: ...


# The V-3 committed set (operator decision 2026-10-12): all 13 apply-written
# tables. ``account`` is the canary — already committed via state_root, it
# must always agree.
COMMITTED_TABLES: tuple[str, ...] = (
    "account",
    "bond",
    "chain_parameter",
    "chain_parameter_history",
    "edge_node_registration",
    "gpu_allocation",
    "gpu_registration",
    "ipfs_subscription",
    "liquidity_distribution",
    "liquidity_pool",
    "liquidity_stake",
    "receipt",
    "stake",
)

# v15 (EDGE-REG-CONSENSUS-1, operator card 21 Oct): edge_node_registration
# leaves the committed set. Nothing in apply reads or writes it and no tx type
# produces it — its only writer is the node-local ``POST /rpc/edge/register``
# handler and its only reader the local get-edge endpoint, so block_deltas
# already classifies it SERVICE_STATE_TABLES (per-node divergence is
# legitimate). Its committed membership was a misclassification: any
# successful register call diverged the fingerprint on exactly one node
# (21 Oct 12:14 incident — node2 stalled at 118 until the row was deleted).
# The v14 set above is frozen: sealed v14 blocks committed a fingerprint over
# all 13 tables and replay must reproduce it byte-for-byte.
COMMITTED_TABLES_V15: tuple[str, ...] = tuple(t for t in COMMITTED_TABLES if t != "edge_node_registration")

# v18 (deterministic committed apply — docs/design/v18-deterministic-committed-apply.md):
# ``stake`` leaves the committed set. No apply-path code reads or writes it —
# its only writers are the node-local ``POST /v1/staking/*`` queue-time RPC
# handlers (``rpc/staking.py``) and its only readers local status queries, so
# a single-node write forked the submitter off the fleet exactly like
# ``edge_node_registration`` did before v15. The v14/v15 sets above stay
# frozen: sealed pre-v18 blocks replay over the V15 set byte-for-byte.
COMMITTED_TABLES_V18: tuple[str, ...] = tuple(t for t in COMMITTED_TABLES_V15 if t != "stake")

# v21 (AGENT-SPEND-B-1, #1142): the on-chain agent spend session and its
# daily ledger join the committed set. Both are written only inside apply
# (GRANT/REVOKE lifecycle, gated-spend charge) as pure functions of the
# sealed tx and block height — no RPC writer exists — so the aux check stays
# verifiable. The earlier sets stay frozen: sealed pre-v21 blocks replay
# over their own set byte-for-byte.
COMMITTED_TABLES_V21: tuple[str, ...] = COMMITTED_TABLES_V18 + (
    "agent_spend_ledger",
    "agent_spend_session",
)

# v46 (#5167/#5169): the consent-activation table joins the committed set.
# It is written only inside apply as a pure function of the sealed ACCEPT tx
# and block height — no RPC writer exists — so the aux check stays
# verifiable. The separate-table shape (rather than a column on
# ``agent_spend_session``) is what keeps pre-v46 digests byte-identical
# across the upgrade: the v21 session table's canonical digest hashes its
# kept-column list, so an added column would re-shape every historical
# digest instead of gating cleanly on block version. The earlier sets stay
# frozen exactly as with v21.
COMMITTED_TABLES_V46: tuple[str, ...] = COMMITTED_TABLES_V21 + ("agent_spend_activation",)
# v55 (#5309): the validator-deactivation marker table joins the committed
# set. Single apply-only writer (the VALIDATOR_DEACTIVATE marker handler) as
# a pure function of the sealed tx — no RPC writer exists — so the aux check
# stays verifiable, exactly the v46 shape. The separate-table versioned-set
# mechanism keeps pre-v55 digests byte-identical across the upgrade.
COMMITTED_TABLES_V55: tuple[str, ...] = COMMITTED_TABLES_V46 + ("validator_deactivation",)


def committed_tables_for_version(block_version: int | None) -> tuple[str, ...]:
    """Committed table set for a block version. ``None`` yields the v14 set —
    the historical default — so unversioned callers keep byte-identical
    behaviour on already-recorded eras; consensus paths must pass the sealed
    or computed block version."""
    if block_version is not None and block_version >= 55:
        return COMMITTED_TABLES_V55
    if block_version is not None and block_version >= 46:
        return COMMITTED_TABLES_V46
    if block_version is not None and block_version >= 21:
        return COMMITTED_TABLES_V21
    if block_version is not None and block_version >= 18:
        return COMMITTED_TABLES_V18
    if block_version is not None and block_version >= 15:
        return COMMITTED_TABLES_V15
    return COMMITTED_TABLES


# Tables that were committed while node-local writers still existed:
# ``edge_node_registration`` until v15 (the node's own POST
# /rpc/edge/register rows) and ``stake`` until v18 (queue-time staking RPC
# and aux sync). A sealed block whose era set includes either committed
# the *sealer's* local rows into its aux_state_root — a verifier can only
# reproduce that digest while holding identical rows, so the import-time
# check cannot verify those eras and must run compare-only rather than
# reject on legitimate local content.
COMMITTED_VOLATILE_TABLES: frozenset[str] = frozenset({"stake", "edge_node_registration"})


def aux_check_verifiable(block_version: int | None) -> bool:
    """True when every committed table at ``block_version`` is apply-authored.

    Only then can an importer deterministically recompute the sealed
    aux_state_root from replayed state; a volatile member makes the sealed
    digest unverifiable on any node that does not hold the sealer's local
    rows."""
    return COMMITTED_VOLATILE_TABLES.isdisjoint(committed_tables_for_version(block_version))


# Tables whose committed digest only exists under the canonicalization rules
# below (RPC writers stamp local handles/timestamps into the same tables).
CANONICALIZED_TABLES: tuple[str, ...] = (
    "gpu_allocation",
    "gpu_registration",
    "stake",
)


# Canonical rule 1: every column whose name ends in ``_at`` is a locally
# stamped wall-clock value — excluded from the committed digest.
def _is_local_stamp(col: str) -> bool:
    return col.endswith("_at")


# Canonical rule 1b: named per-table columns holding node-local handles the
# RPC writer generated (never derivable from sealed history) — excluded.
# Live fact: gpu_allocation.allocation_id differs on every host.
CANONICAL_EXCLUDED_COLUMNS: dict[str, frozenset[str]] = {
    "gpu_allocation": frozenset({"allocation_id"}),
    # #5032 (v35) / #5033 (v39): both fixed-reward columns are derived state —
    # pure functions of the sealed LIQUIDITY tx history post-rung, never
    # written pre-rung. Committing them unversioned would fork the fingerprint
    # the moment the schema migration adds the columns (the digest hashes the
    # column *names*), splitting mixed-binary fleets on deploy regardless of
    # any rung. Real divergence in them still surfaces one step later through
    # the committed ``account`` balances the payouts land in.
    "liquidity_stake": frozenset({"fixed_rewards_realized", "fixed_rewards_pending"}),
    # #5069: ``lock_tx_hashes`` is node-local queue-time bookkeeping — the
    # association between a local stake row and its lock transaction. The
    # digest hashes kept column *names*, so an unversioned addition would
    # fork the frozen v14/v15-era ``stake`` digests the moment the schema
    # migration lands, splitting mixed-binary fleets on deploy exactly like
    # the #5032 hazard above. ``stake`` leaves the committed set at v18
    # regardless, and no apply path ever reads the column.
    "stake": frozenset({"lock_tx_hashes"}),
}

# Canonical rules 2/3: 0x-prefixed identifiers are EVM-style addresses whose
# case is an encoding artifact → lowercase. ISO-8601 text with an all-zero
# fractional second part is the same instant written by different SQLite
# writers → drop the fraction. Non-zero fractions are kept: a real
# sub-second difference is real divergence.
_STAMP_FRACTION_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.0{1,9}$")


def _canonical_cell_value(value: Any) -> Any:
    if isinstance(value, str):
        if value[:2].lower() == "0x":
            return value.lower()
        return _STAMP_FRACTION_RE.sub(r"\1", value)
    return value


def _canonical_cell(value: Any) -> str:
    """One cell → a canonical string. Type-tagged so 1 != '1' != b'\\x01'."""
    if value is None:
        return "n:"
    if isinstance(value, bool):
        return "i:" + str(int(value))
    if isinstance(value, int):
        return "i:" + str(value)
    if isinstance(value, float):
        return "f:" + repr(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "b:" + bytes(value).hex()
    return "s:" + str(value)


DIGEST_LEN = 16

# Rows per fetch batch inside ``table_digest`` — bounds the raw-row
# transient to one batch while the canonical strings are built. The
# fingerprint is consensus-committed (aux_state_root), so the sorted
# canonical strings must still all be resident for the byte-identical
# digest; only the *raw* rows are streamed (#3871).
_DIGEST_FETCH_BATCH = 1024


def table_digest(conn: _DbConn, table: str) -> dict[str, Any]:
    """Committed canonical digest of one table: rows, kept columns and a
    short sha256 — identical construction to side-root-probe.py --canonical."""
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    if not cols:
        return {"status": "absent"}
    excluded = CANONICAL_EXCLUDED_COLUMNS.get(table, frozenset())
    drop = lambda c: _is_local_stamp(c) or c in excluded  # noqa: E731
    keep = [c for c in cols if not drop(c)]
    skipped = [c for c in cols if drop(c)]
    quoted = ", ".join(f'"{c}"' for c in keep)
    # quoted identifiers from PRAGMA table_info over a fixed table list.
    # Stream the rows and canonicalize each straight to its digest string —
    # the previous fetchall()+tuple-list held every raw row AND every
    # canonicalized tuple at once on top of the string list (#3871).
    cursor = conn.execute(f'SELECT {quoted} FROM "{table}"')  # nosec
    canonical_rows: list[str] = []
    while True:
        batch = cursor.fetchmany(_DIGEST_FETCH_BATCH)
        if not batch:
            break
        for row in batch:
            canonical_rows.append("\x1f".join(_canonical_cell(_canonical_cell_value(v)) for v in row))
    canonical_rows.sort()
    h = hashlib.sha256()
    h.update(table.encode())
    h.update(b"\x00")
    h.update(",".join(keep).encode())
    h.update(b"\x00")
    for row in canonical_rows:
        h.update(row.encode())
        h.update(b"\x1e")
    return {"rows": len(canonical_rows), "digest": h.hexdigest()[:DIGEST_LEN], "skipped_cols": skipped}


def committed_fingerprint(conn: _DbConn, block_version: int | None = None, deadline: float | None = None) -> dict[str, Any]:
    """Committed digests plus the set fingerprint — the same sha256 over
    ``sorted(table=digest;)`` pairs the probe prints. The table set follows
    ``block_version``: the 13-table v14 set by default, the 12-table v15 set
    (without ``edge_node_registration``) from the v15 activation height, and
    the 11-table v18 set (additionally without ``stake``) from the v18
    activation height.

    ``deadline`` (#2003) is an optional absolute ``time.monotonic()`` budget;
    the per-table digests are SQL (already bounded by the caller's sqlite
    progress handler) but a cheap check between tables keeps a long table
    list from drifting past the budget between handler invocations."""
    digests: dict[str, Any] = {}
    for table in committed_tables_for_version(block_version):
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("committed fingerprint deadline")
        digests[table] = table_digest(conn, table)
    h = hashlib.sha256()
    for table in sorted(digests):
        entry = digests[table]
        h.update(table.encode())
        h.update(b"=")
        h.update((entry["digest"] if "digest" in entry else entry["status"]).encode())
        h.update(b";")
    return {
        "fingerprint": h.hexdigest()[:DIGEST_LEN],
        "tables": digests,
        "requires_rules": list(CANONICALIZED_TABLES),
    }


_SHADOW_DDL = """
CREATE TABLE IF NOT EXISTS shadow_side_root (
    chain_id TEXT NOT NULL,
    block_height INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    digests TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    PRIMARY KEY (chain_id, block_height)
)
"""


def record_shadow(
    conn: _DbConn, chain_id: str, height: int, *, retention: int = 10_000, block_version: int | None = None
) -> dict[str, Any]:
    """Compute the committed fingerprint over the live tables and persist it
    in ``shadow_side_root`` (node-local bookkeeping), then prune the table
    to the newest ``retention`` rows for this chain (``retention <= 0``
    keeps everything). Returns the stored row data plus
    ``changed``/``recomputed_differed`` flags for the caller's metrics and
    log line."""
    conn.execute(_SHADOW_DDL)
    previous = conn.execute(
        "SELECT fingerprint FROM shadow_side_root WHERE chain_id = ? AND block_height = ?",
        (chain_id, height),
    ).fetchone()
    latest = conn.execute(
        "SELECT block_height, fingerprint FROM shadow_side_root WHERE chain_id = ? ORDER BY block_height DESC LIMIT 1",
        (chain_id,),
    ).fetchone()
    result = committed_fingerprint(conn, block_version)
    fingerprint = result["fingerprint"]
    # Determinism check: recomputing a height we already shadowed must give
    # the identical fingerprint — anything else is a local divergence signal.
    recomputed_differed = previous is not None and previous[0] != fingerprint
    changed = latest is not None and latest[1] != fingerprint and previous is None
    conn.execute(
        "INSERT OR REPLACE INTO shadow_side_root (chain_id, block_height, fingerprint, digests, computed_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))",
        (
            chain_id,
            height,
            fingerprint,
            json.dumps({t: d.get("digest", d.get("status")) for t, d in result["tables"].items()}),
        ),
    )
    if retention > 0:
        conn.execute(
            "DELETE FROM shadow_side_root WHERE chain_id = ? AND block_height NOT IN ("
            "SELECT block_height FROM shadow_side_root WHERE chain_id = ?"
            " ORDER BY block_height DESC LIMIT ?)",
            (chain_id, chain_id, retention),
        )
    conn.commit()
    return {
        "height": height,
        "fingerprint": fingerprint,
        "tables": result["tables"],
        "changed_from_previous": changed,
        "recomputed_differed": recomputed_differed,
    }


def on_block_sealed(session: Session, chain_id: str, height: int, block_version: int | None = None) -> None:
    """Post-seal hook: shadow-compute the side-table root for ``height``.

    Called after the block's own transaction has committed. When the
    ``SIDE_ROOT_SHADOW_ENABLED`` flag is off, or ``height`` is not a
    multiple of ``side_root_shadow_interval``, this returns before issuing
    any query. Any error is logged and swallowed — the shadow is
    observational and must never reach the seal path.
    """
    from ..config import settings

    if not getattr(settings, "side_root_shadow_enabled", False):
        return
    try:
        interval = int(getattr(settings, "side_root_shadow_interval", 1) or 1)
        retention = int(getattr(settings, "side_root_shadow_retention", 10_000))
    except (TypeError, ValueError):
        interval, retention = 1, 10_000
    if height % max(1, interval):
        return
    try:
        conn = session.connection().connection
        info = record_shadow(conn, chain_id, height, retention=retention, block_version=block_version)
        metrics_registry.increment("side_root_shadow_blocks_total")
        metrics_registry.set_gauge("side_root_shadow_last_height", float(height))
        if info["recomputed_differed"]:
            # Same sealed height digested twice to different values: the only
            # locally-detectable divergence. The cross-node counter from the
            # design is fed by the fleet digest-compare runs.
            metrics_registry.increment("side_root_divergence_total")
            logger.error(
                "[SIDE-ROOT-SHADOW] height %s recomputed to a different fingerprint (%s) — local divergence signal",
                height,
                info["fingerprint"],
            )
        else:
            logger.info(
                "[SIDE-ROOT-SHADOW] height=%s fingerprint=%s%s",
                height,
                info["fingerprint"],
                " (changed from previous height)" if info["changed_from_previous"] else "",
            )
    # shadow must never raise into the seal path
    except Exception as e:  # noqa: BLE001
        metrics_registry.increment("side_root_shadow_errors_total")
        logger.warning("[SIDE-ROOT-SHADOW] height %s: shadow computation failed (ignored, shadow-only): %s", height, e)
