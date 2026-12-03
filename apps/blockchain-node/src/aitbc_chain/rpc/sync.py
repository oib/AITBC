"""
Sync-related RPC endpoints.
"""

import asyncio
import json
import os
import socket
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Any, cast
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy import select as sa_select
from sqlmodel import Session, col, delete, select

from aitbc.rate_limiting import rate_limit

from ..config import settings
from ..database import session_scope
from ..logger import get_logger
from ..models import Account, Block, ChainParameter, ChainParameterHistory, Transaction
from .utils import get_chain_id, import_advisory_acquire, import_advisory_release, require_admin_signature

_logger = get_logger(__name__)
_last_import_time = 0
_import_lock = asyncio.Lock()


def _serialize_optional_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if hasattr(value, "isoformat"):
        return cast(str, value.isoformat())
    return str(value)


def _parse_datetime_value(value: Any, field_name: str) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid {field_name}: {value}") from exc
    raise HTTPException(status_code=400, detail=f"Invalid {field_name} type: {type(value).__name__}") from None


_EXPORT_BATCH_SIZE = 1000
_IMPORT_BATCH_SIZE = 500


def _json_encode(value: Any) -> str:
    # Keep the default json.dumps separators/escaping: the streamed bytes are
    # byte-compatible with the pre-streaming export document, including the
    # meaning of export_size_bytes for clients that parse and re-serialize.
    return json.dumps(value)


class _ExportSizeEncoder:
    """Encode export-data bytes while counting the exact inner JSON size."""

    def __init__(self) -> None:
        self.size = 0

    def raw(self, value: str) -> bytes:
        data = value.encode("utf-8")
        self.size += len(data)
        return data

    def json(self, value: Any) -> bytes:
        return self.raw(_json_encode(value))


def _stream_json_array(encoder: _ExportSizeEncoder, values: Iterable[dict[str, Any]]) -> Iterator[bytes]:
    yield encoder.raw("[")
    first = True
    for value in values:
        if not first:
            yield encoder.raw(", ")
        yield encoder.json(value)
        first = False
    yield encoder.raw("]")


def _rows(session: Session, statement: Any) -> Iterator[Any]:
    result = session.execute(statement.execution_options(yield_per=_EXPORT_BATCH_SIZE)).mappings()
    try:
        yield from result
    finally:
        result.close()


def _iter_export_blocks(session: Session, chain_id: str) -> Iterator[dict[str, Any]]:
    statement = (
        sa_select(
            col(Block.chain_id),
            col(Block.height),
            col(Block.hash),
            col(Block.parent_hash),
            col(Block.proposer),
            col(Block.timestamp),
            col(Block.state_root),
            col(Block.tx_count),
            col(Block.aux_state_root),
            col(Block.block_metadata),
        )
        .where(col(Block.chain_id) == chain_id)
        .order_by(col(Block.height).asc(), col(Block.id).desc())
    )
    last_height: int | None = None
    duplicate_count = 0
    for row in _rows(session, statement):
        height = int(row["height"])
        # Ordering is height ASC, id DESC, so the first row for a height is
        # the same latest-id row the old materialized export retained.
        if last_height == height:
            duplicate_count += 1
            continue
        last_height = height
        timestamp = row["timestamp"]
        yield {
            "chain_id": row["chain_id"],
            "height": height,
            "hash": row["hash"],
            "parent_hash": row["parent_hash"],
            "proposer": row["proposer"],
            "timestamp": timestamp.isoformat() if timestamp else None,
            "state_root": row["state_root"],
            "tx_count": row["tx_count"],
            "aux_state_root": row["aux_state_root"],
            "block_metadata": row["block_metadata"],
        }
    if duplicate_count:
        _logger.warning("Filtered %s duplicate exported blocks for chain %s", duplicate_count, chain_id)


def _iter_export_accounts(session: Session, chain_id: str) -> Iterator[dict[str, Any]]:
    statement = (
        sa_select(col(Account.chain_id), col(Account.address), col(Account.balance), col(Account.nonce))
        .where(col(Account.chain_id) == chain_id)
        .order_by(col(Account.address))
    )
    for row in _rows(session, statement):
        yield {
            "chain_id": row["chain_id"],
            "address": row["address"],
            "balance": row["balance"],
            "nonce": row["nonce"],
        }


def _iter_export_transactions(session: Session, chain_id: str) -> Iterator[dict[str, Any]]:
    statement = (
        sa_select(
            col(Transaction.id),
            col(Transaction.chain_id),
            col(Transaction.tx_hash),
            col(Transaction.block_height),
            col(Transaction.sender),
            col(Transaction.recipient),
            col(Transaction.type),
            col(Transaction.payload),
            col(Transaction.envelope),
            col(Transaction.value),
            col(Transaction.fee),
            col(Transaction.nonce),
            col(Transaction.timestamp),
            col(Transaction.status),
            col(Transaction.created_at),
            col(Transaction.tx_metadata),
        )
        .where(col(Transaction.chain_id) == chain_id)
        .order_by(col(Transaction.block_height).asc(), col(Transaction.id).asc())
    )
    for row in _rows(session, statement):
        created_at = row["created_at"]
        yield {
            "id": row["id"],
            "chain_id": row["chain_id"],
            "tx_hash": row["tx_hash"],
            "block_height": row["block_height"],
            "sender": row["sender"],
            "recipient": row["recipient"],
            "type": row["type"],
            "payload": row["payload"],
            "envelope": row["envelope"],
            "value": row["value"],
            "fee": row["fee"],
            "nonce": row["nonce"],
            "timestamp": _serialize_optional_timestamp(row["timestamp"]),
            "status": row["status"],
            "created_at": created_at.isoformat() if created_at else None,
            "tx_metadata": row["tx_metadata"],
        }


def _iter_export_chain_parameters(session: Session, chain_id: str) -> Iterator[dict[str, Any]]:
    statement = sa_select(
        col(ChainParameter.parameter),
        col(ChainParameter.value),
        col(ChainParameter.proposal_id),
        col(ChainParameter.applied_height),
    ).where(col(ChainParameter.chain_id) == chain_id)
    for row in _rows(session, statement):
        yield {
            "parameter": row["parameter"],
            "value": row["value"],
            "proposal_id": row["proposal_id"],
            "applied_height": row["applied_height"],
        }


def _iter_export_parameter_history(session: Session, chain_id: str) -> Iterator[dict[str, Any]]:
    statement = (
        sa_select(
            col(ChainParameterHistory.parameter),
            col(ChainParameterHistory.value),
            col(ChainParameterHistory.proposal_id),
            col(ChainParameterHistory.applied_height),
        )
        .where(col(ChainParameterHistory.chain_id) == chain_id)
        .order_by(col(ChainParameterHistory.applied_height).asc(), col(ChainParameterHistory.parameter).asc())
    )
    for row in _rows(session, statement):
        yield {
            "parameter": row["parameter"],
            "value": row["value"],
            "proposal_id": row["proposal_id"],
            "applied_height": row["applied_height"],
        }


def _count_rows(session: Session, model: Any, chain_id: str) -> int:
    return int(session.exec(select(func.count()).select_from(model).where(model.chain_id == chain_id)).one())


def _stream_chain_export(chain_id: str) -> Iterator[bytes]:
    """Stream the legacy single-document export with bounded row retention.

    The byte shape remains one JSON document with the same keys. Counts are
    cheap aggregate queries; rows are projected as columns and consumed in
    database batches, so neither the ORM identity map nor a Python list grows
    with chain size. ``export_size_bytes`` is emitted after ``export_data``
    (as before) once the exact streamed inner byte count is known.
    """
    encoder = _ExportSizeEncoder()
    yield b'{"success": true, "export_data": '
    with session_scope() as session:
        block_count = int(
            session.exec(select(func.count(col(Block.height).distinct())).where(Block.chain_id == chain_id)).one()
        )
        account_count = _count_rows(session, Account, chain_id)
        transaction_count = _count_rows(session, Transaction, chain_id)

        yield encoder.raw("{")
        scalar_fields = (
            ("chain_id", chain_id),
            ("export_timestamp", datetime.now(UTC).isoformat()),
            ("block_count", block_count),
            ("account_count", account_count),
            ("transaction_count", transaction_count),
        )
        for index, (key, value) in enumerate(scalar_fields):
            if index:
                yield encoder.raw(", ")
            yield encoder.raw(_json_encode(key) + ": ")
            yield encoder.json(value)

        array_sections = (
            ("blocks", _iter_export_blocks(session, chain_id)),
            ("accounts", _iter_export_accounts(session, chain_id)),
            ("transactions", _iter_export_transactions(session, chain_id)),
            ("chain_parameters", _iter_export_chain_parameters(session, chain_id)),
            ("parameter_history", _iter_export_parameter_history(session, chain_id)),
        )
        for key, values in array_sections:
            yield encoder.raw(", " + _json_encode(key) + ": ")
            yield from _stream_json_array(encoder, values)
        yield encoder.raw("}")
    yield f', "export_size_bytes": {encoder.size}}}'.encode()


def _dedupe_import_blocks(blocks: list[dict[str, Any]], chain_id: str) -> list[dict[str, Any]]:
    latest_by_height: dict[int, dict[str, Any]] = {}
    duplicate_count = 0
    for block_data in blocks:
        if "height" not in block_data:
            raise HTTPException(status_code=400, detail="Block height is required")
        try:
            height = int(block_data["height"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid block height: {block_data.get('height')}") from exc
        block_chain_id = block_data.get("chain_id")
        if block_chain_id and block_chain_id != chain_id:
            raise HTTPException(
                status_code=400, detail=f"Mismatched block chain_id '{block_chain_id}' for import chain '{chain_id}'"
            )
        normalized_block = dict(block_data)
        normalized_block["height"] = height
        normalized_block["chain_id"] = chain_id
        if height in latest_by_height:
            duplicate_count += 1
        latest_by_height[height] = normalized_block
    if duplicate_count:
        _logger.warning("Filtered %s duplicate imported blocks for chain %s", duplicate_count, chain_id)
    return [latest_by_height[height] for height in sorted(latest_by_height)]


@rate_limit(rate=200, per=60)
def export_chain(request: Request, chain_id: str | None = None) -> Response:
    """Export full chain state as one JSON document, streamed row-by-row.

    Compatibility: this deliberately keeps the legacy response contract — a
    single JSON object with ``success``, ``export_data`` and
    ``export_size_bytes`` — because ``force_sync`` and operators feed the
    parsed document straight to import. Chunked transfer encoding does not
    change that document for ``requests``/FastAPI clients, while avoiding the
    unbounded ORM/list materialization that made one export a permanent RSS
    step-up.
    """
    chain_id = get_chain_id(chain_id)
    try:
        return StreamingResponse(_stream_chain_export(chain_id), media_type="application/json")
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Error exporting chain: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _block_from_import_data(block_data: dict[str, Any], chain_id: str) -> Block:
    for field in ("hash", "parent_hash", "proposer"):
        if not block_data.get(field):
            raise HTTPException(status_code=400, detail=f"Block {block_data.get('height')} missing {field}")
    block_timestamp = _parse_datetime_value(block_data.get("timestamp"), "block timestamp") or datetime.now(UTC)
    return Block(
        chain_id=chain_id,
        height=block_data["height"],
        hash=block_data["hash"],
        parent_hash=block_data["parent_hash"],
        proposer=block_data["proposer"],
        timestamp=block_timestamp,
        state_root=block_data.get("state_root"),
        tx_count=block_data.get("tx_count", 0),
        aux_state_root=block_data.get("aux_state_root"),
        block_metadata=block_data.get("block_metadata"),
    )


def _account_from_import_data(account_data: dict[str, Any], chain_id: str) -> Account:
    account_chain_id = account_data.get("chain_id", chain_id)
    if account_chain_id != chain_id:
        raise HTTPException(
            status_code=400,
            detail=f"Mismatched account chain_id '{account_chain_id}' for import chain '{chain_id}'",
        )
    try:
        return Account(
            chain_id=account_chain_id,
            address=account_data["address"],
            balance=account_data["balance"],
            nonce=account_data["nonce"],
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"Account record missing field: {exc}") from exc


def _transaction_from_import_data(tx_data: dict[str, Any], chain_id: str) -> Transaction:
    tx_chain_id = tx_data.get("chain_id", chain_id)
    if tx_chain_id != chain_id:
        raise HTTPException(
            status_code=400,
            detail=f"Mismatched transaction chain_id '{tx_chain_id}' for import chain '{chain_id}'",
        )
    try:
        tx_payload = tx_data.get("payload") or {}
        # ``type`` is a column every type-filtered consensus query relies on
        # (GOVERNANCE_EXECUTE replay, BRIDGE_LOCK/ESCROW_LOCK lookups) —
        # restore it with the same precedence _tx_type uses: explicit field,
        # then payload.type, then TRANSFER.
        tx_type = tx_data.get("type") or tx_payload.get("type") or "TRANSFER"
        tx = Transaction(
            id=tx_data.get("id"),
            chain_id=tx_chain_id,
            tx_hash=str(tx_data.get("tx_hash") or tx_data.get("id") or ""),
            block_height=tx_data.get("block_height"),
            sender=tx_data["sender"],
            recipient=tx_data["recipient"],
            type=tx_type,
            payload=tx_payload,
            envelope=tx_data.get("envelope"),
            value=tx_data.get("value", 0),
            fee=tx_data.get("fee", 0),
            nonce=tx_data.get("nonce", 0),
            timestamp=_serialize_optional_timestamp(tx_data.get("timestamp")),
            status=tx_data.get("status", "pending"),
            tx_metadata=tx_data.get("tx_metadata"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"Transaction record missing field: {exc}") from exc
    created_at = _parse_datetime_value(tx_data.get("created_at"), "transaction created_at")
    if created_at is not None:
        tx.created_at = created_at
    return tx


def _validate_import_records(
    unique_blocks: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    chain_id: str,
) -> None:
    """Validate the full payload before any deletion happens.

    The constructors are deliberately run once here and their objects
    discarded: validation must cover every row before the destructive wipe,
    but retaining the objects would recreate the unbounded identity-map /
    Python-object memory footprint this import path is meant to avoid.
    """
    for block_data in unique_blocks:
        _block_from_import_data(block_data, chain_id)
    for account_data in accounts:
        _account_from_import_data(account_data, chain_id)
    for tx_data in transactions:
        _transaction_from_import_data(tx_data, chain_id)


def _insert_import_rows(session: Session, rows: list[dict[str, Any]], builder: Any, chain_id: str) -> int:
    """Build and insert rows in bounded ORM batches inside the caller's transaction."""
    inserted = 0
    pending: list[Any] = []
    for row in rows:
        pending.append(builder(row, chain_id))
        if len(pending) >= _IMPORT_BATCH_SIZE:
            session.add_all(pending)
            session.flush()
            # Do not let the identity map pin every imported ORM object until
            # commit. Flush has already issued the INSERTs inside the atomic
            # transaction; detaching them does not commit or lose them.
            session.expunge_all()
            inserted += len(pending)
            pending.clear()
    if pending:
        session.add_all(pending)
        session.flush()
        session.expunge_all()
        inserted += len(pending)
    return inserted


def _resolve_import_chain_id(import_data: dict[str, Any]) -> str:
    """The chain an import payload targets: top-level ``chain_id``, else the
    first block's, else the node's configured chain."""
    chain_id = import_data.get("chain_id")
    blocks = import_data.get("blocks") or []
    if not chain_id and blocks:
        chain_id = blocks[0].get("chain_id")
    return get_chain_id(chain_id)


def _import_chain_data(import_data: dict[str, Any]) -> dict[str, Any]:
    """Validated, atomic chain import. Caller is responsible for admin auth."""
    chain_id = _resolve_import_chain_id(import_data)
    blocks = import_data.get("blocks", [])
    accounts = import_data.get("accounts", [])
    transactions = import_data.get("transactions", [])
    unique_blocks = _dedupe_import_blocks(blocks, chain_id)
    if not unique_blocks:
        raise HTTPException(status_code=400, detail="No blocks to import")
    # Validate the entire payload before any deletion happens. Objects are
    # rebuilt in bounded batches after the wipe; validation itself must not
    # retain a parallel object graph for the whole chain.
    _validate_import_records(unique_blocks, accounts, transactions, chain_id)
    with session_scope() as session:
        # COUNT, not an entity scan: the previous form hydrated every Block
        # row (plus selectin transactions/receipts) only to call len() on it.
        existing_count = session.exec(select(func.count()).select_from(Block).where(Block.chain_id == chain_id)).one()
        if existing_count > 0:
            _logger.info("Replacing existing chain with %s blocks", existing_count)
        _logger.info("Clearing existing transactions for chain %s", chain_id)
        session.execute(delete(Transaction).where(Transaction.chain_id == chain_id))  # type: ignore[arg-type]
        _logger.info("Clearing chain parameter state for chain %s", chain_id)
        session.execute(delete(ChainParameterHistory).where(ChainParameterHistory.chain_id == chain_id))  # type: ignore[arg-type]
        session.execute(delete(ChainParameter).where(ChainParameter.chain_id == chain_id))  # type: ignore[arg-type]
        if accounts:
            _logger.info("Clearing existing accounts for chain %s", chain_id)
            session.execute(delete(Account).where(Account.chain_id == chain_id))  # type: ignore[arg-type]
        _logger.info("Clearing existing blocks for chain %s", chain_id)
        session.execute(delete(Block).where(Block.chain_id == chain_id))  # type: ignore[arg-type]
        _logger.info("Importing %s unique blocks (filtered from %s total)", len(unique_blocks), len(blocks))
        imported_blocks = _insert_import_rows(session, unique_blocks, _block_from_import_data, chain_id)
        imported_accounts = _insert_import_rows(session, accounts, _account_from_import_data, chain_id)
        imported_transactions = _insert_import_rows(session, transactions, _transaction_from_import_data, chain_id)
        # Rebuild parameter history + current rows from the imported chain's
        # sealed executes — the old chain's parameter state must not bleed
        # into the new lineage, and leaving the tables empty would fail the
        # authority gates closed on every subsequent block. Every import
        # batch has already been flushed, so the rebuild sees the new rows.
        from ..database import _rebuild_chain_parameters

        _rebuild_chain_parameters(session, chain_id)
        # Then restore the exporter's parameter tables verbatim. This covers
        # rows the execute replay cannot regenerate: genesis-seeded parameters
        # (``_seed_chain_parameters`` runs only at chain creation) and rows
        # received via peer state sync. History rows the rebuild already wrote
        # are first-write-protected, so execute-derived history stays canonical;
        # current rows update to exactly what the source node carried.
        shipped_params = import_data.get("chain_parameters") or []
        shipped_history = import_data.get("parameter_history") or []
        if shipped_params or shipped_history:
            from ..sync_state import _upsert_chain_parameters

            applied = _upsert_chain_parameters(session, chain_id, shipped_params, shipped_history)
            _logger.info(
                "Restored %s chain_parameter rows (%s history rows) from import payload for chain %s",
                applied,
                len(shipped_history),
                chain_id,
            )
        else:
            _logger.warning(
                "Import payload for chain %s carries no chain_parameters/parameter_history sections "
                "(old export format): only parameters set by sealed GOVERNANCE_EXECUTE transactions "
                "were restored — genesis-seeded or peer-synced parameter rows are not recoverable",
                chain_id,
            )
        # One commit for delete+import: any failure above rolls the whole
        # thing back and the existing chain stays intact.
        session.commit()
        return {
            "success": True,
            "imported_blocks": imported_blocks,
            "imported_accounts": imported_accounts,
            "imported_transactions": imported_transactions,
            "chain_id": chain_id,
            "message": f"Successfully imported {imported_blocks} blocks",
        }


@rate_limit(rate=50, per=60)
async def import_chain(request: Request, import_data: dict[str, Any]) -> dict[str, Any]:
    """Import chain state from JSON for manual synchronization (admin only)"""
    async with _import_lock:
        _import_advisory = None
        try:
            require_admin_signature(import_data, import_data.get("admin_address"), import_data.get("admin_signature"))
            _import_advisory = import_advisory_acquire(get_chain_id(None))
            return _import_chain_data(import_data)
        except HTTPException:
            raise
        except Exception as e:
            _logger.error("Error importing chain: %s", e)
            _logger.exception("Unhandled exception")

            raise HTTPException(status_code=500, detail="Internal server error") from e
        finally:
            import_advisory_release(_import_advisory)


def _address_is_forbidden(ip: Any) -> bool:
    """True for addresses a peer URL must never point at.

    IPv4-mapped IPv6 addresses are checked as their embedded IPv4 address so
    ``::ffff:127.0.0.1`` is treated as loopback. Private and global addresses
    are allowed (fleet peers sync over internal LANs); everything else —
    loopback, link-local/cloud-metadata, reserved, multicast, unspecified —
    is forbidden.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


async def _validate_force_sync_peer_url(peer_url: Any) -> None:
    """SSRF guard for force_sync's admin-chosen peer.

    Resolves the host and rejects loopback, link-local (cloud metadata),
    reserved, multicast and unspecified addresses. Private/global addresses
    stay allowed — fleet peers are internal-addressed (10.x) and sync over
    the LAN.
    """
    if not peer_url:
        raise HTTPException(status_code=400, detail="peer_url is required")
    parsed = urlparse(peer_url)
    if not parsed.scheme or parsed.scheme not in ["http", "https"]:
        raise HTTPException(status_code=400, detail="Invalid URL scheme")
    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Invalid peer URL")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid peer URL port") from e
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, hostname, port)
        resolved = {ip_address(info[4][0]) for info in infos}
    except socket.gaierror as e:
        raise HTTPException(status_code=400, detail=f"Cannot resolve peer host: {e}") from e
    except ValueError as e:
        # getaddrinfo can return scoped literals (e.g. "fe80::1%eth0")
        # that ip_address() cannot parse — unparseable means forbidden.
        raise HTTPException(status_code=400, detail="Peer URL resolves to a forbidden address") from e
    if not resolved or any(_address_is_forbidden(ip) for ip in resolved):
        raise HTTPException(status_code=400, detail="Peer URL resolves to a forbidden address")


async def _fetch_peer_chain_export(peer_url: str) -> dict[str, Any]:
    """GET ``{peer_url}/rpc/export-chain`` and return the parsed payload."""
    import requests

    # requests re-resolves the hostname at connect time, so DNS could in
    # principle answer differently than the check above (TOCTOU). Accepted
    # residual risk: the route requires an admin signature plus X-API-Key.
    # Redirects stay off so a peer cannot bounce the request at an
    # internal target after the URL check above.
    # export-chain is peer-key authenticated (#1506): send this node's own
    # RPC key so the peer can accept it via its PEERS list / issued keys.
    export_headers = {}
    local_rpc_key = os.getenv("BLOCKCHAIN_RPC_API_KEY", "")
    if local_rpc_key:
        export_headers["X-API-Key"] = local_rpc_key
    response = await asyncio.to_thread(
        requests.get,
        f"{peer_url}/rpc/export-chain",
        timeout=30,
        allow_redirects=False,
        headers=export_headers or None,
    )
    if response.status_code != 200:
        raise HTTPException(status_code=400, detail=f"Failed to fetch peer chain: {response.status_code}")
    try:
        return cast(dict[str, Any], response.json())
    except ValueError:
        # #3920: peer_url is admin-supplied but the 5xx-detail pin bars
        # inline f-strings — build the message, then raise with a name.
        invalid_json_detail = f"Peer {peer_url} returned invalid JSON"
        raise HTTPException(status_code=502, detail=invalid_json_detail) from None


@rate_limit(rate=50, per=60)
async def force_sync(request: Request, peer_data: dict[str, Any]) -> dict[str, Any]:
    """Force blockchain reorganization to sync with specified peer.

    Trust boundary: the admin-chosen peer's export is applied without
    verification beyond structural checks — including its
    ``chain_parameters``/``parameter_history`` sections, which set the
    authority gates. That is inherent to force-sync (the peer could already
    supply arbitrary balances), but it means authority parameters can now be
    set by whoever the operator picks as the sync source.
    """
    try:
        require_admin_signature(peer_data, peer_data.get("admin_address"), peer_data.get("admin_signature"))
        peer_url = peer_data.get("peer_url")
        target_height = peer_data.get("target_height")
        await _validate_force_sync_peer_url(peer_url)
        peer_chain_data = await _fetch_peer_chain_export(cast(str, peer_url))
        export_data = peer_chain_data.get("export_data") if isinstance(peer_chain_data, dict) else None
        if not isinstance(export_data, dict) or not isinstance(export_data.get("blocks"), list):
            malformed_detail = f"Peer {peer_url} returned a malformed chain export"
            raise HTTPException(status_code=502, detail=malformed_detail)
        peer_blocks = export_data["blocks"]
        if target_height and len(peer_blocks) < target_height:
            raise HTTPException(
                status_code=400, detail=f"Peer only has {len(peer_blocks)} blocks, cannot sync to height {target_height}"
            )
        # force_sync already verified admin auth above; call the import
        # directly rather than re-authing the (unsigned) peer payload.
        # The import is destructive, so it takes the same serializer
        # import_chain holds: the per-process lock plus the cross-worker
        # advisory on the target chain (AUDIT-BN-FORCE-SYNC-NO-IMPORT-SERIALIZER-1).
        async with _import_lock:
            _import_advisory = None
            try:
                _import_advisory = import_advisory_acquire(_resolve_import_chain_id(export_data))
                import_result = _import_chain_data(export_data)
            finally:
                import_advisory_release(_import_advisory)
        return {
            "success": True,
            "synced_from": peer_url,
            "synced_blocks": import_result["imported_blocks"],
            "target_height": target_height or import_result["imported_blocks"],
            "message": f"Successfully synced with peer {peer_url}",
        }
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Error forcing sync: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=200, per=60)
def get_sync_config(request: Request) -> dict[str, Any]:
    """Get sync optimization configuration (v0.6.2)"""
    return {
        "sync_parallel_enabled": settings.sync_parallel_enabled,
        "sync_parallel_max_peers": settings.sync_parallel_max_peers,
        "sync_parallel_timeout": settings.sync_parallel_timeout,
        "sync_delta_enabled": settings.sync_delta_enabled,
        "sync_delta_threshold": settings.sync_delta_threshold,
        "sync_delta_max_blocks": settings.sync_delta_max_blocks,
        "gossip_priority_enabled": settings.gossip_priority_enabled,
        "gossip_protocol_version": settings.gossip_protocol_version,
        "gossip_backward_compat": settings.gossip_backward_compat,
        "gossip_message_batch_size": settings.gossip_message_batch_size,
    }
