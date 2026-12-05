"""Chain client — config constants, data layer, and shared DB/RPC helpers."""

import os
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import aiosqlite
import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.constants import BLOCKCHAIN_RPC_URL
from aitbc.utils import format_ait
from aitbc.utils.chain_id import resolve_chain_id

from validation import (
    MAX_EMBEDDED_TXS_PER_BLOCK,
    check_height_cursor,
    check_page_offset,
    clamp_page_limit,
    validate_chain_id,
    validate_tx_hash,
)

logger = get_logger(__name__)

# Import data layer for toggle between mock and real data
try:
    from aitbc.data_layer import get_data_layer

    USE_DATA_LAYER = True
except ImportError:
    USE_DATA_LAYER = False

__all__ = [
    "USE_DATA_LAYER",
    "default_chain_id",
    "rpc_url_for",
    "get_data_layer",
    "chain_db_path",
    "chain_db_path_for",
    "chain_db_connect",
    "chain_scope",
    "scoped_where",
    "normalize_block",
    "get_chain_head",
    "get_transaction",
    "get_block",
    "get_latest_blocks",
    "get_block_transactions_batch",
]

# Configuration - Multi-chain support
#
# The local chain id is resolved lazily: importing this module must not read
# the environment (tests import it without CHAIN_ID set), and when no id is
# configured the resolver raises ``ChainIdNotConfigured`` rather than
# substituting a hard-coded chain.


def default_chain_id() -> str:
    """Resolve the local chain id (explicit arg > CHAIN_ID env > raise)."""
    return resolve_chain_id()


def rpc_url_for(chain: str) -> str:
    """RPC URL for a chain: the mainnet override, else the local node.

    ait-mainnet previously pointed at a hardcoded host on port 8082. The RPC
    has been on 8202 for some time (aitbc.constants.BLOCKCHAIN_RPC_PORT), so
    every request against that entry failed. Point it at the local node by
    default and let a deployment that really does front a separate mainnet
    node override it.
    """
    if chain == "ait-mainnet":
        return os.getenv("MAINNET_RPC_URL", BLOCKCHAIN_RPC_URL)
    return BLOCKCHAIN_RPC_URL


_DATA_ROOT = Path("/var/lib/aitbc/data")


def chain_db_path() -> Path | None:
    """Path to the local chain database, or None when it does not exist.

    Single source for the ``/var/lib/aitbc/data/<chain>/chain.db`` lookup the
    routers and this module all duplicated inline (PI-EX-001 cleanup — also
    gives tests one monkeypatch point).
    """
    path = Path(str(_DATA_ROOT / resolve_chain_id() / "chain.db"))
    if not path.exists():
        path = Path(str(_DATA_ROOT / "chain.db"))
    return path if path.exists() else None


def chain_db_path_for(chain_id: str | None) -> Path | None:
    """DB path for an explicitly requested chain (#2458).

    ``chain_db_path`` only ever opens the explorer's *local* chain db, so a
    ``?chain_id=bc-2-island-1`` lookup silently searched the wrong file and
    reported sealed island transactions as missing. When the requested chain
    has its own ``data/<chain_id>/chain.db`` on this host, open that instead;
    otherwise fall back to the local db (the chain_scope filter then answers
    honestly — the row is not here).
    """
    if chain_id:
        # #2487: the value is joined into a filesystem path — refuse
        # anything that is not a bare chain name before a ``..`` climb or
        # an absolute path can replace the data root.
        if not validate_chain_id(chain_id):
            logger.warning("Invalid chain_id format for per-chain db lookup")
            return None
        try:
            local = resolve_chain_id()
        # unconfigured local id: try the per-chain path anyway
        except Exception:  # noqa: BLE001
            local = None
        if chain_id != local:
            root = _DATA_ROOT.resolve()
            candidate = _DATA_ROOT / chain_id / "chain.db"
            # Belt over validate_chain_id: the resolved file must still sit
            # at <data-root>/<chain_id>/chain.db — a symlinked chain dir
            # cannot smuggle the open outside the root.
            if candidate.resolve().parent.parent == root and candidate.exists():
                return candidate
    return chain_db_path()


# chain.db is a live WAL store owned by aitbc_chain.database, whose connections get
# busy_timeout=60000. Explorer reads used to open it with sqlite's 5 s default and in
# read-write mode — a checkpoint or writer burst could fail a page load with
# "database is locked". Every explorer connection goes through chain_db_connect so the
# lock-wait budget and the read-only guarantee cannot drift apart per call site.
_CHAIN_DB_TIMEOUT_SECS = 30


def _readonly_db_uri(db_path: Path) -> str:
    """SQLite ``file:`` URI opening ``db_path`` read-only (#2487)."""
    return db_path.resolve().as_uri() + "?mode=ro"


async def _open_chain_db(db_path: Path) -> aiosqlite.Connection:
    """Open ``db_path`` preferring a read-only handle.

    ``mode=ro`` keeps a stray path from being written or growing ``-wal``/
    ``-shm`` side files. A WAL store whose ``-shm`` is gone (node stopped
    cleanly) refuses the read-only open, so fall back to the read-write
    handle — ``PRAGMA query_only=ON`` still blocks every write at the SQL
    layer, exactly as before.
    """
    conn: aiosqlite.Connection | None = None
    try:
        conn = aiosqlite.connect(_readonly_db_uri(db_path), timeout=_CHAIN_DB_TIMEOUT_SECS, uri=True)
        await conn
        # Force the open: a WAL db without -shm only fails once the schema
        # is touched, not on connect.
        await conn.execute("SELECT name FROM sqlite_master LIMIT 1")
        return conn
    # any ro-open failure takes the rw fallback
    except Exception:  # noqa: BLE001
        if conn is not None:
            with suppress(Exception):
                await conn.close()
    conn = aiosqlite.connect(str(db_path), timeout=_CHAIN_DB_TIMEOUT_SECS)
    try:
        await conn
        await conn.execute("SELECT name FROM sqlite_master LIMIT 1")
    except BaseException:
        with suppress(Exception):
            await conn.close()
        raise
    return conn


@asynccontextmanager
async def chain_db_connect(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Open ``chain.db`` read-only where possible with a sane lock-wait budget.

    ``timeout`` maps to sqlite's busy handler (the connect-level equivalent of
    ``PRAGMA busy_timeout``); ``PRAGMA query_only=ON`` makes any accidental write
    fail at the SQL layer instead of mutating the consensus store.
    """
    conn = await _open_chain_db(db_path)
    try:
        await conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        await conn.close()


async def chain_scope(
    conn: aiosqlite.Connection,
    table: str,
    chain_id: str,
    *,
    alias: str = "",
    strict: bool = False,
) -> tuple[str, list[str]]:
    """Chain-id predicate fragment for ``table`` plus its bind params (#1620).

    Returns ``("chain_id = ?", [chain_id])`` — or ``("<alias>.chain_id = ?",
    ...)`` — when the table carries the ``chain_id`` column every consensus
    table has had since the multi-chain schema (``base_models``: ``block``,
    ``transaction``, ``account``, ``receipt``). The fallback
    ``/var/lib/aitbc/data/chain.db`` is a multi-chain store, so without this
    predicate a read for one chain returns another chain's rows.

    A legacy single-chain ``chain.db`` that predates the column yields
    ``("", [])``: the read stays unscoped instead of erroring into the RPC
    fallback, and on such a store there is only one chain anyway, so nothing
    leaks — unless the caller passed ``strict=True`` for an *explicit*
    ``chain_id`` (#2487): then the store cannot prove the rows belong to
    the requested chain, so the scope fails closed with a match-nothing
    predicate instead of returning whatever chain the file happens to
    hold. Callers append the fragment to their WHERE clause and extend the
    bind params — an empty fragment means "no predicate, no params".
    """
    cursor = await conn.execute(f'PRAGMA table_info("{table}")')
    columns = {row[1] for row in await cursor.fetchall()}
    if "chain_id" not in columns:
        return ("1 = 0", []) if strict else ("", [])
    qualified = f"{alias}.chain_id" if alias else "chain_id"
    return f"{qualified} = ?", [chain_id]


def scoped_where(base_where: str, scope_sql: str, params: list[Any], scope_params: list[str]) -> tuple[str, list[Any]]:
    """Append a ``chain_scope`` fragment to a WHERE clause and merge params.

    ``base_where`` may be empty (aggregate/count queries with no other
    predicate); the result is then just the scope fragment or ``""`` —
    callers must omit the WHERE keyword entirely when it is empty.
    """
    where = base_where
    if scope_sql:
        where = f"{where} AND {scope_sql}" if where else scope_sql
        params = [*params, *scope_params]
    return where, params


async def get_block_transactions_batch(
    conn: aiosqlite.Connection,
    chain_id: str,
    heights: Iterable[int],
) -> dict[int, list[tuple[Any, ...]]]:
    """Fetch embedded transaction rows for many blocks in ONE query (#1745).

    The block endpoints used to run one ``block_height = ?`` query per block
    — up to ``MAX_PAGE_LIMIT`` queries per request, each returning up to
    ``MAX_EMBEDDED_TXS_PER_BLOCK`` rows carrying full payload JSON. A single
    ``IN ()`` query with a per-partition ``ROW_NUMBER`` cap collapses that
    fan-out to one round-trip while keeping the same per-block bound (the
    ``cap + 1``-th row remains the truncation sentinel) and the same
    ``created_at, tx_hash`` ordering the per-block queries used.

    Returns ``{height: [tx_row, ...]}``; each row unpacks as
    ``(tx_hash, sender, recipient, payload, type, status, created_at, value,
    fee, nonce)`` — identical columns and order to the queries this
    replaces. Heights with no transactions are absent from the mapping.
    """
    unique_heights = list(dict.fromkeys(heights))
    if not unique_heights:
        return {}
    placeholders = ", ".join("?" for _ in unique_heights)
    tx_scope, tx_scope_params = await chain_scope(conn, "transaction", chain_id)
    where, params = scoped_where(f"block_height IN ({placeholders})", tx_scope, list(unique_heights), tx_scope_params)
    cursor = await conn.cursor()
    await cursor.execute(
        f"""
        SELECT block_height, tx_hash, sender, recipient, payload, type, status, created_at, value, fee, nonce
        FROM (
            SELECT block_height, tx_hash, sender, recipient, payload, type, status, created_at, value, fee, nonce,
                   ROW_NUMBER() OVER (
                       PARTITION BY block_height ORDER BY created_at, tx_hash
                   ) AS _rn
            FROM "transaction"
            WHERE {where}
        )
        WHERE _rn <= ?
        ORDER BY block_height, created_at, tx_hash
    """,  # nosec # WHERE fragments are internally generated clause strings; all values are bound parameters
        [*params, MAX_EMBEDDED_TXS_PER_BLOCK + 1],
    )
    grouped: dict[int, list[tuple[Any, ...]]] = {}
    for row in await cursor.fetchall():
        grouped.setdefault(row[0], []).append(row[1:])
    return grouped


def __getattr__(name: str) -> Any:
    # Backward-compatible lazy shims: ``from chain_client import DEFAULT_CHAIN``
    # or ``BLOCKCHAIN_RPC_URLS`` resolves the environment on first access
    # instead of at chain_client import time.
    if name == "DEFAULT_CHAIN":
        return default_chain_id()
    if name == "BLOCKCHAIN_RPC_URLS":
        return {default_chain_id(): BLOCKCHAIN_RPC_URL, "ait-mainnet": rpc_url_for("ait-mainnet")}
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def normalize_block(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize block data from RPC to explorer format"""
    if not data:
        return {}
    # Map proposer -> validator for UI consistency
    if "proposer" in data and "validator" not in data:
        data["validator"] = data["proposer"]
    # Normalize snake_case -> camelCase for frontend consistency
    if "tx_count" in data and "txCount" not in data:
        data["txCount"] = data["tx_count"]
    if "state_root" in data and "stateRoot" not in data:
        data["stateRoot"] = data["state_root"]
    return data


async def get_chain_head(chain_id: str | None = None) -> dict[str, Any]:
    """Get chain head from specified chain"""
    chain_id = chain_id or default_chain_id()
    try:
        rpc_url = rpc_url_for(chain_id)
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{rpc_url}/rpc/head", params={"chain_id": chain_id})
            if response.status_code == 200:
                return normalize_block(response.json())
    except Exception:
        logger.exception("Error getting chain head for %s", chain_id)
    return {}


async def get_transaction(tx_hash: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get transaction by hash from specified chain using direct DB lookup"""
    chain_id = chain_id or default_chain_id()
    if not validate_chain_id(chain_id):
        logger.warning("Invalid chain_id format")
        return {}
    # EXPLORER-VALID-1 (#1493): the RPC fallback interpolates tx_hash into the
    # URL path — an unvalidated hash could climb or smuggle a query. The DB
    # path is parameterized, but the fallback exists for DB-less deployments.
    if not validate_tx_hash(tx_hash):
        logger.warning("Invalid tx_hash format")
        return {}
    # #3708: callers hand us bare or uppercase hashes (search box, tx.html);
    # canonical storage is 0x-prefixed lowercase. Try both spellings like
    # /api/transactions/by-hash/, with the legacy case-insensitive scan for
    # non-canonical rows.
    bare_hash = (tx_hash[2:] if tx_hash.startswith("0x") else tx_hash).lower()
    try:
        db_path = chain_db_path()
        if db_path is not None:
            async with chain_db_connect(db_path) as conn:
                cursor = await conn.cursor()

                scope_sql, scope_params = await chain_scope(conn, "transaction", chain_id)
                where, params = scoped_where("tx_hash IN (?, ?)", scope_sql, [f"0x{bare_hash}", bare_hash], scope_params)
                await cursor.execute(
                    f"""
                    SELECT tx_hash, sender, recipient, payload, block_height, created_at, type, status, value, fee, nonce
                    FROM "transaction"
                    WHERE {where}
                """,  # nosec # WHERE fragments are internally generated clause strings; all values are bound parameters
                    params,
                )

                result = await cursor.fetchone()
                if result is None:
                    legacy_where, legacy_params = scoped_where(
                        "lower(replace(tx_hash, '0x', '')) = ?", scope_sql, [bare_hash], scope_params
                    )
                    await cursor.execute(
                        f"""
                        SELECT tx_hash, sender, recipient, payload, block_height, created_at, type, status, value, fee, nonce
                        FROM "transaction"
                        WHERE {legacy_where}
                    """,  # nosec # WHERE fragments are internally generated clause strings; all values are bound parameters
                        legacy_params,
                    )
                    result = await cursor.fetchone()

            if result:
                tx_hash_db, sender, recipient, payload, block_height, created_at, tx_type, status, value, fee, nonce = result
                return {
                    "hash": tx_hash_db,
                    "tx_hash": tx_hash_db,
                    "sender": sender,
                    "from": sender,
                    "recipient": recipient,
                    "to": recipient,
                    "payload": payload,
                    "block_height": block_height,
                    "created_at": created_at,
                    "type": tx_type,
                    "status": status,
                    "value": value,
                    "value_ait": format_ait(value) if value else "0 AIT",
                    "fee": fee,
                    "fee_ait": format_ait(fee) if fee else "0 AIT",
                    "nonce": nonce,
                }

        # Fallback to RPC if DB lookup fails — canonical spelling (#3708).
        # #3709: the route is /rpc/transaction/{tx_hash}; /rpc/tx/<hash>
        # never existed, so every DB miss 404'd.
        rpc_url = rpc_url_for(chain_id)
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{rpc_url}/rpc/transaction/0x{bare_hash}", params={"chain_id": chain_id})
            if response.status_code == 200:
                return response.json()  # type: ignore[no-any-return]
    except Exception:
        logger.exception("Error getting transaction %s for %s", tx_hash, chain_id)
    return {}


async def get_block(height: int, chain_id: str | None = None) -> dict[str, Any]:
    """Get a specific block by height from specified chain using real blockchain DB"""
    chain_id = chain_id or default_chain_id()
    if not validate_chain_id(chain_id):
        logger.warning("Invalid chain_id format")
        return {}
    try:
        # First try blockchain database for direct lookup
        db_path = chain_db_path()
        if db_path is not None:
            async with chain_db_connect(db_path) as conn:
                cursor = await conn.cursor()

                # Get block data — scoped to the requested chain so a
                # multi-chain store cannot return another chain's block.
                block_scope, block_scope_params = await chain_scope(conn, "block", chain_id)
                block_where, block_params = scoped_where("height = ?", block_scope, [height], block_scope_params)
                await cursor.execute(
                    f"""
                    SELECT height, hash, proposer, timestamp, tx_count, state_root
                    FROM block
                    WHERE {block_where}
                """,  # nosec # WHERE fragments are internally generated clause strings; all values are bound parameters
                    block_params,
                )

                result = await cursor.fetchone()

                if result:
                    height, block_hash, proposer, timestamp, tx_count, state_root = result

                    # Get transactions for this block — same chain scope:
                    # block_height alone collides across chains. Batched
                    # single-block fetch (EXPLORER-DEEP2-1, #1745); the
                    # cap+1 sentinel still detects truncation.
                    tx_rows = (await get_block_transactions_batch(conn, chain_id, [height])).get(height, [])

                    transactions = []
                    truncated = len(tx_rows) > MAX_EMBEDDED_TXS_PER_BLOCK
                    for tx_row in tx_rows[:MAX_EMBEDDED_TXS_PER_BLOCK]:
                        tx_hash, sender, recipient, payload, tx_type, status, created_at, value, fee, nonce = tx_row
                        transactions.append(
                            {
                                "tx_hash": tx_hash,
                                "sender": sender,
                                "recipient": recipient,
                                "payload": payload,
                                "amount": value,
                                "amount_ait": format_ait(value) if value else "0 AIT",
                                "fee": fee,
                                "fee_ait": format_ait(fee) if fee else "0 AIT",
                                "nonce": nonce,
                                "type": tx_type,
                                "status": status,
                                "created_at": created_at,
                            }
                        )

                    return {
                        "height": height,
                        "hash": block_hash,
                        "proposer": proposer,
                        "timestamp": timestamp,
                        "txCount": tx_count,
                        "stateRoot": state_root,
                        "transactions": transactions,
                        "transactions_truncated": truncated,
                    }
                else:
                    return {}
        else:
            # Fallback to RPC method
            rpc_url = rpc_url_for(chain_id)
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{rpc_url}/rpc/blocks/{height}", params={"chain_id": chain_id, "include_tx": "false"}
                )
                if response.status_code == 200:
                    return normalize_block(response.json())
                elif response.status_code == 404:
                    # Block not found - return empty (will be handled by caller)
                    return {}
    except Exception:
        logger.exception("Error getting block %s for %s", height, chain_id)
    return {}


async def get_latest_blocks(limit: int = 10, chain_id: str | None = None, offset: int = 0) -> list[dict[str, Any]]:
    """Get latest blocks (block dicts only — ``get_latest_blocks_page`` also
    returns ``next_cursor`` for keyset pagination, #1717)."""
    blocks, _next_cursor = await get_latest_blocks_page(limit, chain_id, offset)
    return blocks


def _block_dict_with_txs(row: Any, tx_rows: list) -> dict[str, Any]:
    """Format one block row plus its batched tx rows into the API shape."""
    height, block_hash, proposer, timestamp, tx_count, state_root = row
    transactions = []
    truncated = len(tx_rows) > MAX_EMBEDDED_TXS_PER_BLOCK
    for tx_row in tx_rows[:MAX_EMBEDDED_TXS_PER_BLOCK]:
        tx_hash, sender, recipient, payload, tx_type, status, created_at, value, fee, nonce = tx_row
        transactions.append(
            {
                "tx_hash": tx_hash,
                "sender": sender,
                "recipient": recipient,
                "payload": payload,
                "amount": value,
                "amount_ait": format_ait(value) if value else "0 AIT",
                "fee": fee,
                "fee_ait": format_ait(fee) if fee else "0 AIT",
                "nonce": nonce,
                "type": tx_type,
                "status": status,
                "created_at": created_at,
            }
        )
    return {
        "height": height,
        "hash": block_hash,
        "proposer": proposer,
        "timestamp": timestamp,
        "txCount": tx_count,
        "stateRoot": state_root,
        "transactions": transactions,
        "transactions_truncated": truncated,
    }


async def get_latest_blocks_page(
    limit: int = 10,
    chain_id: str | None = None,
    offset: int = 0,
    cursor: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Get latest blocks plus ``next_cursor`` for keyset pagination (#1717).

    ``cursor`` takes a previous ``next_cursor`` (a block height) and pages
    by ``height < cursor`` instead of OFFSET, so blocks appended between
    calls cannot shift the window. ``offset`` still composes on top.
    """
    chain_id = chain_id or default_chain_id()
    # PI-EX-001: bound before the value reaches SQL LIMIT/OFFSET or the RPC
    # fallback's height arithmetic — callers include the public route and the
    # export route, so the clamp lives here as well as at the edge.
    limit = clamp_page_limit(limit)
    offset = check_page_offset(offset)
    cursor_height = check_height_cursor(cursor)
    next_cursor: str | None = None
    try:
        # First try blockchain database for direct lookup
        db_path = chain_db_path()
        if db_path is not None:
            async with chain_db_connect(db_path) as conn:
                db_cursor = await conn.cursor()

                # Get latest blocks with offset — scoped to the requested
                # chain; height ordering alone interleaves chains. The
                # keyset predicate goes into the same base fragment so the
                # scope params keep their positions (#1620, #1717).
                block_scope, block_scope_params = await chain_scope(conn, "block", chain_id)
                base_where = "height < ?" if cursor_height is not None else ""
                base_params = [cursor_height] if cursor_height is not None else []
                block_where, block_params = scoped_where(base_where, block_scope, base_params, block_scope_params)
                where_clause = f"WHERE {block_where}" if block_where else ""
                await db_cursor.execute(
                    f"""
                    SELECT height, hash, proposer, timestamp, tx_count, state_root
                    FROM block
                    {where_clause}
                    ORDER BY height DESC
                    LIMIT ? OFFSET ?
                """,  # nosec # WHERE fragments are internally generated clause strings; all values are bound parameters
                    [*block_params, limit + 1, offset],
                )

                blocks = []
                rows = list(await db_cursor.fetchall())
                # One extra row proves a next page exists before next_cursor
                # is emitted — never point past the last returned row.
                if len(rows) > limit:
                    next_cursor = str(rows[limit - 1][0])
                    rows = rows[:limit]
                # EXPLORER-DEEP2-1 (#1745): one batched tx query for the whole
                # page instead of one query per block (was N+1, ~40k embedded
                # tx rows worst case). Same per-block cap + truncation sentinel.
                tx_rows_by_height = await get_block_transactions_batch(conn, chain_id, [row[0] for row in rows])
                for row in rows:
                    blocks.append(_block_dict_with_txs(row, tx_rows_by_height.get(row[0], [])))

                return blocks, next_cursor
        else:
            # Fallback to RPC method
            rpc_url = rpc_url_for(chain_id)
            async with httpx.AsyncClient() as client:
                # Get current head to know the height
                head_response = await client.get(f"{rpc_url}/rpc/head", params={"chain_id": chain_id})
                if head_response.status_code == 200:
                    head = head_response.json()
                    current_height = head.get("height", 0)
                    if current_height == 0:
                        return [], None

                    # The keyset cursor is an upper bound: page the heights
                    # strictly below it (blocks-range end is inclusive).
                    end_height = min(current_height, cursor_height - 1) if cursor_height is not None else current_height
                    if end_height < 1:
                        return [], None
                    # Fetch real blocks from blockchain DB via blocks-range —
                    # wide enough to cover offset + one sentinel row.
                    start_height = max(1, end_height - limit - offset)
                    range_response = await client.get(
                        f"{rpc_url}/rpc/blocks-range",
                        params={
                            "start": start_height,
                            "end": end_height,
                            "include_tx": "false",
                            "chain_id": chain_id,
                        },
                    )
                    if range_response.status_code == 200:
                        range_data = range_response.json()
                        blocks = range_data.get("blocks", [])
                        # Normalize and reverse to show newest first
                        blocks = [normalize_block(b) for b in blocks]
                        blocks.reverse()
                        page = blocks[offset : offset + limit]
                        if len(blocks) > offset + limit and page:
                            last_height = page[-1].get("height")
                            next_cursor = str(last_height) if last_height is not None else None
                        return page, next_cursor
            return [], None
    except Exception:
        logger.exception("Error getting latest blocks")
        return [], None
