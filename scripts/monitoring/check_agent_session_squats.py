#!/usr/bin/env python3
"""Agent-session squatting watch (#5167 companion — implementation-local,
needs no activation height).

Reads the chain database's ``agent_spend_session`` table read-only and
reports every unrevoked session whose ``agent_address`` canonically matches a
deployment service account. Pre-rung such a grant binds its victim on the
spot (the audit's escrow freeze); post-rung it is inert until consent — but
a service account has no operator keyring of its own, so nobody would ever
legitimately accept on its behalf either, and a consent appearing for one is
itself the incident to page. Either way zero legitimate rows exist, so any
row is worth the alert.

Scheduling (#5263): the watch RUNS REGULARLY — a tripwire nobody runs is
worthless, which was the audit's third leg. aitbc-ops ships
``aitbc-agent-session-squats.service``/``.timer`` (scripts/monitoring): the
oneshot's nonzero exit pages through the fleet-wide AitbcSystemdUnitFailed
alert, no extra wiring; the timer runs it on an hourly jittered calendar
with the deployment's service accounts in AGENT_SESSION_WATCH_ADDRESSES.

Usage:
    check_agent_session_squats.py
    AGENT_SESSION_WATCH_ADDRESSES=0xabc...,0xdef... check_agent_session_squats.py

Exit 0: no watch-listed address is session-bound. Exit 1: a squat row
exists, the database is unreadable, or no watchlist is configured —
visibility lost is a failure, never a pass.

Inputs (env):
    AGENT_SESSION_WATCH_ADDRESSES  comma-separated service-account addresses
                                   (deployment configuration — the chain
                                   cannot enumerate them, which is the point
                                   of the audit note).
    AGENT_SESSION_WATCH_FILE       optional file, one address per line
                                   (combined with the env list).
    CHAIN_DB                       chain database path — test harnesses MUST
                                   override this, never the real fleet state.
    CHAIN_ID                       chain id filter (default: every chain id
                                   present in the table).
"""

from __future__ import annotations

import os
import sqlite3
import sys

DEFAULT_DB = "/var/lib/aitbc/data/bc-2/chain.db"


def _canonical(addr: str) -> str | None:
    """Lower-cased bare hex body — EVM case/presentation is not identity.
    Returns None for malformed input so a typo'd watch entry cannot silently
    match nothing (it fails the run instead, below)."""
    a = addr.strip().lower()
    if a.startswith("0x"):
        a = a[2:]
    if len(a) == 40 and all(c in "0123456789abcdef" for c in a):
        return a
    return None


def _fail(msg: str) -> None:
    print(f"agent-session-squats: FAIL: {msg}", file=sys.stderr)


def _load_watchlist() -> tuple[set[str], str | None]:
    """Read the watch entries from env/file. Returns (canonical set, error):
    a malformed entry or an unreadable file is an error, never a silent pass."""
    entries = [e for e in os.environ.get("AGENT_SESSION_WATCH_ADDRESSES", "").split(",") if e.strip()]
    watch_file = os.environ.get("AGENT_SESSION_WATCH_FILE", "")
    if watch_file:
        try:
            with open(watch_file) as fh:
                entries.extend(line.strip() for line in fh if line.strip() and not line.strip().startswith("#"))
        except OSError as exc:
            return set(), f"watch file {watch_file} unreadable ({exc}) — visibility lost"
    watch: set[str] = set()
    malformed: list[str] = []
    for entry in entries:
        canon = _canonical(entry)
        if canon is None:
            malformed.append(entry.strip())
        else:
            watch.add(canon)
    if malformed:
        return set(), f"malformed watch entries {malformed} — fix the watchlist, visibility unknown"
    if not watch:
        return set(), "no watchlist configured (AGENT_SESSION_WATCH_ADDRESSES/AGENT_SESSION_WATCH_FILE) — visibility unknown"
    return watch, None


def _read_open_sessions(chain_db: str) -> tuple[list[tuple], str | None]:
    """Read-only open — deliberately WITHOUT ``immutable=1`` (#5263): the
    immutable flag tells sqlite the file cannot change, which suppresses
    write-ahead-log recovery, and on a running node new entries sit in the
    WAL until a checkpoint. The scanner then sees a snapshot of the past
    and answers ok over rows it never saw — exactly backwards for a
    tripwire. A plain read-only open is what any ordinary reader gets:
    WAL-resident rows included, never creating, writing or checkpointing
    anything.

    A database without the table predates v21 and simply has no sessions —
    but that verdict must come from a schema probe, not from swallowing
    the query error: "file is not a database" raises the same
    ``sqlite3.Error`` family, and the broad catch answered ok over garbage
    input (the audit's row 3). Probe the schema first; a probe failure is
    visibility lost, a missing table is legitimately zero sessions."""
    if not os.path.isfile(chain_db):
        return [], f"chain database {chain_db} unreadable — visibility lost"
    try:
        conn = sqlite3.connect(f"file:{chain_db}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return [], f"chain database {chain_db} unopenable ({exc}) — visibility lost"
    try:
        try:
            probe = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_spend_session'"
            ).fetchone()
        except sqlite3.Error as exc:
            return [], f"chain database {chain_db} not readable as a database ({exc}) — visibility lost"
        if probe is None:
            return [], None
        try:
            rows = conn.execute(
                "SELECT chain_id, session_id, owner_address, agent_address FROM agent_spend_session WHERE revoked_height IS NULL"
            ).fetchall()
        except sqlite3.Error as exc:
            return [], f"chain database {chain_db} session table unreadable ({exc}) — visibility lost"
    finally:
        conn.close()
    return rows, None


def main() -> int:
    chain_db = os.environ.get("CHAIN_DB", DEFAULT_DB)
    chain_id = os.environ.get("CHAIN_ID", "")

    watch, error = _load_watchlist()
    if error is not None:
        _fail(error)
        return 1

    rows, error = _read_open_sessions(chain_db)
    if error is not None:
        _fail(error)
        return 1

    hits = 0
    for chain, session_id, owner, agent in rows:
        if chain_id and chain != chain_id:
            continue
        canon = _canonical(str(agent or ""))
        if canon is not None and canon in watch:
            _fail(
                f"service account 0x{canon} is session-bound on {chain} "
                f"(session {session_id}, owner {owner}) — investigate the grant; "
                "post-rung it is inert until a consent exists, pre-rung it binds outright"
            )
            hits += 1

    if hits:
        return 1
    print("agent-session-squats: ok: no watch-listed service account is session-bound")
    return 0


if __name__ == "__main__":
    sys.exit(main())
