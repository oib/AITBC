"""#5167 companion pins — the service-account squatting watch.

The audit's operational gap: "nothing in the code outside the chain module
lists sessions, warns about them or lifts them". The scanner is
implementation-local (no activation height needed): any unrevoked session
binding a watch-listed deployment service account fails the run, visibility
lost fails the run, and a clean scan passes. Pins drive it against scratch
databases — never real fleet state.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "monitoring" / "check_agent_session_squats.py"

SERVICE = "0x52917d68ae08046c8CC90E7f0cD158Bf182b0249"  # the stake escrow shape
OWNER = "0x1111111111111111111111111111111111111111"
VICTIM = "0x2222222222222222222222222222222222222222"


def _db(tmp_path, rows):
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE agent_spend_session (chain_id TEXT, session_id TEXT, owner_address TEXT, agent_address TEXT, revoked_height INTEGER)"
    )
    conn.executemany("INSERT INTO agent_spend_session VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return db


def _run(db, **env):
    full_env = dict(os.environ)
    full_env.pop("AGENT_SESSION_WATCH_ADDRESSES", None)
    full_env.pop("AGENT_SESSION_WATCH_FILE", None)
    full_env.pop("CHAIN_DB", None)
    full_env.update({k: v for k, v in env.items() if v is not None})
    return subprocess.run(
        ["python3", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=full_env,
        timeout=30,
    )


def test_squat_row_fails_the_run(tmp_path):
    db = _db(tmp_path, [("bc-2", "sess-1", OWNER, SERVICE, None)])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 1
    assert "sess-1" in r.stderr
    assert "session-bound" in r.stderr


def test_case_and_presentation_never_hide_a_squat(tmp_path):
    """The db row may carry any case form; the watch entry likewise."""
    db = _db(tmp_path, [("bc-2", "sess-1", OWNER, SERVICE.lower(), None)])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE.upper().replace("0X", "0x"))
    assert r.returncode == 1, f"case-variant squat must still match: {r.stderr} {r.stdout}"


def test_revoked_row_does_not_alert(tmp_path):
    db = _db(tmp_path, [("bc-2", "sess-1", OWNER, SERVICE, 12345)])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 0, r.stderr


def test_unwatched_victim_does_not_alert(tmp_path):
    db = _db(tmp_path, [("bc-2", "sess-1", OWNER, VICTIM, None)])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 0, r.stderr


def test_clean_db_passes(tmp_path):
    db = _db(tmp_path, [])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 0
    assert "ok" in r.stdout


def test_missing_watchlist_fails_closed(tmp_path):
    db = _db(tmp_path, [])
    r = _run(db, CHAIN_DB=str(db))
    assert r.returncode == 1
    assert "watchlist" in r.stderr


def test_malformed_watch_entry_fails_closed(tmp_path):
    """A typo'd entry must not silently match nothing — visibility unknown."""
    db = _db(tmp_path, [])
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_ADDRESSES="not-an-address")
    assert r.returncode == 1
    assert "malformed" in r.stderr


def test_missing_db_fails_closed(tmp_path, tmp_path_factory):
    r = _run(None, CHAIN_DB=str(tmp_path / "nonexistent.db"), AGENT_SESSION_WATCH_ADDRESSES=SERVICE)
    assert r.returncode == 1
    assert "unreadable" in r.stderr


def test_watch_file_entries_combine(tmp_path):
    db = _db(tmp_path, [("bc-2", "sess-9", OWNER, SERVICE, None)])
    wf = tmp_path / "watch.txt"
    wf.write_text(f"# service accounts\n{SERVICE}\n")
    r = _run(db, CHAIN_DB=str(db), AGENT_SESSION_WATCH_FILE=str(wf))
    assert r.returncode == 1
    assert "sess-9" in r.stderr
