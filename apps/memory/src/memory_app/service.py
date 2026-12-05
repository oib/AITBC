"""Memory service business logic.

In-memory storage only. Persistence, distributed replication, and key
management are upgrade paths for future releases.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from aitbc.agent_memory.models import (
    ContentAddressedBlob,
    ReplicationProof,
    ReplicationStatus,
)
from aitbc.aitbc_logging import get_logger

from .config import settings

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

logger = get_logger(__name__)


class BlobTooLargeError(ValueError):
    """Raised when a blob exceeds the configured per-blob byte cap."""


class StoreFullError(RuntimeError):
    """Raised when the store is full and nothing can be evicted."""


class BlobPermissionError(PermissionError):
    """Raised when the caller is not an owner of the requested blob."""


# AUDIT-MM-TAGS-HEAP-AMPLIFICATION-BYPASSES-BYTE-CAP-1 (#4079): the
# metadata cap measures the *serialized* tags, but the store keeps the
# parsed objects — ~16k empty lists fit in 64 KiB of JSON yet hold ~10x
# their accounted size, so the blob-count cap could pin gigabytes while
# ``_total_bytes`` stayed under MEMORY_MAX_TOTAL_BYTES. The parsed shape
# is now bounded (depth + node count) and every node is charged a heap
# overhead on top of the serialized length, so ``accounted_bytes``
# tracks real memory and the byte cap binds again.
_TAG_MAX_DEPTH = 16
_TAG_MAX_NODES = 8192
_TAG_NODE_OVERHEAD_BYTES = 64


def _tags_accounted_bytes(tags: dict[str, Any]) -> int:
    """Serialized size plus a per-node heap charge for parsed tags (#4079).

    Raises ValueError when the structure exceeds the depth or node-count
    bound — the API maps that to 400 like every other bad payload.
    """
    nodes = 0

    def walk(node: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > _TAG_MAX_DEPTH:
            raise ValueError(f"tags nesting exceeds the {_TAG_MAX_DEPTH}-level cap")
        if nodes > _TAG_MAX_NODES:
            raise ValueError(f"tags exceed the {_TAG_MAX_NODES}-node cap")
        if isinstance(node, dict):
            for key, value in node.items():
                walk(key, depth)
                walk(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, depth + 1)

    walk(tags, 0)
    return len(json.dumps(tags, default=str).encode()) + nodes * _TAG_NODE_OVERHEAD_BYTES


def _derive_fernet_key(master_key: str, salt: bytes) -> bytes:
    """Derive a Fernet-compatible key from the configured master key.

    Uses PBKDF2-HMAC-SHA256 with the provided salt instead of a raw SHA-256 digest,
    which closes the unsalted-KDF finding while remaining Fernet-compatible.

    The salt is generated per store instance. Because this service is in-memory
    only, a per-process salt is acceptable; persistence would require storing the
    salt alongside each encrypted blob.
    """
    digest = hashlib.pbkdf2_hmac("sha256", master_key.encode("utf-8"), salt, 100_000, dklen=32)
    return base64.urlsafe_b64encode(digest)


def _compute_content_address(data: bytes) -> str:
    """Return the canonical SHA-256 content address for ``data``."""
    return f"cid:{hashlib.sha256(data).hexdigest()}"


class MemoryStore:
    """In-memory content-addressed blob store with encryption-at-rest hooks."""

    _fernet: Fernet | None

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._total_bytes = 0
        self._master_key: str | None = settings.memory_master_key
        # Per-instance salt. For an in-memory service this is fine; persisted storage
        # would require storing the salt with each encrypted blob.
        self._salt: bytes = secrets.token_bytes(16)
        self._fernet = None
        if self._master_key:
            try:
                from cryptography.fernet import Fernet

                self._fernet = Fernet(_derive_fernet_key(self._master_key, self._salt))
            except (ImportError, ValueError, TypeError, AttributeError) as e:
                # AUDIT-MM-ENCRYPTION-AT-REST-FAILS-OPEN-1 (#4086): a
                # configured-but-unusable master key used to degrade to
                # plaintext with one warning — blobs then sat unencrypted
                # while /store kept answering 201. Fail closed instead:
                # the store refuses to construct, so the service cannot
                # start serving plaintext under a key the operator
                # believes is protecting data.
                raise RuntimeError(f"MEMORY_MASTER_KEY is set but Fernet initialization failed: {e}") from e
            logger.info("Memory service: encryption-at-rest enabled")
        else:
            logger.warning("Memory service: MEMORY_MASTER_KEY is not set; blobs are stored as plaintext")

    def _expires_at(self, base: datetime) -> datetime | None:
        """TTL expiry measured from ``base`` (#4085: extend-on-write —
        first store and every re-store/admission pass their own ``now``)."""
        ttl = settings.memory_blob_ttl_seconds
        if ttl <= 0:
            return None
        return base + timedelta(seconds=ttl)

    def _is_expired(self, record: dict[str, Any], now: datetime) -> bool:
        expires_at = record.get("expires_at")
        return expires_at is not None and now >= expires_at

    def _drop(self, content_address: str) -> None:
        """Remove a record and decrement the byte accounting."""
        record = self._store.pop(content_address)
        # accounted_bytes covers data + owner/tags metadata (#2910); records
        # written before it existed fall back to the data size.
        self._total_bytes -= record.get("accounted_bytes", record["size"])

    def _evict_expired(self, now: datetime) -> int:
        """Drop all TTL-expired records; returns the number evicted."""
        expired = [cid for cid, rec in self._store.items() if self._is_expired(rec, now)]
        for cid in expired:
            self._drop(cid)
        return len(expired)

    def _evict_lru(self, owner: str | None = None) -> str | None:
        """Evict the least-recently-used record; returns its cid or None.

        #2911: with *owner* given, only records that owner belongs to are
        candidates — a tenant must never evict another tenant's live blob
        to make room for its own write (cross-tenant data destruction).
        """
        candidates = self._store
        if owner is not None:
            candidates = {cid: rec for cid, rec in self._store.items() if owner in rec.get("owners", ())}
            if not candidates:
                return None
        victim = min(candidates, key=lambda cid: candidates[cid].get("last_accessed") or candidates[cid]["created_at"])
        if owner is None:
            self._drop(victim)
        else:
            # #4077: eviction removes the caller's claim, not the record —
            # co-owners keep their access.
            self._remove_owner(victim, owner)
        return victim

    def _remove_owner(self, content_address: str, owner: str) -> None:
        """Drop one owner's claim on a record; free it when the set empties.

        AUDIT-MM-CO-OWNER-DELETE-AND-EVICTION-DESTROY-FOR-ALL-1 (#4077):
        ``delete_blob`` and LRU eviction used to ``_drop`` the whole record,
        so any co-owner (reachable by anyone who can send the same bytes —
        the idempotent store adds every requesting owner) could destroy the
        blob for every tenant. Each owner's accounted share is its UTF-8
        length — the same figure ``_add_owner`` and the initial metadata
        accounting charged — so removing a non-final owner refunds exactly
        that share; removing the last owner drops the record outright.
        """
        record = self._store[content_address]
        if owner not in record["owners"]:
            return
        record["owners"].discard(owner)
        if not record["owners"]:
            self._drop(content_address)
            return
        share = len(owner.encode("utf-8", "replace"))
        record["accounted_bytes"] -= share
        self._total_bytes -= share

    @staticmethod
    def _owner_cap(bound: int, share: float) -> int:
        """Per-owner bound for #4080: ``bound`` scaled by ``share``.

        Shares outside (0, 1] are treated as 1.0 — a misconfigured env
        disables the per-owner bound rather than bricking the service.
        """
        if not 0.0 < share <= 1.0:
            share = 1.0
        return max(1, int(bound * share))

    def _owner_usage(self, owner: str) -> tuple[int, int]:
        """(accounted bytes, blob count) charged to *owner* (#4080).

        A record counts its full ``accounted_bytes`` against every owner
        in its owner set — co-ownership never hides usage from the quota.
        """
        nbytes = 0
        blobs = 0
        for record in self._store.values():
            if owner in record.get("owners", ()):
                blobs += 1
                nbytes += record.get("accounted_bytes", record["size"])
        return nbytes, blobs

    def _check_owner_quota(self, incoming_bytes: int, owner: str, max_blobs: int, max_bytes: int) -> None:
        """Refuse *owner*'s write when it would take the tenant past quota (#4080).

        Hard bound, checked before the global bound in ``_make_room``:
        the incoming write adds one blob to the owner's set, so the blob
        bound is checked as ``used + 1``. Unlike the global bound there
        is no self-eviction — a tenant at quota must delete explicitly;
        its data is never silently LRU-dropped to admit a write it cannot
        afford. StoreFullError names the quota so the 507 is diagnosable.

        A share of 1.0 (or anything outside (0, 1]) disables that
        dimension — the per-owner bound then equals the global bound,
        which the global eviction path already handles.
        """
        used_bytes, used_blobs = self._owner_usage(owner)
        blob_share = settings.memory_owner_max_blob_share
        if 0.0 < blob_share < 1.0 and used_blobs + 1 > self._owner_cap(max_blobs, blob_share):
            raise StoreFullError(
                f"owner quota exceeded for {owner!r} ({used_blobs + 1}/{self._owner_cap(max_blobs, blob_share)} blobs)"
            )
        byte_share = settings.memory_owner_max_byte_share
        if 0.0 < byte_share < 1.0 and used_bytes + incoming_bytes > self._owner_cap(max_bytes, byte_share):
            raise StoreFullError(
                f"owner quota exceeded for {owner!r} "
                f"({used_bytes + incoming_bytes}/{self._owner_cap(max_bytes, byte_share)} bytes)"
            )

    def _make_room(self, incoming_bytes: int, owner: str | None = None) -> None:
        """Ensure capacity for one more blob: TTL sweep, then LRU eviction.

        MEMORY-RESIDUAL-1 (#1682): previously a full store raised
        StoreFullError on every write until restart — a self-inflicted DoS.
        Now expired entries are dropped first and the least-recently-used
        live entry is evicted until there is room under BOTH bounds — the
        entry count (MEMORY_MAX_BLOBS) and the total logical bytes
        (MEMORY_MAX_TOTAL_BYTES, #2177). StoreFullError remains only for a
        single blob that can never fit or a degenerate <= 0 configuration.
        """
        now = datetime.now(UTC)
        self._evict_expired(now)
        max_blobs = settings.memory_max_blobs
        max_bytes = settings.memory_max_total_bytes
        if incoming_bytes > max_bytes:
            raise StoreFullError(f"blob of {incoming_bytes} bytes exceeds the {max_bytes}-byte store cap")
        # #4080: the per-owner quota binds before the global bound — one
        # tenant's fill refuses that tenant (507 naming the quota), never
        # the others.
        if owner is not None:
            self._check_owner_quota(incoming_bytes, owner, max_blobs, max_bytes)
        while self._store and (len(self._store) >= max_blobs or self._total_bytes + incoming_bytes > max_bytes):
            # #2911: evict only the caller's own namespace; when it has
            # nothing evictable the write fails rather than destroying a
            # victim tenant's blob.
            if self._evict_lru(owner) is None:
                break
        if len(self._store) >= max_blobs or self._total_bytes + incoming_bytes > max_bytes:
            raise StoreFullError(
                f"memory store is full ({len(self._store)}/{max_blobs} blobs, {self._total_bytes}/{max_bytes} bytes)"
            )

    def _add_owner(self, record: dict[str, Any], owner: str, now: datetime) -> None:
        """Record ``owner`` on an existing blob's owner set, bounded (#3860).

        The owner set was previously unbounded and excluded from
        accounted_bytes, so repeated idempotent stores under distinct
        owners grew heap forever. Two bounds now apply: at most
        ``memory_max_blob_owners`` owners per blob, and each admitted
        owner's bytes count toward ``accounted_bytes`` /
        ``_total_bytes`` so MEMORY_MAX_TOTAL_BYTES still binds. A new
        owner past either bound is refused with StoreFullError — the
        blob itself is untouched and already-stored owners keep access.
        """
        owners = record["owners"]
        if owner in owners:
            record["last_accessed"] = now
            return
        # A non-positive configured cap still admits the original owner
        # (record creation bypasses this path) but refuses all sharing.
        max_owners = max(1, settings.memory_max_blob_owners)
        if len(owners) >= max_owners:
            raise StoreFullError(f"blob owner limit ({max_owners}) reached for {record['content_address']}")
        owner_bytes = len(owner.encode("utf-8", "replace"))
        if self._total_bytes + owner_bytes > settings.memory_max_total_bytes:
            raise StoreFullError(
                f"admitting owner for {record['content_address']} would exceed the "
                f"{settings.memory_max_total_bytes}-byte store cap"
            )
        # #4080: the claim charges the record's full accounted_bytes
        # against the new owner's quota — refuse that tenant alone.
        self._check_owner_quota(record["accounted_bytes"], owner, settings.memory_max_blobs, settings.memory_max_total_bytes)
        owners.add(owner)
        record["accounted_bytes"] += owner_bytes
        record["last_accessed"] = now
        self._total_bytes += owner_bytes

    def store_blob(self, owner: str, data: bytes, tags: dict[str, Any] | None = None) -> ContentAddressedBlob:
        """Store a blob and return its content-addressed descriptor.

        Content addressing makes the store idempotent: re-storing identical
        bytes returns the committed record unchanged rather than clobbering
        the original owner/tags/created_at (#1427). The requesting owner is
        still recorded in the blob's owner set so every tenant that
        contributed the content may retrieve it (#1682).
        """
        if len(data) > settings.memory_max_blob_bytes:
            raise BlobTooLargeError(f"blob of {len(data)} bytes exceeds the {settings.memory_max_blob_bytes}-byte cap")
        content_address = _compute_content_address(data)
        now = datetime.now(UTC)
        existing = self._store.get(content_address)
        if existing is not None:
            if self._is_expired(existing, now):
                # TTL-expired records behave as absent: re-store fresh.
                self._drop(content_address)
            else:
                # #4085: TTL contract is extend-on-write — every successful
                # store (first write or re-store/co-owner admission) renews
                # expires_at from that write, so a tenant admitted late in
                # the window is not surprised by the first storer's clock.
                # created_at still marks the first commit.
                existing["expires_at"] = self._expires_at(now)
                self._add_owner(existing, owner, now)
                return ContentAddressedBlob(
                    content_address=existing["content_address"],
                    # #2911: answer the caller's identity, not the first
                    # storer's — blob.owner is tenant metadata and must not
                    # disclose who contributed the content first.
                    owner=owner,
                    size=existing["size"],
                    # #4081: tags/created_at are first-storer metadata too —
                    # the response answers the caller's own submission and
                    # admission time, never the committed record's.
                    tags=tags or {},
                    created_at=now,
                    expires_at=existing["expires_at"],
                )
        # #2910: owner + serialized tags are heap-resident too — count them
        # toward the store's byte bound or ~40MB of metadata hangs off a
        # 1-byte blob. #4079: tags are accounted at parsed-structure size
        # (serialized length + per-node heap charge), not JSON text length.
        meta_bytes = len(owner.encode("utf-8", "replace")) + _tags_accounted_bytes(tags or {})
        accounted_bytes = len(data) + meta_bytes
        self._make_room(accounted_bytes, owner)
        stored_data = data
        encrypted = self._fernet is not None
        if self._fernet:
            stored_data = self._fernet.encrypt(data)
        created_at = now
        expires_at = self._expires_at(created_at)
        self._store[content_address] = {
            "content_address": content_address,
            "owner": owner,
            "owners": {owner},
            "size": len(data),
            "accounted_bytes": accounted_bytes,
            "stored_data": stored_data,
            "encrypted": encrypted,
            "tags": tags or {},
            "created_at": created_at,
            "last_accessed": now,
            "expires_at": expires_at,
        }
        self._total_bytes += accounted_bytes
        return ContentAddressedBlob(
            content_address=content_address,
            owner=owner,
            size=len(data),
            tags=tags or {},
            created_at=created_at,
            expires_at=expires_at,
        )

    def _get_record(self, content_address: str, owner: str | None) -> dict[str, Any]:
        """Fetch a live record, enforcing TTL and ownership (#1682).

        ``owner`` is required: /retrieve used to ignore it entirely, so any
        caller who learned a cid could read the blob. Raises KeyError for
        missing/expired blobs and BlobPermissionError for non-owners.
        """
        record = self._store.get(content_address)
        if not record:
            raise KeyError(f"Blob not found: {content_address}")
        now = datetime.now(UTC)
        if self._is_expired(record, now):
            self._drop(content_address)
            raise KeyError(f"Blob not found: {content_address}")
        if owner is not None and owner not in record["owners"]:
            raise BlobPermissionError(f"caller is not an owner of {content_address}")
        record["last_accessed"] = now
        return record

    def retrieve_blob(self, content_address: str, owner: str | None = None) -> tuple[bytes, ContentAddressedBlob]:
        """Retrieve the original bytes and descriptor for a stored blob."""
        try:
            record = self._get_record(content_address, owner)
        except BlobPermissionError:
            # #4081: a non-owner must not distinguish "exists but not
            # yours" (403) from "never existed" (404) — answer exactly
            # like a miss. delete_blob keeps its 403: it is an explicit
            # owner-scoped mutation, not a read oracle.
            raise KeyError(f"Blob not found: {content_address}") from None
        data = record["stored_data"]
        if record["encrypted"] and self._fernet:
            data = self._fernet.decrypt(data)
        blob = ContentAddressedBlob(
            content_address=record["content_address"],
            # #2911: the caller's identity, not the first storer's.
            owner=owner or record["owner"],
            size=record["size"],
            tags=record["tags"],
            created_at=record["created_at"],
            expires_at=record.get("expires_at"),
        )
        return data, blob

    def delete_blob(self, content_address: str, owner: str) -> None:
        """Remove the caller's ownership of a blob (#1682, #4077).

        Only an owner may remove their claim, and removing it drops just
        that owner — co-owners keep the record; the blob is freed only
        when the last owner leaves.
        """
        self._get_record(content_address, owner)
        self._remove_owner(content_address, owner)

    def health(self) -> dict[str, Any]:
        """Return a simple health/status payload."""
        return {
            "status": "healthy",
            "stored_blobs": len(self._store),
            "stored_bytes": self._total_bytes,
            "encrypted_at_rest": self._fernet is not None,
        }

    def replicate(self, content_address: str, node_id: str) -> ReplicationProof:
        """Return a replication proof hook for a storage node."""
        record = self._store.get(content_address)
        status = ReplicationStatus.VALID if record else ReplicationStatus.INVALID
        return ReplicationProof(
            proof_id=f"proof-{hashlib.sha256(f'{content_address}:{node_id}'.encode()).hexdigest()[:12]}",
            content_address=content_address,
            node_id=node_id,
            status=status,
        )
