"""Search routes — advanced transaction and block search on the local chain.db."""

from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import ait_to_units

from chain_client import (
    USE_DATA_LAYER,
    chain_db_connect,
    chain_db_path,
    chain_scope,
    default_chain_id,
    get_data_layer,
    rpc_url_for,
    scoped_where,
)
from .common import like_pattern
from validation import check_page_offset, clamp_page_limit

logger = get_logger(__name__)

router = APIRouter()


def _time_bound(value: str | None, *, end_of_day: bool = False) -> str | None:
    """Normalize a since/until bound to the chain.db 'YYYY-MM-DD HH:MM:SS' text format.

    Timestamps compare lexically, so ISO 'T' separators and a trailing 'Z'
    are folded to the stored shape; a bare date used as ``until`` extends to
    the end of that day.
    """
    if not value:
        return None
    bound = value.strip().replace("T", " ")
    if bound.endswith("Z"):
        bound = bound[:-1]
    if end_of_day and len(bound) == 10:
        bound += " 23:59:59.999999"
    return bound


def _window_clauses(column: str, since: str | None, until: str | None) -> tuple[list[str], list[Any]]:
    """since/until predicates for a timestamp/text column."""
    clauses: list[str] = []
    params: list[Any] = []
    since_bound = _time_bound(since)
    if since_bound:
        clauses.append(f"{column} >= ?")
        params.append(since_bound)
    until_bound = _time_bound(until, end_of_day=True)
    if until_bound:
        clauses.append(f"{column} <= ?")
        params.append(until_bound)
    return clauses, params


async def _search_rows(
    db_path: Path,
    cid: str,
    scope_table: str,
    from_clause: str,
    columns: str,
    order_by: str,
    clauses: list[str],
    params: list[Any],
    limit: int,
    offset: int,
) -> list[Any]:
    """Run a chain-scoped search query; a failed read is a 503, never a silent empty."""
    try:
        async with chain_db_connect(db_path) as conn:
            scope_sql, scope_params = await chain_scope(conn, scope_table, cid)
            where, all_params = scoped_where(" AND ".join(clauses), scope_sql, params, scope_params)
            where_clause = f"WHERE {where}" if where else ""
            cursor = await conn.execute(
                f"SELECT {columns} FROM {from_clause} {where_clause} ORDER BY {order_by} LIMIT ? OFFSET ?",  # nosec B608 # clauses are fixed literals; all values are bound parameters
                [*all_params, limit, offset],
            )
            return list(await cursor.fetchall())
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error searching %s", scope_table)
        raise HTTPException(status_code=503, detail="chain database unavailable") from None


@router.get("/api/search/transactions")
async def search_transactions(
    address: str | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    tx_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    offset: int = 0,
    chain_id: str | None = None,
) -> dict[str, Any]:
    """Advanced transaction search over the local chain database.

    ``amount_min``/``amount_max`` are AIT amounts; ``value`` is stored in
    compute-units, so the bounds convert through ``ait_to_units``.
    """
    limit = clamp_page_limit(limit)
    offset = check_page_offset(offset)
    cid = chain_id or default_chain_id()
    if USE_DATA_LAYER:
        data_layer = get_data_layer()
        if data_layer.use_mock_data:
            result = await data_layer.get_transactions(
                address, amount_min, amount_max, tx_type, since, until, limit, offset, cid, rpc_url_for(cid)
            )
            return result if isinstance(result, dict) else {"transactions": result}  # type: ignore[unreachable]
    db_path = chain_db_path()
    if db_path is None:
        return {"transactions": []}

    clauses: list[str] = []
    params: list[Any] = []
    if address:
        term = like_pattern(address)
        clauses.append(
            "(sender LIKE ? ESCAPE '|' OR recipient LIKE ? ESCAPE '|'"
            " OR tx_hash LIKE ? ESCAPE '|' OR payload LIKE ? ESCAPE '|')"
        )
        params += [term, term, term, term]
    if amount_min is not None:
        clauses.append("value >= ?")
        params.append(ait_to_units(amount_min))
    if amount_max is not None:
        clauses.append("value <= ?")
        params.append(ait_to_units(amount_max))
    if tx_type:
        clauses.append("lower(type) = lower(?)")
        params.append(tx_type)
    window_clauses, window_params = _window_clauses("created_at", since, until)
    clauses += window_clauses
    params += window_params

    rows = await _search_rows(
        db_path,
        cid,
        "transaction",
        '"transaction"',
        "tx_hash, sender, recipient, payload, block_height, created_at, type, status, value, fee, nonce",
        "created_at DESC, tx_hash DESC",
        clauses,
        params,
        limit,
        offset,
    )
    transactions = [
        {
            "tx_hash": tx_hash,
            "sender": sender,
            "recipient": recipient,
            "payload": payload,
            "block_height": block_height,
            "created_at": created_at,
            "type": tx_type,
            "status": status,
            "value": value,
            "fee": fee,
            "nonce": nonce,
        }
        for tx_hash, sender, recipient, payload, block_height, created_at, tx_type, status, value, fee, nonce in rows
    ]
    return {"transactions": transactions}


@router.get("/api/search/blocks")
async def search_blocks(
    validator: str | None = None,
    since: str | None = None,
    until: str | None = None,
    min_tx: int | None = None,
    limit: int = 50,
    offset: int = 0,
    chain_id: str | None = None,
) -> dict[str, Any]:
    """Advanced block search over the local chain database."""
    limit = clamp_page_limit(limit)
    offset = check_page_offset(offset)
    cid = chain_id or default_chain_id()
    if USE_DATA_LAYER:
        data_layer = get_data_layer()
        if data_layer.use_mock_data:
            result = await data_layer.get_blocks(validator, since, until, min_tx, limit, offset, cid, rpc_url_for(cid))
            return result if isinstance(result, dict) else {"blocks": result}  # type: ignore[unreachable]
    db_path = chain_db_path()
    if db_path is None:
        return {"blocks": []}

    clauses: list[str] = []
    params: list[Any] = []
    if validator:
        clauses.append("lower(proposer) = lower(?)")
        params.append(validator)
    if min_tx is not None:
        clauses.append("tx_count >= ?")
        params.append(min_tx)
    window_clauses, window_params = _window_clauses("timestamp", since, until)
    clauses += window_clauses
    params += window_params

    rows = await _search_rows(
        db_path,
        cid,
        "block",
        "block",
        "height, hash, proposer, timestamp, tx_count, state_root",
        "height DESC",
        clauses,
        params,
        limit,
        offset,
    )
    blocks = [
        {
            "height": height,
            "hash": block_hash,
            "proposer": proposer,
            "timestamp": timestamp,
            "txCount": tx_count,
            "stateRoot": state_root,
        }
        for height, block_hash, proposer, timestamp, tx_count, state_root in rows
    ]
    return {"blocks": blocks}
