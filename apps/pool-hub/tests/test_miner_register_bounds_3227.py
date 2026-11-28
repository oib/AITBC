"""#3227 pins — miner registration input bounds + unique api_key_hash.

AUDIT-POOLHUB-MINER-REGISTER-INPUT-UNBOUNDED-500S-EMPTY-AND-SHARED-API-KEYS-1:

- ``MinerRegisterRequest`` left string lengths and integer ranges
  unvalidated — a >64-char ``miner_id`` or >INT ``max_parallel`` reached
  Postgres and 500'd; an empty ``api_key`` hashed to a usable credential.
- ``api_key_hash`` was not unique, so two miner_ids sharing a key made
  ``get_miner_from_token`` resolve whichever row the DB returned first.

Pins cover the pydantic bounds (column-sized), the model-level unique
constraint, and the alembic revision that installs it — including its
refusal to run over pre-existing duplicate hashes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import UniqueConstraint

from poolhub.app.routers.miners import MinerRegisterRequest
from poolhub.models import Miner

POOL_HUB = Path(__file__).resolve().parents[1]
MIGRATION_PATH = POOL_HUB / "migrations" / "versions" / "j0k1l2m3n4o5_add_miners_api_key_hash_unique.py"


def _valid(**overrides: Any) -> MinerRegisterRequest:
    payload: dict[str, Any] = {"miner_id": "m-1", "api_key": "key-1"}
    payload.update(overrides)
    return MinerRegisterRequest(**payload)


class TestStringBounds:
    @pytest.mark.parametrize(
        ("field", "bad"),
        [
            ("miner_id", ""),
            ("miner_id", "x" * 65),
            ("api_key", ""),
            ("api_key", "   "),
            ("api_key", "k" * 513),
            ("addr", "a" * 257),
            ("proto", "p" * 33),
            ("gpu_name", "g" * 129),
            ("region", "r" * 65),
            ("chain_id", "c" * 65),
        ],
    )
    def test_oversized_or_empty_strings_rejected(self, field: str, bad: str) -> None:
        with pytest.raises(ValidationError):
            _valid(**{field: bad})

    @pytest.mark.parametrize(
        "field",
        ["miner_id", "api_key", "addr", "proto", "gpu_name", "region", "chain_id"],
    )
    def test_boundary_lengths_accepted(self, field: str) -> None:
        # Column-sized maximums must still register — the bound is the
        # column width, not an arbitrary tightening.
        limits = {
            "miner_id": 64,
            "api_key": 512,
            "addr": 256,
            "proto": 32,
            "gpu_name": 128,
            "region": 64,
            "chain_id": 64,
        }
        req = _valid(**{field: "x" * limits[field]})
        assert getattr(req, field) == "x" * limits[field]


class TestIntegerAndCollectionBounds:
    @pytest.mark.parametrize(
        ("field", "bad"),
        [
            ("cpu_cores", -1),
            ("cpu_cores", 4097),
            ("cpu_cores", 2**31),  # Postgres int4 overflow used to 500
            ("max_parallel", 0),
            ("max_parallel", 1025),
            ("max_parallel", 2**31),
        ],
    )
    def test_out_of_range_integers_rejected(self, field: str, bad: int) -> None:
        with pytest.raises(ValidationError):
            _valid(**{field: bad})

    @pytest.mark.parametrize(
        ("field", "good"), [("cpu_cores", 0), ("cpu_cores", 4096), ("max_parallel", 1), ("max_parallel", 1024)]
    )
    def test_boundary_integers_accepted(self, field: str, good: int) -> None:
        assert getattr(_valid(**{field: good}), field) == good

    def test_capabilities_count_and_item_length_bounded(self) -> None:
        with pytest.raises(ValidationError):
            _valid(capabilities=["c"] * 65)
        with pytest.raises(ValidationError):
            _valid(capabilities=["x" * 129])
        assert _valid(capabilities=["x" * 128] * 64).capabilities == ["x" * 128] * 64

    def test_tags_bounded(self) -> None:
        with pytest.raises(ValidationError):
            _valid(tags={f"k{i}": "v" for i in range(65)})
        with pytest.raises(ValidationError):
            _valid(tags={"k" * 65: "v"})
        with pytest.raises(ValidationError):
            _valid(tags={"k": "v" * 257})
        assert _valid(tags={"k" * 64: "v" * 256}).tags == {"k" * 64: "v" * 256}


def test_miners_api_key_hash_is_unique() -> None:
    """The credential column carries a real UniqueConstraint, not just a
    route-level hope — mirrors the #1397 service_configs pin."""
    uniques = [c for c in Miner.__table__.constraints if isinstance(c, UniqueConstraint)]
    covered = {tuple(sorted(col.name for col in constraint.columns)) for constraint in uniques}
    assert ("api_key_hash",) in covered, (
        "Miner has no UniqueConstraint(api_key_hash) — two miner_ids sharing "
        "a key authenticate as whichever row the DB returns first; see #3227"
    )


# ------------------------------------------------------------- migration pins


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("mig_j0k1l2m3n4o5", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _DupResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows


class _Bind:
    def __init__(self, dup_rows: list[tuple]) -> None:
        self._dup_rows = dup_rows
        self.executed: list[Any] = []

    def execute(self, stmt: Any) -> _DupResult:
        self.executed.append(stmt)
        return _DupResult(self._dup_rows)


class _Inspect:
    def __init__(self, tables: list[str]) -> None:
        self._tables = tables

    def get_table_names(self) -> list[str]:
        return self._tables


class _BatchOp:
    def __init__(self, calls: list[tuple]) -> None:
        self._calls = calls

    def create_unique_constraint(self, name: str, columns: list[str]) -> None:
        self._calls.append(("create", name, columns))

    def drop_constraint(self, name: str, **kwargs: Any) -> None:
        self._calls.append(("drop", name))


class _Batch:
    def __init__(self, calls: list[tuple]) -> None:
        self._op = _BatchOp(calls)

    def __enter__(self) -> _BatchOp:
        return self._op

    def __exit__(self, *exc: Any) -> None:
        return None


def _patch_migration(monkeypatch: pytest.MonkeyPatch, bind: _Bind, tables: list[str]) -> tuple[list[tuple], Any]:
    mig = _load_migration()
    calls: list[tuple] = []
    monkeypatch.setattr(mig.op, "get_bind", lambda: bind)
    monkeypatch.setattr(mig, "inspect", lambda _b: _Inspect(tables))
    monkeypatch.setattr(mig.op, "batch_alter_table", lambda _name: _Batch(calls))
    return calls, mig


def test_migration_refuses_duplicate_api_key_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """No safe survivor exists — every duplicate is a distinct miner holding
    the shared credential. The migration must fail loudly, not pick one."""
    bind = _Bind([("deadbeefcafe", 2)])
    calls, mig = _patch_migration(monkeypatch, bind, ["miners"])
    with pytest.raises(RuntimeError, match="duplicate api_key_hash"):
        mig.upgrade()
    assert calls == []


def test_migration_creates_constraint_when_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    bind = _Bind([])
    calls, mig = _patch_migration(monkeypatch, bind, ["miners"])
    mig.upgrade()
    assert calls == [("create", "uq_miners_api_key_hash", ["api_key_hash"])]


def test_migration_skips_missing_miners_table(monkeypatch: pytest.MonkeyPatch) -> None:
    bind = _Bind([("deadbeefcafe", 2)])
    calls, mig = _patch_migration(monkeypatch, bind, [])
    mig.upgrade()
    assert calls == []
    assert bind.executed == []


def test_migration_downgrade_drops_constraint(monkeypatch: pytest.MonkeyPatch) -> None:
    bind = _Bind([])
    calls, mig = _patch_migration(monkeypatch, bind, ["miners"])
    mig.downgrade()
    assert calls == [("drop", "uq_miners_api_key_hash")]
