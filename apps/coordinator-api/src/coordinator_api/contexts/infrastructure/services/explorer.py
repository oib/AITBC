from __future__ import annotations

import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TypedDict

from fastapi import HTTPException

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError, NetworkError
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.network import AITBCHTTPClient

from ....config import settings
from ....schemas import (
    AddressListResponse,
    AddressSummary,
    BlockListResponse,
    BlockSummary,
    JobState,
    ReceiptListResponse,
    ReceiptSummary,
    TransactionListResponse,
    TransactionSummary,
)
from ..domain import Job, JobReceipt

logger = get_logger(__name__)

# #3879 (MEM-EXPLORER-RECEIPTS-1): GET /v1/explorer/receipts is
# unauthenticated and returns up to 200 rows per request, so the served
# payload is projected to a fixed public subset. Everything else in the
# stored ``JobReceipt.payload`` — signatures, attestations, ``zk_proof``
# (potentially megabytes), billing internals and any future key — stays on
# the owner-gated route (/v1/jobs/{job_id}/receipts), which returns the
# full payload. ``metadata`` is reduced to ``metrics``: the billing/units
# data receipts exist to prove (job_payload/job_constraints/result were
# already stripped for #2675).
_RECEIPT_PUBLIC_PAYLOAD_KEYS = frozenset(
    {
        "version",
        "receipt_id",
        "job_id",
        "provider",
        "client",
        "status",
        "units",
        "unit_type",
        "unit_price",
        "price",
        "completed_at",
        "started_at",
        "zk_status",
        "metadata",
    }
)


def _public_receipt_payload(payload: dict) -> dict:
    """Receipt payload projected to the public-safe field set.

    Returns a new dict — the stored ``JobReceipt.payload`` must not be
    mutated (SQLModel would dirty-track it).
    """
    public = {key: value for key, value in payload.items() if key in _RECEIPT_PUBLIC_PAYLOAD_KEYS}
    metadata = public.get("metadata")
    if isinstance(metadata, dict):
        metrics = metadata.get("metrics")
        if metrics is not None:
            public["metadata"] = {"metrics": metrics}
        else:
            del public["metadata"]
    return public


# Expected failure surface for the explorer read paths: filesystem/JSON,
# data-shape, runtime, sqlite3 chain.db errors, SQLAlchemy session errors
# (the list_blocks fallback queries the DB) and the aitbc error hierarchy
# (AITBCHTTPClient re-raises RateLimitError / CircuitBreakerOpenError
# unwrapped). BaseExceptions still propagate.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    RuntimeError,
    sqlite3.Error,
    SQLAlchemyError,
    AITBCError,
)

# chain.db is owned by aitbc_chain.database, whose connections get busy_timeout=60000.
# These read paths used sqlite's 5 s default and opened the store read-write; match the
# lock-wait budget and pin the connections read-only at the SQL layer.
_CHAIN_DB_TIMEOUT_SECS = 30


def _connect_chain_db(chain_db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(chain_db_path), timeout=_CHAIN_DB_TIMEOUT_SECS)
    conn.execute("PRAGMA query_only=ON")
    return conn


_STATUS_LABELS = {
    JobState.queued: "Queued",
    JobState.running: "Running",
    JobState.completed: "Succeeded",
    JobState.failed: "Failed",
    JobState.canceled: "Canceled",
    JobState.expired: "Expired",
}
_DEFAULT_HEIGHT_BASE = 100000


class _AddrEntry(TypedDict):
    address: str
    balance: Decimal
    tx_count: int
    last_active: datetime
    recent_transactions: deque[str]
    earned: Decimal
    spent: Decimal


def _new_addr_entry() -> _AddrEntry:
    return _AddrEntry(
        address="",
        balance=Decimal("0"),
        tx_count=0,
        last_active=datetime.min,
        recent_transactions=deque(maxlen=5),
        earned=Decimal("0"),
        spent=Decimal("0"),
    )


def _ensure_naive_dt(val: object) -> datetime:
    if isinstance(val, datetime):
        return val.replace(tzinfo=None)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt.replace(tzinfo=None)
        except ValueError:
            return datetime.min
    return datetime.min


def _touch_address(
    address_map: dict[str, _AddrEntry],
    address: str | None,
    tx_id: str,
    when: object,
    earned: Decimal = Decimal("0"),
    spent: Decimal = Decimal("0"),
) -> None:
    if not address:
        return
    entry = address_map[address]
    entry["address"] = address
    entry["tx_count"] = entry["tx_count"] + 1
    when_dt = _ensure_naive_dt(when)
    if when_dt > _ensure_naive_dt(entry["last_active"]):
        entry["last_active"] = when_dt
    entry["earned"] = entry["earned"] + earned
    entry["spent"] = entry["spent"] + spent
    entry["balance"] = entry["earned"] - entry["spent"]
    recent: deque[str] = entry["recent_transactions"]
    recent.appendleft(tx_id)


def _job_price(job: Job) -> Decimal:
    price = Decimal("0")
    if job.receipt and isinstance(job.receipt, dict):
        receipt_price = job.receipt.get("price")
        if receipt_price is not None:
            try:
                # str() first: Decimal(0.1) captures the binary error, Decimal("0.1") does not.
                price = Decimal(str(receipt_price))
            except (TypeError, ValueError, InvalidOperation):
                pass
    return price


class ExplorerService:
    """Derives explorer-friendly summaries from coordinator data."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def list_blocks(self, *, limit: int = 20, offset: int = 0) -> BlockListResponse:
        rpc_base = settings.blockchain_rpc_url.rstrip("/")
        try:
            client = AITBCHTTPClient(timeout=10.0)
            head = client.get(f"{rpc_base}/rpc/head")
            height = head.get("height", 0)
            start = max(0, height - offset - limit + 1)
            end = height - offset
            if start > end:
                return BlockListResponse(items=[], next_offset=None)
            rpc_data = client.get(f"{rpc_base}/rpc/blocks-range", params={"start": start, "end": end})
            raw_blocks = rpc_data.get("blocks", [])
            raw_blocks = list(reversed(raw_blocks))
            items: list[BlockSummary] = []
            for block in raw_blocks:
                ts = block.get("timestamp")
                if isinstance(ts, str):
                    ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                items.append(
                    BlockSummary(
                        height=block["height"],
                        hash=block["hash"],
                        timestamp=ts,
                        txCount=block.get("tx_count", 0),
                        proposer=block.get("proposer", "—"),
                    )
                )
            next_offset = offset + len(items) if len(items) == limit else None
            return BlockListResponse(items=items, next_offset=next_offset)
        except _OPS_ERRORS as e:
            # #2716: never fabricate blocks from job rows — an RPC outage is
            # an honest 502, not invented heights/hashes for anonymous callers.
            logger.warning("Failed to fetch blocks from RPC: %s", e)
            raise HTTPException(status_code=502, detail="blockchain RPC unavailable") from e

    def list_transactions(self, *, limit: int = 50, offset: int = 0) -> TransactionListResponse:
        statement = select(Job).order_by(Job.requested_at.desc()).offset(offset).limit(limit)  # type: ignore[attr-defined]
        jobs = self.session.execute(statement).scalars().all()
        items: list[TransactionSummary] = []
        for index, job in enumerate(jobs):
            height = _DEFAULT_HEIGHT_BASE + offset + index
            state_val = job.state.value if hasattr(job.state, "value") else job.state
            status_label = _STATUS_LABELS.get(job.state) or state_val.title()
            value_str = "0"
            if job.receipt and isinstance(job.receipt, dict):
                price = job.receipt.get("price")
                if price is not None:
                    value_str = f"{price}"
            if value_str == "0":
                value = job.payload.get("value") if isinstance(job.payload, dict) else None
                if value is not None:
                    if isinstance(value, int | float):
                        value_str = f"{value}"
                    else:
                        value_str = str(value)
            items.append(
                TransactionSummary(
                    hash=job.id,
                    block=height,
                    from_address=job.client_ref or job.client_id,
                    to_address=job.assigned_miner_id,
                    value=value_str,
                    status=status_label,
                )
            )
        next_offset: int | None = offset + len(items) if len(items) == limit else None
        return TransactionListResponse(items=items, next_offset=next_offset)

    def list_addresses(self, *, limit: int = 50, offset: int = 0) -> AddressListResponse:
        statement = select(Job).order_by(Job.requested_at.desc())  # type: ignore[attr-defined]
        jobs = self.session.execute(statement.offset(offset).limit(limit)).scalars().all()

        address_map: dict[str, _AddrEntry] = defaultdict(_new_addr_entry)

        for job in jobs:
            price = _job_price(job)
            _touch_address(address_map, job.assigned_miner_id, job.id, job.requested_at, earned=price)
            _touch_address(address_map, job.client_ref or job.client_id, job.id, job.requested_at, spent=price)
        sorted_addresses = sorted(address_map.values(), key=lambda entry: entry["last_active"], reverse=True)
        sliced = sorted_addresses[offset : offset + limit]
        items = [
            AddressSummary(
                address=entry["address"],
                balance=f"{entry['balance']:.6f}",
                txCount=entry["tx_count"],
                lastActive=entry["last_active"],
                recentTransactions=list(entry["recent_transactions"]),
            )
            for entry in sliced
        ]
        next_offset: int | None = offset + len(sliced) if len(sliced) == limit else None
        return AddressListResponse(items=items, next_offset=next_offset)

    def list_receipts(self, *, job_id: str | None = None, limit: int = 50, offset: int = 0) -> ReceiptListResponse:
        statement = select(JobReceipt).order_by(JobReceipt.created_at.desc())  # type: ignore[attr-defined]
        if job_id:
            statement = statement.where(JobReceipt.job_id == job_id)
        rows = self.session.execute(statement.offset(offset).limit(limit)).scalars().all()
        items: list[ReceiptSummary] = []
        for row in rows:
            payload = row.payload or {}
            miner = payload.get("provider") or payload.get("miner") or payload.get("miner_id") or "unknown"
            coordinator = payload.get("client") or payload.get("coordinator") or payload.get("coordinator_id") or "unknown"
            status = payload.get("status") or payload.get("state") or "Unknown"
            job_id_from_payload = payload.get("job_id") or row.job_id
            items.append(
                ReceiptSummary(
                    receiptId=row.receipt_id,
                    miner=miner,
                    coordinator=coordinator,
                    issuedAt=row.created_at,
                    status=status,
                    payload=_public_receipt_payload(payload),
                    jobId=job_id_from_payload,
                )
            )
        resolved_job_id = job_id or "all"
        return ReceiptListResponse(jobId=resolved_job_id, items=items)

    def get_transaction(self, tx_hash: str) -> dict:
        """Get transaction details by hash from blockchain RPC"""
        rpc_base = settings.blockchain_rpc_url.rstrip("/")
        try:
            client = AITBCHTTPClient(timeout=10.0)
            try:
                tx_data = client.get(f"{rpc_base}/rpc/tx/{tx_hash}")
                return {
                    "hash": tx_data.get("tx_hash", tx_hash),
                    "from": tx_data.get("sender", "unknown"),
                    "to": tx_data.get("recipient", "unknown"),
                    "amount": tx_data.get("payload", {}).get("value", "0"),
                    "fee": "0",
                    "timestamp": tx_data.get("created_at"),
                    "block": tx_data.get("block_height", "pending"),
                    "status": "confirmed",
                    "raw": tx_data,
                }
            except NetworkError as e:
                if "404" in str(e) or "not found" in str(e).lower():
                    raise HTTPException(status_code=404, detail="transaction not found") from e
                raise HTTPException(status_code=502, detail="blockchain RPC unavailable") from e
        except HTTPException:
            raise
        except _OPS_ERRORS as e:
            logger.warning("Failed to fetch transaction from RPC tx_hash=%s error=%s", tx_hash, e)
            raise HTTPException(status_code=502, detail="blockchain RPC unavailable") from e

    def get_block_by_hash(self, block_hash: str) -> dict:
        """Get block details by hash from blockchain database"""
        try:
            # Try blockchain database first
            chain_db_path = Path(f"/var/lib/aitbc/data/{resolve_chain_id()}/chain.db")
            if not chain_db_path.exists():
                chain_db_path = Path("/var/lib/aitbc/data/chain.db")

            if chain_db_path.exists():
                with closing(_connect_chain_db(chain_db_path)) as conn:
                    cursor = conn.cursor()

                    # Search for block by hash (with or without 0x prefix)
                    clean_hash = block_hash.lower().replace("0x", "")
                    cursor.execute(
                        """
                        SELECT height, hash, proposer, timestamp, tx_count, state_root
                        FROM block
                        WHERE lower(replace(hash, '0x', '')) = ?
                    """,
                        (clean_hash,),
                    )

                    result = cursor.fetchone()

                if result:
                    height, hash, proposer, timestamp, tx_count, state_root = result
                    return {
                        "height": height,
                        "hash": hash,
                        "proposer": proposer,
                        "timestamp": timestamp,
                        "txCount": tx_count,
                        "stateRoot": state_root,
                    }

            raise HTTPException(status_code=404, detail="block not found")
        except HTTPException:
            raise
        except _OPS_ERRORS as e:
            logger.warning("Failed to fetch block by hash from database block_hash=%s error=%s", block_hash, e)
            raise HTTPException(status_code=503, detail="explorer store unavailable") from e

    def get_transaction_by_hash(self, tx_hash: str) -> dict:
        """Get transaction details by hash from blockchain database"""
        try:
            # Try blockchain database first
            chain_db_path = Path(f"/var/lib/aitbc/data/{resolve_chain_id()}/chain.db")
            if not chain_db_path.exists():
                chain_db_path = Path("/var/lib/aitbc/data/chain.db")

            if chain_db_path.exists():
                with closing(_connect_chain_db(chain_db_path)) as conn:
                    cursor = conn.cursor()

                    # Search for transaction by hash (with or without 0x prefix)
                    clean_hash = tx_hash.lower().replace("0x", "")
                    cursor.execute(
                        """
                        SELECT tx_hash, sender, recipient, payload, block_height, created_at, type, status
                        FROM "transaction"
                        WHERE lower(replace(tx_hash, '0x', '')) = ?
                    """,
                        (clean_hash,),
                    )

                    result = cursor.fetchone()

                if result:
                    tx_hash, sender, recipient, payload, block_height, created_at, tx_type, status = result
                    return {
                        "tx_hash": tx_hash,
                        "sender": sender,
                        "recipient": recipient,
                        "payload": payload,
                        "block_height": block_height,
                        "created_at": created_at,
                        "type": tx_type,
                        "status": status,
                    }

            raise HTTPException(status_code=404, detail="transaction not found")
        except HTTPException:
            raise
        except _OPS_ERRORS as e:
            logger.warning("Failed to fetch transaction by hash from database tx_hash=%s error=%s", tx_hash, e)
            raise HTTPException(status_code=503, detail="explorer store unavailable") from e
