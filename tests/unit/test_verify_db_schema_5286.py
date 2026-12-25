"""#5286 pins — schema verification must match what each service maintains.

verify-db-schema step 5b failed permanently on node2 for three independent
awareness-gap reasons:

1. LINKAGE: node2 carries a coordinator.db from its long-retired
   coordinator-api. Role theory says a shop node runs coordinator-api, so the
   verifier hard-checked a database nothing writes, migrates or heals —
   missing tables no repair can ever fix. The verifier now skips databases
   whose service is not linked on the node, visibly.

2. POLLUTION: coordinator-api carries same-named copies of other services'
   tables with MORE columns. Every copy registers on SQLModel's one
   process-global metadata at import, so checking two databases in one
   process unions the copies and demands columns the owning service itself
   never creates. ``--all`` now checks each database in its own subprocess,
   making every import closure exactly the owning service's own.

3. REGISTRY: trading/gpu/edge pulled ``aitbc_shared.models`` into their
   module lists gratuitously — only coordinator-api uses the shared tables
   (its alembic even carries the marketplaceoffer migrations). The shared
   import registered MarketOffer & co. on the global metadata and the
   verifier demanded those columns of every db with a legacy marketplaceoffer
   table — permanent, since no edge migration tracks the shared model.
"""

from __future__ import annotations

import importlib.util as _u
import os
import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "utils" / "verify-db-schema.py"


def _load(tmp_path: Path, systemd: Path | None = None):
    """Load the script fresh with scratch AITBC_DATA_DIR / systemd dir —
    KNOWN_DBS paths bind at import time, so the env must precede it."""
    os.environ["AITBC_DATA_DIR"] = str(tmp_path / "data")
    if systemd is not None:
        os.environ["AITBC_SYSTEMD_DIR"] = str(systemd)
    else:
        os.environ.pop("AITBC_SYSTEMD_DIR", None)
    spec = _u.spec_from_file_location("verify_db_schema_5286", _SCRIPT)
    mod = _u.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def scratch(tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    return tmp_path, data, systemd


def _populated_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (a INTEGER)")
    conn.commit()
    conn.close()


# --- linkage awareness ------------------------------------------------------


def test_unlinked_service_db_is_skipped_visibly(scratch):
    tmp_path, data, systemd = scratch
    (systemd / "aitbc-gpu.service").touch()  # node links gpu + blockchain-node, NOT coordinator-api
    (systemd / "aitbc-blockchain-node.service").touch()
    _populated_db(data / "coordinator.db")
    v = _load(tmp_path, systemd)
    selected, warnings = v._apply_linkage_filter(["coordinator", "gpu", "blockchain"])
    assert "coordinator" not in selected
    assert "gpu" in selected and "blockchain" in selected
    assert any("coordinator.db" in w and "legacy" in w for w in warnings)


def test_linked_service_db_is_verified_normally(scratch):
    tmp_path, data, systemd = scratch
    (systemd / "aitbc-coordinator-api.service").touch()
    _populated_db(data / "coordinator.db")
    v = _load(tmp_path, systemd)
    selected, warnings = v._apply_linkage_filter(["coordinator"])
    assert selected == ["coordinator"]
    assert warnings == []


def test_linkage_filter_inert_without_any_aitbc_units(scratch):
    """A host with no aitbc units at all (dev machine, test fixture) keeps the
    role-theoretic selection — otherwise verification there goes vacuous."""
    tmp_path, data, systemd = scratch
    _populated_db(data / "coordinator.db")
    v = _load(tmp_path, systemd)  # systemd dir exists but holds no aitbc units
    selected, warnings = v._apply_linkage_filter(["coordinator"])
    assert selected == ["coordinator"]
    assert warnings == []


def test_absent_db_file_skips_silently(scratch):
    """No warning noise for a database that does not even exist on disk."""
    tmp_path, data, systemd = scratch
    (systemd / "aitbc-gpu.service").touch()
    v = _load(tmp_path, systemd)  # no coordinator.db file at all
    _, warnings = v._apply_linkage_filter(["coordinator"])
    assert warnings == []


# --- subprocess isolation against the pollution class -----------------------


def test_isolated_gpu_check_passes_on_the_schema_the_service_creates(scratch):
    """End-to-end through the real script binary: a gpu_service.db carrying
    exactly the schema the gpu service itself maintains must verify clean.
    Pre-fix this failed permanently in --all, because the same process had
    coordinator-api's wider same-named copies registered."""
    tmp_path, data, systemd = scratch
    v = _load(tmp_path, systemd)
    db = data / "gpu_service.db"
    sys.path.insert(0, str(_repo() / "apps/gpu/src"))
    sys.path.insert(0, str(_repo()))
    from gpu_service.domain.base import gpu_metadata  # noqa: E402

    # importing the module is what registers the tables on gpu_metadata
    import gpu_service.domain.gpu_market  # noqa: E402,F401
    from sqlalchemy import create_engine  # noqa: E402

    gpu_metadata.create_all(create_engine(f"sqlite:///{db}"))
    errors, warnings, actions = v._check_isolated("gpu", "follower:shop:gpu", False, dict(os.environ))
    assert errors == [], f"the isolated check still demands columns the service never creates: {errors}"


def test_all_driver_spawns_one_subprocess_per_database(scratch, monkeypatch):
    """The isolation mechanism itself: --all must never check two databases in
    one process. Pin drives the driver with subprocess.run mocked and asserts
    every selected database gets its own invocation."""
    tmp_path, data, systemd = scratch
    v = _load(tmp_path, systemd)
    calls = []

    class _Proc:
        stdout = '{"errors": [], "warnings": [], "actions": []}'
        stderr = ""
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Proc()

    monkeypatch.setattr(v.subprocess, "run", fake_run)
    v.check_all_isolated("hub:customer:nogpu", False)
    db_args = [c for c in calls if "--db" in c]
    assert len(db_args) >= 2, "the driver did not isolate per database"
    names = [c[c.index("--db") + 1] for c in db_args]
    assert len(names) == len(set(names)), "a database was checked twice"
    assert all(c[0] == sys.executable for c in db_args)


def test_isolated_check_is_clean_even_when_the_caller_is_polluted(scratch):
    """The discriminating pin for the isolation class: pollute THIS process
    with coordinator-api's wider same-named gpu copy, show the in-process
    check false-positives (the control — the defect is real), then show the
    isolated check on the same database is clean because the subprocess
    imports exactly the owning service's closure. Any mutation that neuters
    the subprocess boundary leaks the pollution back in and dies here."""
    tmp_path, data, systemd = scratch
    sys.path.insert(0, str(_repo() / "apps/gpu/src"))
    sys.path.insert(0, str(_repo() / "apps/coordinator-api/src"))
    sys.path.insert(0, str(_repo()))
    v = _load(tmp_path, systemd)
    db = data / "gpu_service.db"

    from gpu_service.domain.base import gpu_metadata  # noqa: E402
    import gpu_service.domain.gpu_market  # noqa: E402,F401
    from sqlalchemy import create_engine  # noqa: E402

    gpu_metadata.create_all(create_engine(f"sqlite:///{db}"))

    # the pollution step: coordinator-api's copy registers wider same-named
    # tables on the process-global SQLModel metadata
    # importing registers the wider copies on the process-global metadata
    import coordinator_api.contexts.market.domain.gpu_market  # noqa: E402,F401
    import sqlmodel  # noqa: E402

    metadata_list = [gpu_metadata, sqlmodel.SQLModel.metadata]
    polluted_errors = v._check_sqlmodel_db(db, metadata_list, ["gpu_registry"])
    assert any("gpu_bookings" in e or "gpu_registry" in e for e in polluted_errors), (
        "control failed: the in-process union no longer reproduces the false positive"
    )

    errors, _, _ = v._check_isolated("gpu", "follower:shop:gpu", False, dict(os.environ))
    assert errors == [], f"isolation leaks caller-process pollution: {errors}"


# --- registry precision -----------------------------------------------------


def test_non_coordinator_entries_do_not_import_shared_models(scratch):
    tmp_path, data, systemd = scratch
    v = _load(tmp_path, systemd)
    for entry in ("trading", "gpu", "edge"):
        assert "aitbc_shared.models" not in v.KNOWN_DBS[entry]["modules"], (
            f"{entry} still imports the shared tables its service never maintains"
        )


def test_edge_isolated_check_passes_with_legacy_marketplaceoffer_table(scratch):
    """The node2 shape exactly: aitbc_edge.db with a legacy marketplaceoffer
    table lacking the shared model's columns. Edge does not maintain that
    table — verification must not demand it."""
    tmp_path, data, systemd = scratch
    v = _load(tmp_path, systemd)
    db = data / "aitbc_edge.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE marketplaceoffer (id VARCHAR PRIMARY KEY, price FLOAT)")
    conn.execute("CREATE TABLE compute_requests (id VARCHAR PRIMARY KEY)")
    conn.commit()
    conn.close()
    errors, warnings, actions = v._check_isolated("edge", "follower:shop:gpu", False, dict(os.environ))
    assert not any("marketplaceoffer" in e for e in errors), f"edge still inherits the shared model's columns: {errors}"


def _repo() -> Path:
    return Path(__file__).resolve().parents[2]
