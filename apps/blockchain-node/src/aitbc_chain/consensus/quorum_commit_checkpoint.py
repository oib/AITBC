"""Durable local checkpoint of a pending quorum commit envelope (#4999).

After consensus gates succeed with quorum evidence but before the block
is durable, the proposer owns exactly one signed envelope whose commit
may still need a retry. This helper persists that envelope atomically —
outside ``chain.db`` — so a restart recovers the same hash instead of
minting a rival. It validates envelope *shape* only; consensus rules,
hash interpretation, and signature verification belong to the caller.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, TypeGuard

from ..atomic_file import atomic_write_text

_VERSION = 1


class QuorumCheckpointError(RuntimeError):
    pass


def _is_true_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_envelope(envelope: Any, chain_id: str) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise QuorumCheckpointError("envelope must be a mapping")
    if envelope.get("chain_id") != chain_id:
        raise QuorumCheckpointError("envelope chain_id does not match this checkpoint")
    height = envelope.get("height")
    if not _is_true_int(height) or height < 0:
        raise QuorumCheckpointError("envelope height must be a nonnegative integer")
    for field in ("hash", "parent_hash", "timestamp", "proposer", "signature", "block_metadata"):
        if not isinstance(envelope.get(field), str) or not envelope[field]:
            raise QuorumCheckpointError(f"envelope {field} must be a nonempty string")
    round_value = envelope.get("round")
    if not _is_true_int(round_value) or round_value < 0:
        raise QuorumCheckpointError("envelope round must be a nonnegative integer")
    _validate_envelope_transactions(envelope)
    return envelope


def _decode_document(text: str) -> dict[str, Any]:
    def _reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON constant {value!r} not allowed in checkpoint")

    try:
        document = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError) as exc:
        raise QuorumCheckpointError(f"checkpoint decode failed: {exc}") from exc
    if not isinstance(document, dict) or set(document) != {"version", "pending"}:
        raise QuorumCheckpointError("checkpoint document schema mismatch")
    if type(document["version"]) is not int or document["version"] != _VERSION:
        raise QuorumCheckpointError("checkpoint version missing or unsupported")
    return document


def _validate_envelope_transactions(envelope: dict[str, Any]) -> None:
    transactions = envelope.get("transactions")
    if not isinstance(transactions, list):
        raise QuorumCheckpointError("envelope transactions must be a list")
    for tx in transactions:
        if not isinstance(tx, dict) or not isinstance(tx.get("tx_hash"), str) or not tx["tx_hash"]:
            raise QuorumCheckpointError("envelope transaction missing nonempty tx_hash")
    tx_count = envelope.get("tx_count")
    if not _is_true_int(tx_count) or tx_count != len(transactions):
        raise QuorumCheckpointError("envelope tx_count must be an integer equal to len(transactions)")


class QuorumCommitCheckpoint:
    """One pending quorum-commit envelope per chain, durably checkpointed."""

    def __init__(self, path: Path, chain_id: str) -> None:
        self.path = Path(path)
        self.chain_id = chain_id
        self._pending: dict[str, Any] | None = None
        # Armed with the in-memory pending when a save is owed to disk; a
        # write failure leaves it set so the recovery path repairs
        # durability BEFORE any block write rides on the envelope.
        self._needs_save = False

    def load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if self._pending is not None:
                # A missing record must not drop an already-loaded lock.
                raise QuorumCheckpointError("checkpoint record missing but a pending envelope is held in memory") from None
            return
        except (OSError, UnicodeError) as exc:
            raise QuorumCheckpointError(f"checkpoint read failed: {exc}") from exc

        document = _decode_document(text)
        pending = document["pending"]
        if pending is None:
            if self._pending is not None:
                raise QuorumCheckpointError(
                    "checkpoint record holds no pending envelope but a pending envelope is held in memory"
                )
            return
        # Validation failures raise before touching live memory.
        validated = _validate_envelope(copy.deepcopy(pending), self.chain_id)
        if self._pending is not None and validated != self._pending:
            raise QuorumCheckpointError("checkpoint record carries a different pending envelope than the one held in memory")
        self._pending = validated
        self._needs_save = False

    def pending(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._pending)

    def holds(self, height: int, block_hash: str) -> bool:
        """Cheap exact-match probe — no copy, for hot comparison paths."""
        return self._pending is not None and self._pending["height"] == height and self._pending["hash"] == block_hash

    def blocks_rival(self, height: int, block_hash: str) -> bool:
        return self._pending is not None and self._pending["height"] == height and self._pending["hash"] != block_hash

    def save(self, envelope: dict[str, Any]) -> None:
        candidate = _validate_envelope(copy.deepcopy(envelope), self.chain_id)
        if self._pending is not None and self._pending != candidate:
            raise QuorumCheckpointError(
                "refusing to replace a different pending envelope "
                f"(held height {self._pending['height']} hash {self._pending['hash']})"
            )
        # Set in memory BEFORE writing: a disk failure must still leave the
        # in-process refusal against rival work, and an identical save retry
        # restores durability.
        self._pending = candidate
        self._needs_save = True
        self.ensure_durable()

    def ensure_durable(self) -> None:
        """Repair durability for a pending envelope whose write is owed.

        No-op on a healthy checkpoint — an uninterrupted turn never repeats
        the fsync. A failed write raises again, leaving ``_needs_save`` set:
        the caller must not let any block write ride on the envelope until
        the checkpoint record is durable.
        """
        if self._pending is not None and self._needs_save:
            self._write(self._pending)
            self._needs_save = False

    def clear(self, *, height: int, block_hash: str) -> None:
        if self._pending is None:
            return
        if self._pending["height"] != height or self._pending["hash"] != block_hash:
            raise QuorumCheckpointError(
                "refusing to clear checkpoint for a different height/hash: "
                f"held height {self._pending['height']} hash {self._pending['hash']}"
            )
        self._write(None)
        # Memory clears only after the null record is durable.
        self._pending = None
        self._needs_save = False

    def _write(self, envelope: dict[str, Any] | None) -> None:
        try:
            atomic_write_text(
                self.path,
                json.dumps({"version": _VERSION, "pending": envelope}, allow_nan=False),
                fsync=True,
            )
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError) as exc:
            raise QuorumCheckpointError(f"checkpoint write failed: {exc}") from exc
