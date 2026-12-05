from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dotenv import load_dotenv
from sqlalchemy.exc import IntegrityError

# Load .env file
BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR / ".env")

# Ensure pool-hub src is on the path
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# Set a default shared secret for test environments if not provided
os.environ.setdefault("POOLHUB_COORDINATOR_SHARED_SECRET", "test-secret")

from poolhub.models import Miner, RewardPayout, RewardShare, RewardShareEvidence  # noqa: E402


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        assert len(self._rows) == 1, f"scalar_one() got {len(self._rows)} rows"
        return self._rows[0]

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _AsyncScalarStream:
    """Async-iterable stand-in for ``AsyncResult.scalars()`` (#3898)."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _AsyncScalarStream:
        return self

    def __aiter__(self):
        async def _gen():
            for row in self._rows:
                yield row

        return _gen()


def _entity(stmt: Any) -> Any:
    try:
        return stmt.column_descriptions[0].get("entity")
    # non-SELECT statements have no column descriptions; treat as unknown entity
    except Exception:  # noqa: BLE001
        return None


def _param(params: dict[str, Any], name: str) -> Any:
    """First bound value for ``name`` — SQLAlchemy suffixes repeats (``miner_id_1``)."""
    for key, value in params.items():
        if key == name or key.startswith(f"{name}_"):
            return value
    return None


class FakeSession:
    """Minimal AsyncSession stand-in enforcing the reward_payouts unique constraint.

    Mirrors what Postgres does on (miner_id, chain_id, epoch_number) so the payout
    decision path can be exercised without a database. ``execute`` dispatches on
    the selected entity:

    - ``Miner`` — the wallet lookup (#1401): every miner resolves to
      ``default_wallet`` unless ``miner_wallets[miner_id]`` overrides it
      (None = no wallet registered).
    - ``RewardShare`` — the verified-share ledger read/write (#3058).
    - ``RewardShareEvidence`` — the evidence idempotency ledger (#3216);
      ``flush`` enforces the unique ``evidence_tx_hash`` like Postgres does.
    - ``RewardPayout`` — claim lookups and the reconciliation sweep select.
    """

    default_wallet = "0x000000000000000000000000000000000000dEaD"

    def __init__(
        self,
        already_claimed: set[tuple[str, str, int]] | None = None,
        miner_wallets: dict[str, str | None] | None = None,
    ) -> None:
        self.claimed: set[tuple[str, str, int]] = set(already_claimed or ())
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.miner_wallets = miner_wallets or {}
        self.shares: list[RewardShare] = []
        self.evidence: list[RewardShareEvidence] = []
        self.payouts: list[RewardPayout] = []
        self._flush_idx = 0

    # -- execute ---------------------------------------------------------

    async def execute(self, stmt: Any) -> _ScalarResult:
        entity = _entity(stmt)
        params = stmt.compile().params

        if entity is Miner:
            miner_id = _param(params, "miner_id")
            if miner_id is None:
                return _ScalarResult([])
            wallet = self.miner_wallets.get(miner_id, self.default_wallet)
            row = SimpleNamespace(wallet_address=wallet) if wallet is not None or miner_id in self.miner_wallets else None
            return _ScalarResult([row] if row is not None else [])

        if entity is RewardShare:
            rows = [s for s in self.shares if self._share_matches(s, params)]
            return _ScalarResult(rows)

        if entity is RewardShareEvidence:
            evidence_hash = _param(params, "evidence_tx_hash")
            rows = [e for e in self.evidence if evidence_hash is None or e.evidence_tx_hash == evidence_hash]
            return _ScalarResult(rows)

        if entity is RewardPayout:
            return self._payout_result(params)

        return _ScalarResult([])

    async def stream(self, stmt: Any, *, execution_options: Any = None, **kw: Any) -> _AsyncScalarStream:
        # #3898: AsyncSession.stream() used by _verified_shares_by_epoch —
        # the fake buffers the same rows execute() would return.
        result = await self.execute(stmt)
        return _AsyncScalarStream(result.all())

    @staticmethod
    def _share_matches(share: RewardShare, params: dict[str, Any]) -> bool:
        for key in ("miner_id", "chain_id", "epoch_number", "source", "verified"):
            value = _param(params, key)
            if value is not None and getattr(share, key) != value:
                return False
        return True

    @staticmethod
    def _status_params(params: dict[str, Any]) -> set[Any]:
        # ``in_`` binds one expanding param holding the whole list.
        found: set[Any] = set()
        for key, value in params.items():
            if key.startswith("status"):
                if isinstance(value, (list, tuple, set)):
                    found.update(value)
                else:
                    found.add(value)
        return found

    def _sweep_result(self, params: dict[str, Any], status_params: set[Any]) -> _ScalarResult:
        chain_id = _param(params, "chain_id")
        # The in-flight guard binds COALESCE(last_submitted_at,
        # created_at) < cutoff (#3220) — the param name no longer
        # starts with "created_at". The cutoff is the only datetime
        # bound in the sweep select; single-row lookups carry none.
        import datetime as _dt

        cutoff = next((v for v in params.values() if isinstance(v, _dt.datetime)), None)
        rows = []
        for p in self.payouts:
            if p.chain_id != chain_id or p.status not in status_params:
                continue
            effective = getattr(p, "last_submitted_at", None) or p.created_at
            if cutoff is not None and not (effective < cutoff):
                continue
            if getattr(p, "voided", False):
                continue
            rows.append(p)
        return _ScalarResult(rows)

    def _payout_result(self, params: dict[str, Any]) -> _ScalarResult:
        # Reconciliation sweep: select by chain + status IN (...) + created_at < cutoff.
        status_params = self._status_params(params)
        if status_params:
            return self._sweep_result(params, status_params)
        # Single-row lookups (claim reuse, has_been_paid) and the #3219
        # chain-wide payout-state prefetch. The prefetch is the only
        # RewardPayout select that binds chain_id WITHOUT miner_id/epoch/
        # id — there a missing key is a wildcard. By-id re-reads (the
        # voided flag probe) keep the old empty result: the fake cannot
        # return column scalars, and [] -> scalar_one_or_none -> None is
        # the "not voided" answer those tests rely on.
        miner_id = _param(params, "miner_id")
        epoch = _param(params, "epoch_number")
        chain_id = _param(params, "chain_id")
        if _param(params, "id") is not None:
            return _ScalarResult([])
        if miner_id is None and epoch is None and chain_id is not None:
            return _ScalarResult([p for p in self.payouts if p.chain_id == chain_id])
        rows = [
            p
            for p in self.payouts
            if p.miner_id == miner_id and p.epoch_number == epoch and (chain_id is None or p.chain_id == chain_id)
        ]
        return _ScalarResult(rows)

    # -- write side ------------------------------------------------------

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        while self._flush_idx < len(self.added):
            obj = self.added[self._flush_idx]
            if isinstance(obj, RewardPayout):
                key = (obj.miner_id, obj.chain_id, obj.epoch_number)
                if key in self.claimed:
                    raise IntegrityError("duplicate key", params=None, orig=Exception("uq_reward_payout_miner_chain_epoch"))
                self.claimed.add(key)
                self.payouts.append(obj)
            elif isinstance(obj, RewardShare):
                key = (obj.miner_id, obj.chain_id, obj.epoch_number, obj.source)
                if any((s.miner_id, s.chain_id, s.epoch_number, s.source) == key for s in self.shares):
                    raise IntegrityError(
                        "duplicate key", params=None, orig=Exception("uq_reward_share_miner_chain_epoch_source")
                    )
                self.shares.append(obj)
            elif isinstance(obj, RewardShareEvidence):
                if any(e.evidence_tx_hash == obj.evidence_tx_hash for e in self.evidence):
                    raise IntegrityError("duplicate key", params=None, orig=Exception("uq_reward_share_evidence_tx_hash"))
                self.evidence.append(obj)
            self._flush_idx += 1

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1
        # Drop rows added but not yet flushed; flushed rows stay (a real
        # rollback would undo them too, but tests only exercise the claim
        # path where rollback precedes any successful flush).
        self.added = self.added[: self._flush_idx]


@pytest.fixture
def payout_session() -> FakeSession:
    """A fresh reward-payout session enforcing the uniqueness constraint."""
    return FakeSession()
