"""#5263 pins — the squat watch must see a running node's data and must
never answer "ok" when it could not read.

The audit's matrix:

1. A squat row that lives only in the write-ahead log — the normal shape
   on a running node, where new entries sit in the WAL until a checkpoint
   — is invisible to the scanner's ``immutable=1`` open. immutable tells
   sqlite the file cannot change, which means no WAL recovery: the row
   does not exist as far as the scan is concerned. Exit 0, "ok" — exactly
   backwards for a security tripwire.

2. A path that is not a database at all answers "ok" too: the lazy
   connect succeeds, the query raises "file is not a database", and the
   broad ``except sqlite3.Error`` written for the pre-v21 no-table case
   swallows it into zero rows.

The repair: plain read-only open (WAL-visible, as any ordinary reader
sees it) and a schema probe that separates "the table genuinely does not
exist" (a pre-v21 database — legitimately zero sessions) from every
other failure (visibility lost — the run must fail).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "monitoring" / "check_agent_session_squats.py"

SERVICE = "0x52917d68ae08046c8CC90E7f0cD158Bf182b0249"
OWNER = "0x1111111111111111111111111111111111111111"


def _run(**env):
    full_env = dict(os.environ)
    for key in ("AGENT_SESSION_WATCH_ADDRESSES", "AGENT_SESSION_WATCH_FILE", "CHAIN_DB"):
        full_env.pop(key, None)
    full_env.update(env)
    return subprocess.run(
        ["python3", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=full_env,
        timeout=30,
    )


def test_p1_wal_resident_squat_row_is_seen(tmp_path):
    """The audit's row 2 verbatim: the writer holds the database open with
    the squat row committed but not yet checkpointed — the running-node
    shape. The scan must report the row."""
    db = tmp_path / "chain.db"
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute(
        "CREATE TABLE agent_spend_session (chain_id TEXT, session_id TEXT, owner_address TEXT, agent_address TEXT, revoked_height INTEGER)"
    )
    writer.execute("INSERT INTO agent_spend_session VALUES ('bc-2', 'sess-wal', ?, ?, NULL)", (OWNER, SERVICE))
    writer.commit()
    # the writer stays open — no checkpoint has run; the row lives in the
    # write-ahead file only, exactly as on a running node.
    try:
        wal = Path(str(db) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0, "test setup: the row must be WAL-resident"
        r = _run(CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
        assert r.returncode == 1, (
            f"a WAL-resident squat row is invisible — the running-node case blind: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"
        )
        assert "sess-wal" in r.stderr
    finally:
        writer.close()


def test_p2_not_a_database_fails_the_run(tmp_path):
    """The audit's row 3 verbatim: a path that is not a database file must
    never answer ok — visibility lost is a failure."""
    garbage = tmp_path / "chain.db"
    garbage.write_bytes(b"this is not a sqlite database at all" * 4)
    r = _run(CHAIN_DB=str(garbage), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 1, f"garbage input answered ok: {r.stdout!r}"
    assert "ok" not in r.stdout.lower() or "FAIL" in r.stderr


def test_p3_missing_table_is_legitimately_empty(tmp_path):
    """Control: a pre-v21 database — readable, genuinely without the table —
    is a clean scan, not an error. The schema probe must separate this
    from the unreadable case."""
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE something_else (id TEXT)")
    conn.commit()
    conn.close()
    r = _run(CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 0, f"a pre-v21 database must scan clean: {r.stderr}"
    assert "ok" in r.stdout


def test_p4_checkpointed_squat_row_still_seen(tmp_path):
    """Control: the pre-fix visible case must stay visible — a checkpointed
    squat row fails the run exactly as before."""
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE agent_spend_session (chain_id TEXT, session_id TEXT, owner_address TEXT, agent_address TEXT, revoked_height INTEGER)"
    )
    conn.execute("INSERT INTO agent_spend_session VALUES ('bc-2', 'sess-main', ?, ?, NULL)", (OWNER, SERVICE))
    conn.commit()
    conn.close()
    r = _run(CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 1
    assert "sess-main" in r.stderr


def test_p5_empty_wal_mode_db_passes(tmp_path):
    """Control: a clean WAL-mode database with no squat rows passes."""
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE agent_spend_session (chain_id TEXT, session_id TEXT, owner_address TEXT, agent_address TEXT, revoked_height INTEGER)"
    )
    conn.commit()
    conn.close()
    r = _run(CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 0, r.stderr
