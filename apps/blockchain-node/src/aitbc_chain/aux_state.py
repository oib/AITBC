"""Non-account side-effect table propagation for state sync.

The account state root covers ``account`` rows only — by design. Tables
like ``stake``, ``bond`` and ``governance_*`` are written by RPC paths
(submit-time) and tx application, but never reach followers: a
``governance vote`` on a follower read zero voting power, bond-gated
checks diverged per node, proposal state existed only on the hub.

These tables ride alongside ``/rpc/state/snapshot`` (all rows up to
``sync_aux_max_rows`` per table — over-cap refuses the snapshot, #3836)
and ``/rpc/state/delta`` (rows touched inside the lookback window). They must
NEVER be folded into ``compute_state_root_full`` — the state root is
account-only by design; changing it invalidates every sealed block's root.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlmodel import select

from .base_models import Bond, Stake, _to_ait_address
from .logger import get_logger

logger = get_logger(__name__)


class _AuxSpec:
    """How one side-effect table serializes/upserts across sync."""

    def __init__(
        self,
        model: type[Any],
        key_fields: tuple[str, ...],
        fields: tuple[str, ...],
        ts_field: str,
        address_fields: tuple[str, ...] = (),
        datetime_fields: tuple[str, ...] = (),
    ) -> None:
        self.model = model
        self.key_fields = key_fields
        self.fields = fields
        self.ts_field = ts_field
        self.address_fields = address_fields
        self.datetime_fields = datetime_fields


AUX_TABLES: dict[str, _AuxSpec] = {
    "stakes": _AuxSpec(
        Stake,
        key_fields=("id",),
        fields=("id", "address", "amount", "locked_until", "status", "created_at", "updated_at"),
        ts_field="updated_at",
        address_fields=("address",),
        datetime_fields=("locked_until", "created_at", "updated_at"),
    ),
    "bonds": _AuxSpec(
        Bond,
        key_fields=("bond_id",),
        fields=(
            "bond_id",
            "provider",
            "amount",
            "locked_until",
            "status",
            "created_tx_hash",
            "released_tx_hash",
            "slashed_tx_hash",
            "created_at",
            "updated_at",
        ),
        ts_field="updated_at",
        address_fields=("provider",),
        datetime_fields=("locked_until", "created_at", "updated_at"),
    ),
    # governance_votes removed: the vote ledger is service-local (operator
    # RPC bookkeeping; apply never reads it), so aux sync must not ship it.
    # Its (proposal_id, lower(voter_address)) duplicate invariant is still
    # enforced per host by the digest monitor via
    # block_deltas.SERVICE_DUP_HARD_FAIL_TABLES.
}


def serialize_aux_rows(
    session: Any,
    chain_id: str,
    changed_since: datetime | None = None,
    max_rows: int | None = None,
) -> dict[str, Any]:
    """Serialize side-effect tables for a sync payload.

    ``changed_since=None`` ships every row (snapshot path). Otherwise only
    rows whose timestamp column is at-or-after the cutoff are shipped
    (delta path). Returns ``{"tables": {name: [row, ...]}, "truncated":
    bool}`` — ``truncated=True`` when any table exceeds ``max_rows`` so the
    caller can fall back to a full snapshot instead of shipping a partial
    table.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    truncated = False
    for name, spec in AUX_TABLES.items():
        stmt = select(spec.model).where(spec.model.chain_id == chain_id)
        if changed_since is not None:
            stmt = stmt.where(getattr(spec.model, spec.ts_field) >= changed_since)
        stmt = stmt.order_by(getattr(spec.model, spec.ts_field))
        if max_rows is not None:
            # Fetch one past the cap: an overflowing table forces the caller
            # to fall back to a full snapshot, so its rows are never shipped —
            # don't materialize (or serialize) them at all. The previous code
            # ran .all() and appended every row before flagging truncation,
            # an unbounded read+serialize on every delta request.
            stmt = stmt.limit(max_rows + 1)
        rows = session.exec(stmt).all()
        if max_rows is not None and len(rows) > max_rows:
            truncated = True
            continue
        for row in rows:
            item: dict[str, Any] = {}
            for f in spec.fields:
                v = getattr(row, f)
                if isinstance(v, datetime):
                    v = v.isoformat()
                item[f] = v
            out.setdefault(name, []).append(item)
    return {"tables": out, "truncated": truncated}


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _check_aux_bounds(
    tables: dict[str, list[dict[str, Any]]],
    *,
    max_rows_per_table: int | None,
    max_payload_bytes: int | None,
) -> None:
    """Enforce the peer-payload bounds before any row is applied (#1628)."""
    if max_payload_bytes is not None:
        # The payload arrived already JSON-parsed, so measure its serialized
        # size — the same bound decode_state_diff applies to the diff (#1627).
        try:
            payload_bytes = len(json.dumps(tables, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            payload_bytes = max_payload_bytes + 1
        if payload_bytes > max_payload_bytes:
            raise ValueError(f"aux_state payload of {payload_bytes} bytes exceeds cap {max_payload_bytes}; refusing sync")
    if max_rows_per_table is not None:
        for name, spec_rows in tables.items():
            if name in AUX_TABLES and isinstance(spec_rows, list) and len(spec_rows) > max_rows_per_table:
                raise ValueError(
                    f"aux_state table {name!r} has {len(spec_rows)} rows, exceeding cap {max_rows_per_table}; refusing sync"
                )


def _normalized_field(spec: _AuxSpec, row: dict[str, Any], f: str) -> Any:
    """Read one serialized field, normalizing addresses and datetimes."""
    v = row.get(f)
    if f in spec.address_fields and isinstance(v, str) and v:
        try:
            v = _to_ait_address(v)
        except (TypeError, ValueError):
            pass
    elif f in spec.datetime_fields:
        v = _parse_dt(v)
    return v


def _aux_lookup_cond(spec: _AuxSpec, chain_id: str, key_values: dict[str, Any]) -> list[Any]:
    cond = [spec.model.chain_id == chain_id]
    for k, v in key_values.items():
        column = getattr(spec.model, k)
        if k in spec.address_fields and isinstance(v, str) and v:
            # Case-insensitive match on address key fields: the fleet
            # carries legacy lowercase rows next to canonical checksum
            # spellings of the same address. An exact-equality lookup
            # misses the lowercase row and INSERTs a second copy —
            # the v0.25.8 governance-vote duplicates. lower() treats
            # both spellings as one natural key; the stored row is
            # still rewritten to canonical form by the update below.
            cond.append(func.lower(column) == v.lower())
        else:
            cond.append(column == v)
    return cond


def _upsert_aux_row(
    session: Any,
    chain_id: str,
    name: str,
    spec: _AuxSpec,
    row: dict[str, Any],
) -> bool:
    """Apply one shipped row; returns True when it counted as applied."""
    key_values: dict[str, Any] = {}
    for k in spec.key_fields:
        v = row.get(k)
        if k in spec.address_fields and isinstance(v, str) and v:
            try:
                v = _to_ait_address(v)
            except (TypeError, ValueError):
                pass
        key_values[k] = v
    if any(v is None or v == "" for v in key_values.values()):
        logger.warning("Skipping %s row with missing key fields: %r", name, row)
        return False
    cond = _aux_lookup_cond(spec, chain_id, key_values)
    existing = session.exec(select(spec.model).where(*cond)).first()
    data: dict[str, Any] = {}
    for f in spec.fields:
        data[f] = _normalized_field(spec, row, f)
    if existing is not None:
        for f, v in data.items():
            # A peer that omits a field (older version, or a
            # legitimately null optional) must not null out a local
            # value — these tables only ever transition None->value.
            if v is None:
                continue
            setattr(existing, f, v)
    else:
        missing = [f for f in spec.fields if f in spec.datetime_fields and data[f] is None]
        if "locked_until" in missing or "voting_starts" in missing or "voting_ends" in missing:
            logger.warning("Skipping %s row missing required datetime fields: %r", name, missing)
            return False
        insert_data = {k: v for k, v in data.items() if v is not None or k in spec.key_fields}
        session.add(spec.model(chain_id=chain_id, **insert_data))
    return True


def upsert_aux_rows(
    session: Any,
    chain_id: str,
    tables: dict[str, list[dict[str, Any]]],
    *,
    max_rows_per_table: int | None = None,
    max_payload_bytes: int | None = None,
) -> dict[str, int]:
    """Upsert side-effect rows shipped by a peer's sync response.

    Keyed on each table's natural unique key (stake by ``id`` — the hub's
    row id is the canonical stake handle; bond by ``bond_id``; proposal by
    ``proposal_id``; vote by ``(proposal_id, voter_address)``). Address
    fields are case-normalized with ``_to_ait_address``. Rows missing a key
    field are skipped loudly — the payload comes from our own peer and a
    malformed row means a bug, not data to guess at.

    ``max_rows_per_table`` / ``max_payload_bytes`` bound the peer-controlled
    payload BEFORE any row is applied (#1628): aux tables ride outside the
    account state root, so the root check cannot catch an oversized or
    hostile aux payload. A violation raises ``ValueError`` — the caller's
    session rolls back, so neither accounts nor parameters commit either.
    """
    _check_aux_bounds(tables, max_rows_per_table=max_rows_per_table, max_payload_bytes=max_payload_bytes)
    counts: dict[str, int] = {}
    for name, spec in AUX_TABLES.items():
        rows = tables.get(name) or []
        applied = 0
        for row in rows:
            if _upsert_aux_row(session, chain_id, name, spec, row):
                applied += 1
        counts[name] = applied
    return counts
