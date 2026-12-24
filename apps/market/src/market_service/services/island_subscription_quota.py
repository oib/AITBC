"""#5189 (AUDIT-IPFS-SUB-STORAGE-NOT-ENFORCED-1): per-member IPFS storage quota
enforcement for island subscriptions.

The subscription a member pays for on-chain books how much the island's own
nodes may keep for them — over all offers. Before this row nothing read the
record: 1 byte booked the same storage as 1 PiB. The market is where data is
accepted (hosting-job creation declares the size, pin-confirm writes the
attested size), so the enforcement lives here.

Reads the chain database directly, read-only, mirroring the established
coordinator-api ``island_ipfs_access`` pattern — the market is a hub-side
service in island topology, colocated with the chain store.

Semantics, deliberately narrow:

- A buyer with **no subscription rows at all** is not a member — enforcement
  is inert for them. The auditor's done-when is member-scoped; closing the
  non-member bypass is a separate product decision (the swarm key itself is
  already subscription-gated). Documented residual of this row.
- A buyer with rows is a member: the effective quota is the sum of the
  quotas of their unexpired subscriptions. All rows expired -> quota 0 —
  they must renew before storing more.
- A missing chain.db means no subscription state exists on this chain —
  enforcement inert. A *present but unreadable* db is inconclusive and the
  write is refused, matching the sibling #4394 posture: never guess
  resource accounting from an unreadable source.
- The quota sums across the member's rows without distinguishing
  ``island_id``: hosting jobs do not name islands, so member-level
  enforcement cannot either. Exact in the one-island-per-chain topology;
  on a multi-island chain a member could spend one island's quota on
  another's storage — tightening requires island-aware jobs, a separate
  design.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


class SubscriptionStateInconclusive(RuntimeError):
    """The subscription store exists but cannot be read — refuse rather than guess."""


def _chain_db_path(chain_id: str) -> Path:
    data_dir = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))
    path = data_dir / chain_id / "chain.db"
    if path.exists():
        return path
    fallback = data_dir / "chain.db"
    if fallback.exists():
        return fallback
    return path


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA query_only=ON")
    return conn


def member_ipfs_quota_bytes(chain_id: str, member_address: str) -> int | None:
    """Effective remaining-bookable quota basis for one member, or None when
    enforcement is inert.

    Returns the summed quota of the member's unexpired subscription rows
    (0 when every row is expired). Returns None when the chain database does
    not exist or the member simply has no rows — enforcement does not apply.
    Raises ``SubscriptionStateInconclusive`` when a present database cannot
    be read or lacks the expected tables: the answer is then unknowable and
    the caller must refuse rather than guess.
    """
    db_path = _chain_db_path(chain_id)
    if not db_path.exists():
        return None
    try:
        with closing(_connect_readonly(db_path)) as conn:
            head_row = conn.execute(
                "SELECT MAX(height) FROM block WHERE chain_id = ?",
                (chain_id,),
            ).fetchone()
            if head_row is None or head_row[0] is None:
                # No blocks — nothing is sealed, so no subscription can be
                # active; but rows could exist. Read them below with height 0.
                head = 0
            else:
                head = int(head_row[0])
            rows = conn.execute(
                "SELECT quota_bytes, expires_at_block FROM ipfs_subscription WHERE chain_id = ? AND member_address = ?",
                (chain_id, member_address),
            ).fetchall()
    except SubscriptionStateInconclusive:
        raise
    except Exception as e:  # noqa: BLE001
        # the read surface is operational, not typed — any failure is inconclusive state
        raise SubscriptionStateInconclusive(f"subscription store present but unreadable: {type(e).__name__}: {e}") from e
    if not rows:
        return None
    total = 0
    for quota, expires in rows:
        try:
            if int(expires) > head:
                total += max(int(quota), 0)
        except (TypeError, ValueError):
            continue
    return total
