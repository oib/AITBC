"""BACKUP-VERIFY-1: backup-verify.py restores a generation in scratch."""

import gzip
import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "backup_verify", Path(__file__).parents[1] / "scripts/maintenance/backup-verify.py"
)
bv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bv)


def _mk_chain_dump(dest: Path, table: str = "blocks") -> None:
    db = dest.parent / "_tmp.db"
    conn = sqlite3.connect(db)
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.execute(f"INSERT INTO {table} VALUES (1), (2), (3)")
    conn.commit()
    conn.close()
    out = subprocess.run(["sqlite3", str(db), ".dump"], capture_output=True)
    dest.write_bytes(gzip.compress(out.stdout))
    db.unlink()


def _mk_svc(dest: Path) -> None:
    src = dest.parent / "_svc.db"
    conn = sqlite3.connect(src)
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()
    dest.write_bytes(gzip.compress(src.read_bytes()))
    src.unlink()


def _mk_pg(dest: Path) -> None:
    sql = (
        b"-- PostgreSQL database dump\nSET standard_conforming_strings = on;\n"
        b"CREATE TABLE x (id integer) OWNER TO aitbc_marketplace;\n"
        b"-- PostgreSQL database dump complete\n"
    )
    dest.write_bytes(gzip.compress(sql))


@pytest.fixture
def good_set(tmp_path):
    import datetime

    gen = tmp_path / datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
    gen.mkdir()
    _mk_chain_dump(gen / "chain_ait-hub_chain.db.gz")
    _mk_svc(gen / "svc_hermes_state.db.gz")
    _mk_pg(gen / "postgres_aitbc_marketplace.sql.gz")
    return gen


def test_good_set_passes(good_set, tmp_path):
    errs, rep = bv.verify_set(good_set, tmp_path / "sc", None)
    assert errs == []
    assert rep["chain"][0]["ok"] and rep["svc"][0]["ok"]
    assert rep["pg"]["postgres_aitbc_marketplace.sql.gz"]["roles"] == ["aitbc_marketplace"]


def test_corrupt_chain_dump_fails(good_set, tmp_path):
    (good_set / "chain_bad_chain.db.gz").write_bytes(gzip.compress(b"not sql at all {"))
    errs, _ = bv.verify_set(good_set, tmp_path / "sc", None)
    assert any("chain_bad" in e or "integrity" in e for e in errs)


def test_pg_dump_missing_header(good_set, tmp_path):
    (good_set / "postgres_fake.sql.gz").write_bytes(gzip.compress(b"hello"))
    errs, rep = bv.verify_set(good_set, tmp_path / "sc", None)
    assert any("postgres_fake" in e for e in errs)


def test_baseline_row_count(good_set, tmp_path):
    baseline = {"chain_ait-hub_chain.db.gz": {"blocks": 3}}
    errs, rep = bv.verify_set(good_set, tmp_path / "sc", baseline)
    assert errs == []
    assert rep["chain"][0]["rows"]["blocks"] == 3
    baseline = {"chain_ait-hub_chain.db.gz": {"blocks": 10}}
    errs, _ = bv.verify_set(good_set, tmp_path / "sc2", baseline)
    assert any("below baseline" in e for e in errs)


def test_main_exit_codes(good_set, tmp_path, capsys):
    sys.argv = ["backup-verify.py", "--set", str(good_set), "--scratch", str(tmp_path / "sc2")]
    assert bv.main() == 0
    sys.argv = ["backup-verify.py", "--base", str(tmp_path / "nonexistent")]
    assert bv.main() == 2


def test_aborted_chain_dump_fails(good_set, tmp_path):
    """#910: a dump ending in 'ROLLBACK; -- due to errors' must not be CLEAN."""
    aborted = (
        b"BEGIN TRANSACTION;\nCREATE TABLE blocks (id INTEGER PRIMARY KEY);\n"
        b"INSERT INTO blocks VALUES (1);\nROLLBACK; -- due to errors\n"
    )
    (good_set / "chain_broken_chain.db.gz").write_bytes(gzip.compress(aborted))
    errs, rep = bv.verify_set(good_set, tmp_path / "sc", None)
    assert any("chain_broken" in e for e in errs)


def test_service_db_artifact_passes_without_block_table(good_set, tmp_path):
    """#1934: service DBs share the chain_* prefix but have no block table —
    they must still get rebuild + integrity_check, not a false FAIL."""
    _mk_chain_dump(good_set / "chain_bc-2_keystore.db.gz", table="keys")
    errs, rep = bv.verify_set(good_set, tmp_path / "sc", None)
    assert errs == []
    svc = next(e for e in rep["chain"] if e["name"] == "chain_bc-2_keystore.db.gz")
    assert svc["ok"]


def test_chain_named_dump_still_requires_blocks(good_set, tmp_path):
    """#1934: the …_chain.db.gz artifact keeps the block-table proof — a
    chain dump without blocks must still fail."""
    _mk_chain_dump(good_set / "chain_bc-2_chain.db.gz", table="meta")
    errs, _ = bv.verify_set(good_set, tmp_path / "sc", None)
    assert any("chain_bc-2_chain" in e and "block" in e for e in errs)


def test_commitless_chain_dump_fails(good_set, tmp_path):
    """#910: a truncated dump without COMMIT is not a snapshot."""
    (good_set / "chain_trunc_chain.db.gz").write_bytes(
        gzip.compress(b"BEGIN TRANSACTION;\nCREATE TABLE blocks (id INTEGER);\n")
    )
    errs, _ = bv.verify_set(good_set, tmp_path / "sc", None)
    assert any("chain_trunc" in e for e in errs)


def test_stale_newest_set_fails(good_set, tmp_path):
    """#911: an old-named set must not read CLEAN."""
    stale = tmp_path / "20200102_000000"
    stale.mkdir()
    (stale / "chain_x_chain.db.gz").write_bytes(
        gzip.compress(b"BEGIN TRANSACTION;\nCREATE TABLE blocks (id INTEGER);\nINSERT INTO blocks VALUES (1);\nCOMMIT;\n")
    )
    errs, rep = bv.verify_set(stale, tmp_path / "sc", None)
    assert any("old" in e for e in errs)


def test_empty_newest_set_fails(tmp_path):
    """#911: a newest dir with zero artifacts is an error, not CLEAN."""
    empty = tmp_path / "20200102_000000"
    empty.mkdir()
    errs, rep = bv.verify_set(empty, tmp_path / "sc", None)
    assert any("no chain" in e for e in errs)


def test_user_scratch_dir_survives(tmp_path, good_set):
    """#912: an existing --scratch dir and its files survive a run."""
    sc = tmp_path / "operator-dir"
    sc.mkdir()
    keep = sc / "keep.txt"
    keep.write_text("do not delete")
    errs, _ = bv.verify_set(good_set, tmp_path / "sc2", None)
    # now drive the main() scratch path — call the same code path via subprocess
    subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts/maintenance/backup-verify.py"),
            "--set",
            str(good_set),
            "--scratch",
            str(sc),
        ],
        capture_output=True,
        text=True,
    )
    assert keep.exists(), "the run deleted the operator's scratch dir"


def test_no_maintenance_script_pulls_into_live_checkout():
    """#903: scripts must not `git pull` a live checkout or install a missing
    requirements.txt (weekly_maintenance.sh is retired)."""
    import re

    bad = []
    # deployment/update scripts pull on purpose — the card is about
    # maintenance/ops scripts silently mutating the live checkout.
    globs = [
        p
        for p in Path(__file__).parents[1].glob("scripts/**/*.sh")
        if "/deployment/" not in str(p) and "workflow-agent/" not in str(p)
    ]
    for sh in globs:
        lines = sh.read_text(errors="replace").splitlines()
        for idx, line in enumerate(lines):
            ls = line.strip()
            if ls.startswith(("#", "echo", "printf")) or '"' in ls.split("git")[0]:
                continue
            if re.search(r"git\s+pull", ls) and "/opt/aitbc" in ls:
                bad.append(f"{sh}: {ls[:60]}")
            if "pip install -r requirements.txt" in ls:
                # #955: a pinned install guarded by `-f requirements.txt` in
                # the preceding lines is the sanctioned form, not a missing-file install.
                if any('-f "requirements.txt"' in prev for prev in lines[max(0, idx - 3) : idx]):
                    continue
                bad.append(f"{sh}: installs missing requirements.txt")
    assert bad == []


# --- newest_set: skip in-progress generations (#2933) -----------------------


def _gen_dir(base: Path, name: str, marker: bool = False) -> Path:
    d = base / name
    d.mkdir()
    if marker:
        (d / ".backup-complete").touch()
    return d


def _stamp(dt) -> str:
    """Generation-dir name for ``dt`` — local time, like aitbc-backup.sh's
    ``date`` call. Stamping UTC here encoded the very bug #4091 fixed."""
    return dt.astimezone().strftime("%Y%m%d_%H%M%S")


def test_newest_set_skips_unsettled_generation(tmp_path):
    """A young timestamped dir without the marker is a running backup —
    verify must check the previous settled generation instead of
    false-FAILing on the half-written one (node1, 24 Nov)."""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    old = _stamp(now - datetime.timedelta(days=1))
    new = _stamp(now)
    _gen_dir(tmp_path, old)
    _gen_dir(tmp_path, new)  # in-progress: seconds old, no marker
    assert bv.newest_set(tmp_path).name == old


def test_newest_set_picks_marked_young_generation(tmp_path):
    """A finished run writes the marker even inside the settle window."""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    old = _stamp(now - datetime.timedelta(days=1))
    new = _stamp(now)
    _gen_dir(tmp_path, old)
    _gen_dir(tmp_path, new, marker=True)
    assert bv.newest_set(tmp_path).name == new


def test_newest_set_none_when_only_unsettled(tmp_path):
    import datetime

    _gen_dir(tmp_path, _stamp(datetime.datetime.now(datetime.UTC)))
    assert bv.newest_set(tmp_path) is None


def test_newest_set_unnamed_dir_needs_the_marker(tmp_path):
    """An unnamed dir is only a generation when it carries the completion
    marker — without one it cannot be aged *or* confirmed as a set, so it
    is not a candidate at all (#4297)."""
    assert bv.newest_set(tmp_path) is None
    d = _gen_dir(tmp_path, "scratch")
    assert bv.newest_set(tmp_path) is None
    (d / ".backup-complete").touch()
    assert bv.newest_set(tmp_path) == d


def test_newest_set_ignores_stray_non_generation_dirs(tmp_path):
    """#4297: a stray empty dir sorting after the timestamped names (the
    live ``wallets/`` dir) must not hijack newest_set — the nightly
    verify false-FAILed on it for days."""
    import datetime

    old = _stamp(datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1))
    _gen_dir(tmp_path, old)
    _gen_dir(tmp_path, "wallets")  # sorts last alphabetically, empty, unmarked
    _gen_dir(tmp_path, "tmp-scratch")
    assert bv.newest_set(tmp_path).name == old


def test_newest_set_min_age_override(tmp_path):
    """--settle-minutes widens/narrows the in-progress window."""
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    recent = _stamp(now - datetime.timedelta(minutes=30))
    _gen_dir(tmp_path, recent)
    # 30-minute-old set: in-progress under the 20m default? No — settled.
    assert bv.newest_set(tmp_path, min_age_minutes=45.0) is None
    assert bv.newest_set(tmp_path, min_age_minutes=20.0).name == recent


# ---------------------------------------------------------------------------
# #4091: generation age must not depend on the host timezone
# ---------------------------------------------------------------------------

import contextlib
import os
import time


@contextlib.contextmanager
def _tz(name: str):
    """Run a block under ``TZ=name`` and restore the previous zone after."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def _local_stamp(epoch: float) -> str:
    """The name aitbc-backup.sh would write at ``epoch`` — local ``date``."""
    return time.strftime("%Y%m%d_%H%M%S", time.localtime(epoch))


def test_age_hours_prefers_marker_mtime(tmp_path):
    """#4091: with the settle marker present, age comes from its mtime — the
    directory name (local time) cannot skew it negative or late."""
    d = _gen_dir(tmp_path, "20200101_000000", marker=True)
    marker = d / ".backup-complete"
    two_hours_ago = time.time() - 2 * 3600
    os.utime(marker, (two_hours_ago, two_hours_ago))
    age = bv._set_age_hours(d)
    assert age is not None
    assert 1.9 < age < 2.1


def test_age_hours_marker_under_non_utc_tz(tmp_path):
    """Same guarantee on a UTC+2 host — the live defect was a *negative*
    age_hours because the local-time name parsed as UTC lands in the
    future."""
    with _tz("Europe/Berlin"):
        d = _gen_dir(tmp_path, _local_stamp(time.time()), marker=True)
        age = bv._set_age_hours(d)
    assert age is not None
    assert -0.1 < age < 0.1


def test_age_hours_name_fallback_reads_local_time(tmp_path):
    """Pre-marker generations fall back to the name parse — which must read
    the timestamp in local time, matching how ``date`` wrote it."""
    with _tz("Europe/Berlin"):
        two_hours_ago = time.time() - 2 * 3600
        d = _gen_dir(tmp_path, _local_stamp(two_hours_ago))
        age = bv._set_age_hours(d)
    assert age is not None
    assert 1.9 < age < 2.1
