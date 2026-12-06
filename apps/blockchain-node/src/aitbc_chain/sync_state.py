"""Full and delta state synchronization from peers."""

from __future__ import annotations

import base64
from typing import Any

from sqlalchemy import desc, func as sqlfunc
from sqlmodel import select

from aitbc.sync import StateDiff, apply_state_diff, decode_state_diff

from .aux_state import upsert_aux_rows
from .base_models import Account, Block, ChainParameter, _to_ait_address, record_chain_parameter_history
from .config import is_block_producer, settings
from .logger import get_logger
from .metrics import metrics_registry
from .state.state_root_utils import compute_state_root_full_rows
from .sync_base import SyncBase
from .sync_divergence import Divergence, report_divergence
from .sync_peer_http import PeerResponseTooLarge, get_json_bounded

logger = get_logger(__name__)


def _upsert_chain_parameters(
    session: Any,
    chain_id: str,
    parameters: list[dict[str, Any]],
    parameter_history: list[dict[str, Any]] | None = None,
    *,
    max_rows: int | None = None,
) -> int:
    """Upsert ``chain_parameter`` rows shipped by the peer's sync response.

    Chain parameters are consensus state (``governance_executors``,
    ``bond_slash_authority``) but live outside the account state root, so
    neither the snapshot nor the diff carries them implicitly. Without this
    the executor gate is enforced only on the node that served the execute
    call — a silent divergence.

    ``applied_height`` rides along on each row so height-scoped lookups keep
    working on the follower; ``parameter_history`` ships the full version
    list so a superseded value stays resolvable for replayed blocks.

    ``max_rows`` bounds each peer-controlled list BEFORE any row is applied
    (#1628) — the same ingest-side cap ``upsert_aux_rows`` applies to aux
    tables. A violation raises ``ValueError`` so the caller's session rolls
    back the whole sync transaction.
    """
    parameters = list(parameters or [])
    parameter_history = list(parameter_history or [])
    if max_rows is not None and (len(parameters) > max_rows or len(parameter_history) > max_rows):
        raise ValueError(
            f"chain_parameters payload exceeds cap {max_rows} rows/list "
            f"({len(parameters)} parameters, {len(parameter_history)} history); refusing sync"
        )
    applied = 0
    for p in parameters:
        name = p.get("parameter")
        if not name:
            continue
        height = p.get("applied_height")
        existing = session.exec(
            select(ChainParameter).where(
                ChainParameter.chain_id == chain_id,
                ChainParameter.parameter == name,
            )
        ).first()
        if existing:
            existing.value = str(p.get("value", ""))
            existing.proposal_id = p.get("proposal_id")
            if height is not None:
                existing.applied_height = int(height)
        else:
            session.add(
                ChainParameter(
                    chain_id=chain_id,
                    parameter=name,
                    value=str(p.get("value", "")),
                    proposal_id=p.get("proposal_id"),
                    applied_height=int(height) if height is not None else None,
                )
            )
        applied += 1
    for h in parameter_history:
        name = h.get("parameter")
        height = h.get("applied_height")
        if not name or height is None:
            continue
        record_chain_parameter_history(
            session, chain_id, str(name), str(h.get("value", "")), h.get("proposal_id"), int(height)
        )
    return applied


# #3873: peer-controlled address lists are looked up in chunks — one IN (...)
# of millions of addresses would exceed the bound-variable limit, and the
# whole point of the change is to hydrate only the rows the payload touches
# instead of the entire Account table into the session identity map.
_ACCOUNT_LOOKUP_CHUNK_SIZE = 500


def _fetch_accounts_by_address(
    session: Any,
    chain_id: str,
    addresses: list[str],
) -> dict[str, Account]:
    """Fetch only the Account rows for ``addresses``.

    Returns ``{_to_ait_address(acc.address): acc}`` — the same canonical
    keying the state-sync apply loops have always used, so
    ``apply_state_diff`` lookups behave exactly as with the old full-table
    map for every address the payload actually names.
    """
    account_map: dict[str, Account] = {}
    unique = list(dict.fromkeys(addresses))
    for i in range(0, len(unique), _ACCOUNT_LOOKUP_CHUNK_SIZE):
        chunk = unique[i : i + _ACCOUNT_LOOKUP_CHUNK_SIZE]
        rows = session.exec(
            select(Account).where(
                Account.chain_id == chain_id,
                Account.address.in_(chunk),  # type: ignore[attr-defined]
            )
        ).all()
        for acc in rows:
            account_map[_to_ait_address(acc.address)] = acc
    return account_map


class StateSyncMixin(SyncBase):
    """Pull account state snapshots and deltas from remote peers."""

    # Protocol base declares the attributes the concrete ChainSync sets.

    def _local_head(self, session: Any) -> tuple[int, str]:
        """Return (height, recorded state_root) of our highest local block."""
        head = session.exec(
            # Column-only: an unbounded entity select hydrated the whole block
            # table plus selectin transactions/receipts on every call.
            select(Block.height, Block.state_root)
            .where(Block.chain_id == self._chain_id)
            .order_by(desc(Block.height))  # type: ignore[arg-type]
            .limit(1)
        ).first()
        if head is None:
            return 0, ""
        return int(head[0] or 0), str(head[1] or "")

    def _refuse_sync(self, reason: str, message: str, **extra: Any) -> dict[str, Any]:
        """Count and report a refused state sync (incident-27207 guards)."""
        metrics_registry.increment("state_sync_refused_total")
        metrics_registry.increment(f"state_sync_refused_{reason}_total")
        self._logger.warning("%s", message)
        return {"synced": 0, "refused": True, "reason": reason, **extra}

    def _producer_refusal(self) -> dict[str, Any] | None:
        if not is_block_producer():
            return None
        return self._refuse_sync(
            "block_producer",
            "state sync refused: this node produces blocks; its state comes from applying them",
        )

    async def sync_state_from(self, source_url: str) -> dict[str, Any]:
        """Pull account state snapshot from a peer and reconcile local accounts.

        Creates missing accounts and corrects balances/nonces to match
        the peer's state root.  Does NOT delete accounts that exist locally
        but not on the peer (those may be from local transactions).
        """
        if (refusal := self._producer_refusal()) is not None:
            return refusal
        self._logger.info("Starting state sync from %s", source_url)
        # Balances describe a chain. Copying them from a peer whose blocks we are rejecting leaves
        # the account table agreeing with the peer while the block history does not, so the head
        # block's state_root no longer describes the accounts underneath it — which is what this
        # function did 414 times during the V23-90 outage, healing the symptom it should report.
        divergence, peer_height = await self.peer_head_divergence(source_url)
        with self._session_factory() as session:
            local_height, local_root = self._local_head(session)
        guard = self._snapshot_head_guard(source_url, local_height, local_root, peer_height, divergence)
        if guard is not None:
            return guard
        data, fetch_error = await self._fetch_state_snapshot(source_url)
        if fetch_error is not None:
            return fetch_error

        remote_accounts = data.get("accounts", [])
        max_accounts = settings.sync_state_max_accounts
        if len(remote_accounts) > max_accounts:
            return self._refuse_sync(
                "accounts_cap",
                f"state sync refused: snapshot lists {len(remote_accounts)} accounts (cap {max_accounts})",
            )
        remote_root = data.get("state_root", "")
        remote_parameters = data.get("chain_parameters", [])
        remote_parameter_history = data.get("chain_parameter_history", [])
        remote_aux = data.get("aux_state", {}) or {}
        self._logger.info(
            "State snapshot: %s accounts, state_root=%s",
            len(remote_accounts),
            remote_root,
        )

        # The snapshot must describe OUR chain head. A source claiming a root
        # different from the recorded head root is diverged from us — applying
        # it would overwrite good state (incident 27207, the 22:03 poison path).
        if local_root and remote_root != local_root:
            return self._refuse_sync(
                "source_root_disagrees",
                f"state sync refused: {source_url} snapshot claims root {remote_root} "
                f"but our head {local_height} records {local_root}",
                local_head=local_height,
                remote_root=remote_root,
            )

        applied = self._apply_state_snapshot(
            remote_accounts,
            remote_parameters,
            remote_parameter_history,
            remote_aux,
            local_root,
            local_height,
            remote_root,
        )
        if isinstance(applied, dict):
            return applied
        created, updated, computed_hex = applied

        match = computed_hex == remote_root
        # A mismatch that survives a full account sync is not information: either the peer's root
        # covers a different account set than ours, or the roots are computed differently. Either
        # way it needs looking at, so it is a warning rather than the INFO it was for 414 cycles.
        log = self._logger.info if match else self._logger.warning
        log(
            "State sync complete: created=%s, updated=%s, local_root=%s, remote_root=%s, match=%s",
            created,
            updated,
            computed_hex,
            remote_root,
            match,
        )
        return {
            "synced": created + updated,
            "created": created,
            "updated": updated,
            "local_state_root": computed_hex,
            "remote_state_root": remote_root,
            "match": match,
        }

    def _snapshot_head_guard(
        self,
        source_url: str,
        local_height: int,
        local_root: str,
        peer_height: int,
        divergence: Divergence | None,
    ) -> dict[str, Any] | None:
        """Refuse or skip a state sync that cannot be verified against the local head.

        Returns the response dict the caller should return verbatim, or None
        when the snapshot fetch may proceed.
        """
        # #1629: with zero local blocks there is no trusted anchor — both
        # root checks key on ``local_root``, so an empty head would
        # commit whatever the source claims. Refuse and let block import
        # rebuild state deterministically; once blocks exist the recorded
        # head root engages the normal verification.
        if local_height == 0 and not local_root:
            return self._refuse_sync(
                "empty_head",
                f"state sync refused: no local blocks — {source_url} state cannot be verified "
                "against a head root; import blocks first",
            )
        # If the follower is far behind, do not pull a snapshot now. The block
        # sync path will build the state from the actual blocks and the snapshot
        # would only make old transactions fail their nonce checks.
        max_gap = getattr(settings, "state_sync_max_gap", 10)
        if peer_height - local_height > max_gap:
            self._logger.info(
                "State sync skipped: local head %s is %s blocks behind remote head %s (threshold %s)",
                local_height,
                peer_height - local_height,
                peer_height,
                max_gap,
                extra={"chain_id": self._chain_id, "local_head": local_height, "remote_head": peer_height},
            )
            return {
                "synced": 0,
                "skipped": True,
                "reason": "large gap",
                "local_head": local_height,
                "remote_head": peer_height,
            }
        if divergence is not None:
            report_divergence(self._chain_id, divergence)
            self._logger.error(
                "State sync skipped: our block history disagrees with %s at height %s, so its balances do not "
                "describe our chain",
                source_url,
                divergence.height,
                extra={"chain_id": self._chain_id, "divergence_height": divergence.height},
            )
            return {"synced": 0, "diverged": True, "divergence_height": divergence.height}
        return None

    async def _fetch_state_snapshot(self, source_url: str) -> tuple[Any, dict[str, Any] | None]:
        """Fetch the peer's account-state snapshot.

        Returns (snapshot, None) on success or (None, error_response) when the
        fetch fails — the caller returns the error response verbatim.
        """
        try:
            data = await get_json_bounded(
                self._client,
                f"{source_url}/rpc/state/snapshot",
                {"chain_id": self._chain_id},
                settings.sync_state_response_max_bytes,
            )
        except PeerResponseTooLarge as e:
            self._logger.error("Failed to fetch state snapshot: %s", e)
            return None, {"synced": 0, "error": str(e)}
        # peer fetch boundary: any transport failure becomes an error response
        except Exception as e:  # noqa: BLE001
            self._logger.error("Failed to fetch state snapshot: %s", e)
            return None, {"synced": 0, "error": str(e)}
        return data, None

    def _apply_state_snapshot(
        self,
        remote_accounts: list[dict[str, Any]],
        remote_parameters: Any,
        remote_parameter_history: Any,
        remote_aux: dict[str, Any],
        local_root: str,
        local_height: int,
        remote_root: str,
    ) -> tuple[int, int, str] | dict[str, Any]:
        """Apply a verified snapshot in one transaction.

        Returns (created, updated, computed_root), or the refusal dict when
        the post-apply root disagrees with the local head — in that case the
        transaction is rolled back before the refusal is returned.
        """
        created = 0
        updated = 0
        with self._session_factory() as session:
            # #3873: hydrate only the accounts the snapshot names — the apply
            # loop never touches local-only rows (the snapshot does not delete
            # them), so the old full-table select only inflated the identity
            # map. Chunked IN lookups keep bound variables under the SQLite
            # limit for large snapshots.
            remote_addrs = list(dict.fromkeys(_to_ait_address(a["address"]) for a in remote_accounts))
            account_map = _fetch_accounts_by_address(session, self._chain_id, remote_addrs)
            for acct_data in remote_accounts:
                addr = _to_ait_address(acct_data["address"])
                balance = acct_data["balance"]
                nonce = acct_data["nonce"]
                existing = account_map.get(addr)
                if existing is None:
                    new_account = Account(
                        chain_id=self._chain_id,
                        address=addr,
                        balance=balance,
                        nonce=nonce,
                    )
                    session.add(new_account)
                    account_map[addr] = new_account
                    created += 1
                elif existing.balance != balance or existing.nonce != nonce:
                    existing.balance = balance
                    existing.nonce = nonce
                    updated += 1
            _upsert_chain_parameters(
                session,
                self._chain_id,
                remote_parameters,
                remote_parameter_history,
                max_rows=settings.sync_params_max_rows,
            )
            # Aux tables are outside the state root (#1628): bound the
            # peer-controlled payload before applying — an overflow raises
            # and rolls back this whole transaction.
            aux_counts = upsert_aux_rows(
                session,
                self._chain_id,
                remote_aux,
                max_rows_per_table=settings.sync_aux_max_rows,
                max_payload_bytes=settings.sync_aux_max_payload_bytes,
            )
            if any(aux_counts.values()):
                self._logger.info("Aux state upserted from snapshot: %s", aux_counts)
            # sync sqlmodel Session
            # Verify against the LOCAL head's recorded root before committing —
            # a snapshot that applied cleanly but produces a different root must
            # never reach the account table.
            session.flush()  # ratchet: unawaited-async
            computed_hex = compute_state_root_full_rows(session, self._chain_id)
            if computed_hex is None:
                computed_hex = "0x" + "\x00" * 32
            if local_root and computed_hex != local_root:
                # sync sqlmodel Session
                session.rollback()  # ratchet: unawaited-async
                return self._refuse_sync(
                    "root_mismatch_local_head",
                    f"state sync rolled back: resulting root {computed_hex} != local head {local_height} "
                    f"recorded root {local_root} (source claimed {remote_root})",
                    local_head=local_height,
                    remote_root=remote_root,
                )
            # sync sqlmodel Session
            session.commit()  # ratchet: unawaited-async
        return created, updated, computed_hex

    async def delta_sync_from(self, source_url: str, from_height: int, to_height: int) -> dict[str, Any]:
        """Sync state delta from a peer (only changed accounts).

        Feature-flagged via settings.sync_delta_enabled. Falls back to
        full state sync (sync_state_from) when:
        - delta is too large (> sync_delta_threshold * full_state_size)
        - gap exceeds sync_delta_max_blocks
        - peer doesn't support delta endpoint
        - state root verification fails
        """
        if (refusal := self._producer_refusal()) is not None:
            return refusal
        if not getattr(settings, "sync_delta_enabled", False):
            return await self.sync_state_from(source_url)

        max_blocks = getattr(settings, "sync_delta_max_blocks", 100)
        if to_height - from_height > max_blocks:
            self._logger.info("Delta sync gap too large (%d > %d), using full sync", to_height - from_height, max_blocks)
            return await self.sync_state_from(source_url)

        # A delta may only describe our own head height. Older deltas replay
        # already-superseded state over the head (incident 27207, the 21:59
        # poison path); newer deltas describe blocks we have not imported —
        # block import must catch up first, so there is no snapshot fallback.
        with self._session_factory() as session:
            local_height, local_root = self._local_head(session)
        head_refusal = self._delta_head_guard(local_height, local_root, source_url, to_height)
        if head_refusal is not None:
            return head_refusal

        self._logger.info("Starting delta sync from %s, heights %d -> %d", source_url, from_height, to_height)
        fetched = await self._fetch_state_delta(source_url, from_height, to_height)
        if fetched is None:
            return await self.sync_state_from(source_url)
        diff, remote_parameters, remote_parameter_history, remote_aux = fetched

        max_accounts = settings.sync_state_max_accounts
        if len(diff.changes) > max_accounts:
            return self._refuse_sync(
                "accounts_cap",
                f"delta sync refused: diff lists {len(diff.changes)} account changes (cap {max_accounts})",
                to_height=to_height,
            )

        # The diff's claimed root must equal our head's recorded root — a
        # source describing a different state at our head height is diverged.
        if diff.to_state_root != local_root:
            return self._refuse_sync(
                "source_root_disagrees",
                f"delta sync refused: {source_url} claims root {diff.to_state_root} for height {to_height} "
                f"but our head records {local_root}",
                local_head=local_height,
                to_height=to_height,
                remote_root=diff.to_state_root,
            )

        # Check if delta is too large
        threshold = getattr(settings, "sync_delta_threshold", 0.5)
        full_state_size = self._delta_full_state_size()
        if diff.is_too_large(full_state_size, threshold=threshold):
            self._logger.info(
                "Delta too large (%d bytes > %d threshold), using full sync",
                diff.size_bytes(),
                int(threshold * full_state_size),
            )
            return await self.sync_state_from(source_url)

        changed, computed_hex, apply_refusal = self._apply_state_delta(
            diff,
            remote_parameters,
            remote_parameter_history,
            remote_aux,
            local_root,
            local_height,
            to_height,
        )
        if apply_refusal is not None:
            return apply_refusal

        self._logger.info("Delta sync complete: %d accounts changed, state root matches", len(changed))
        return {
            "synced": len(changed),
            "created": sum(1 for c in diff.changes if c.is_new),
            "updated": sum(1 for c in diff.changes if not c.is_new and not c.is_deleted),
            "deleted": sum(1 for c in diff.changes if c.is_deleted),
            "local_state_root": computed_hex,
            "remote_state_root": diff.to_state_root,
            "match": True,
            "mode": "delta",
        }

    def _delta_head_guard(self, local_height: int, local_root: str, source_url: str, to_height: int) -> dict[str, Any] | None:
        """Refuse a delta sync that cannot be verified against the local head.

        #1629: same empty-head hole as the snapshot path — with no recorded
        head root there is nothing to verify the delta against.
        """
        if local_height == 0 and not local_root:
            return self._refuse_sync(
                "empty_head",
                f"delta sync refused: no local blocks — {source_url} state cannot be verified "
                "against a head root; import blocks first",
                to_height=to_height,
            )
        if to_height < local_height:
            return self._refuse_sync(
                "stale_target",
                f"delta sync refused: target {to_height} is behind our head {local_height}",
                local_head=local_height,
                to_height=to_height,
            )
        if to_height > local_height:
            return self._refuse_sync(
                "ahead_of_local_head",
                f"delta sync refused: target {to_height} is ahead of our head {local_height}; "
                "block import must catch up first",
                local_head=local_height,
                to_height=to_height,
            )
        return None

    async def _fetch_state_delta(
        self, source_url: str, from_height: int, to_height: int
    ) -> tuple[StateDiff, Any, Any, dict[str, Any]] | None:
        """Fetch and decode the peer's state delta.

        Returns (diff, chain_parameters, chain_parameter_history, aux_state),
        or None when the caller should fall back to full sync.
        """
        try:
            data = await get_json_bounded(
                self._client,
                f"{source_url}/rpc/state/delta",
                {"from_height": from_height, "to_height": to_height, "chain_id": self._chain_id},
                settings.sync_state_response_max_bytes,
            )
        # peer fetch boundary: any transport failure falls back to full sync
        except Exception as e:  # noqa: BLE001
            self._logger.warning("Delta sync endpoint failed (%s), falling back to full sync", e)
            return None

        # Consensus-relevant chain parameters ride alongside the diff — the
        # account-only state root never covers them.
        remote_parameters = data.get("chain_parameters", [])
        remote_parameter_history = data.get("chain_parameter_history", [])
        remote_aux = data.get("aux_state", {}) or {}

        # The response contains an encoded StateDiff
        encoded_diff = data.get("diff")
        if not encoded_diff:
            self._logger.warning("No diff in delta sync response, falling back to full sync")
            return None

        # Decode the StateDiff
        try:
            diff_bytes = base64.b64decode(encoded_diff) if isinstance(encoded_diff, str) else encoded_diff
            # Peer-controlled compressed payload: bound the DECOMPRESSED size
            # here — the root check below runs only after decode, so an
            # unbounded decompress_json is a pre-verification OOM (#1627).
            diff = decode_state_diff(diff_bytes, max_bytes=settings.sync_state_diff_max_bytes)
        # peer-controlled decode boundary: any decode failure falls back to full sync
        except Exception as e:  # noqa: BLE001
            self._logger.error("Failed to decode state diff: %s", e)
            return None
        return diff, remote_parameters, remote_parameter_history, remote_aux

    def _delta_full_state_size(self) -> int:
        """Rough full-state size estimate (account count * 100 bytes)."""
        with self._session_factory() as session:
            count_result = session.exec(
                select(sqlfunc.count()).select_from(Account).where(Account.chain_id == self._chain_id)
            ).first()
        return (count_result or 0) * 100

    def _apply_state_delta(
        self,
        diff: StateDiff,
        remote_parameters: Any,
        remote_parameter_history: Any,
        remote_aux: dict[str, Any],
        local_root: str,
        local_height: int,
        to_height: int,
    ) -> tuple[list[str], str, dict[str, Any] | None]:
        """Apply a verified state diff in one transaction.

        Returns (changed_addresses, computed_root, refusal); refusal is None
        when the transaction committed.
        """
        with self._session_factory() as session:
            # #3873: a delta touches only diff.changes addresses — hydrate
            # just those instead of the entire Account table every interval.
            # apply_state_diff only ever looks up change.address in this map,
            # so the result is identical to the old full-table map.
            change_addrs = list(dict.fromkeys(_to_ait_address(c.address) for c in diff.changes))
            account_map: dict[str, Any] = _fetch_accounts_by_address(session, self._chain_id, change_addrs)
            changed = apply_state_diff(diff, account_map)
            # Handle new accounts (created as dicts by apply_state_diff)
            for raw_addr in changed:
                addr = _to_ait_address(raw_addr)
                acc = account_map.get(addr)
                if acc is not None and isinstance(acc, dict):
                    # New account created as dict — convert to Account model, but only
                    # if the account is not already tracked in this session. The peer may
                    # mark an existing account as `is_new` when it lacks historical state.
                    db_acc = session.get(Account, (self._chain_id, addr))
                    if db_acc is not None:
                        db_acc.balance = acc["balance"]
                        db_acc.nonce = acc["nonce"]
                    else:
                        new_acc = Account(
                            chain_id=self._chain_id,
                            address=addr,
                            balance=acc["balance"],
                            nonce=acc["nonce"],
                        )
                        session.add(new_acc)
                elif acc is None:
                    # Account was deleted — already removed from map, need to delete from DB
                    db_acc = session.exec(
                        select(Account).where(Account.chain_id == self._chain_id, Account.address == addr)
                    ).first()
                    if db_acc:
                        # sync sqlmodel Session
                        session.delete(db_acc)  # ratchet: unawaited-async
                # Existing accounts were mutated in place (SQLModel tracks changes)
            _upsert_chain_parameters(
                session,
                self._chain_id,
                remote_parameters,
                remote_parameter_history,
                max_rows=settings.sync_params_max_rows,
            )
            aux_counts = upsert_aux_rows(
                session,
                self._chain_id,
                remote_aux,
                max_rows_per_table=settings.sync_aux_max_rows,
                max_payload_bytes=settings.sync_aux_max_payload_bytes,
            )
            if any(aux_counts.values()):
                self._logger.info("Aux state upserted from delta: %s", aux_counts)
            # sync sqlmodel Session
            # Verify against the LOCAL head's recorded root in the same
            # transaction, before commit — the diff's claimed root was already
            # checked above; this catches a diff whose contents do not
            # reproduce our head state.
            session.flush()  # ratchet: unawaited-async
            computed_hex = compute_state_root_full_rows(session, self._chain_id)
            if computed_hex is None:
                computed_hex = "0x" + "\x00" * 32
            if computed_hex != local_root:
                # sync sqlmodel Session
                session.rollback()  # ratchet: unawaited-async
                return (
                    changed,
                    computed_hex,
                    self._refuse_sync(
                        "root_mismatch_local_head",
                        f"delta sync rolled back: resulting root {computed_hex} != local head {local_height} "
                        f"recorded root {local_root} (source claimed {diff.to_state_root})",
                        local_head=local_height,
                        to_height=to_height,
                    ),
                )
            # sync sqlmodel Session
            session.commit()  # ratchet: unawaited-async
        return changed, computed_hex, None
