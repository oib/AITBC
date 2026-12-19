"""#4883 / GitHub audit F-03 — ``c4756fkrepair01`` must preserve SQLite triggers.

``d38eb9f3a80b``'s buggy rename path (pre-``6ec79a405e``, no
``PRAGMA legacy_alter_table``) left ``agent_reward_profiles`` with a
dangling ``REFERENCES "agent_reputation_old"``. ``c4756fkrepair01``
rebuilds that table — and its rename-and-recreate dropped every user
trigger bound to it (triggers follow the rename onto the
``_aitbc_fkrepair_*`` table and are dropped with it).

These tests build a scratch DB in the exact post-buggy-migration state —
the real migration chain executed with the pre-fix ``d38eb9f3a80b``
revision extracted from git history — then run the repair revision and
pin trigger survival, trigger firing, clean ``foreign_key_check``, row
preservation, and downgrade/re-upgrade. Everything runs on ``tmp_path``
files; live ``/var`` databases are never touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from .test_migrations import REPO_ROOT, _COORDINATOR_ROOT, _run_alembic

# The commit that added PRAGMA legacy_alter_table to d38eb9f3a80b; its parent
# carries the buggy revision byte-for-byte as it ran on affected databases.
_BUGGY_D38_PARENT = "6ec79a405e^"
_BUGGY_FILE = "apps/coordinator-api/alembic/versions/d38eb9f3a80b_drop_incorrect_reputation_foreign_keys.py"

_AUDIT_TABLE_SQL = """
CREATE TABLE trigger_audit_log (
    id INTEGER PRIMARY KEY,
    profile_id VARCHAR NOT NULL,
    noted_at DATETIME NOT NULL
)
"""
_TRIGGER_SQL = """
CREATE TRIGGER trg_reward_profiles_audit
AFTER INSERT ON agent_reward_profiles
BEGIN
    INSERT INTO trigger_audit_log (profile_id, noted_at)
    VALUES (NEW.id, datetime('now'));
END
"""

# agent_reward_profiles.agent_id REFERENCES agent_reputation.id — the repair
# restores that clause, so fixture rows need matching parents for fk_check.
_REPUTATION_ROW = """
INSERT INTO agent_reputation (
    id, agent_id, trust_score, reputation_level, performance_rating,
    reliability_score, community_rating, total_earnings, transaction_count,
    success_rate, dispute_count, dispute_won_count, jobs_completed,
    jobs_failed, average_response_time, uptime_percentage,
    community_contributions, geographic_region, aggregated_score,
    chain_count, consistency_score, created_at, updated_at, last_activity
) VALUES (
    :id, :agent_id, 0, 'BRONZE', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    'test', 0, 0, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:00'
)
"""

# agent_reward_profiles NOT NULL columns at a3e7c15b8d94-era schema; the
# current_tier enum accepts these literals.
_PROFILE_ROW = """
INSERT INTO agent_reward_profiles (
    id, agent_id, current_tier, tier_progress, base_earnings, bonus_earnings,
    total_earnings, lifetime_earnings, performance_score, loyalty_score,
    referral_count, community_contributions, rewards_distributed,
    current_streak, longest_streak, created_at, updated_at, last_activity
) VALUES (
    :id, :agent_id, 'BRONZE', 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:00'
)
"""


def _buggy_script_tree(tmp_path: Path) -> Path:
    """Copy the alembic script tree and swap in the pre-#4756 d38eb9f3a80b.

    ``script_location`` is resolved against the process cwd, not the ini's
    directory, so it is rewritten to an absolute path — otherwise the run
    silently uses the checkout's fixed script tree.
    """
    ini = tmp_path / "alembic.ini"
    shutil.copy(_COORDINATOR_ROOT / "alembic.ini", ini)
    script_dir = tmp_path / "alembic"
    shutil.copytree(_COORDINATOR_ROOT / "alembic", script_dir)
    ini.write_text(ini.read_text().replace("script_location = alembic", f"script_location = {script_dir}"))

    buggy = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{_BUGGY_D38_PARENT}:{_BUGGY_FILE}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    target = script_dir / "versions" / "d38eb9f3a80b_drop_incorrect_reputation_foreign_keys.py"
    assert "legacy_alter_table" not in buggy, "git show did not return the pre-fix revision"
    target.write_text(buggy)
    return ini


def _run_alembic_ini(ini: Path, tmp_path: Path, *args: str, db_name: str = "test_migrations.db") -> None:
    """``_run_alembic`` variant that selects the ini (buggy script tree)."""
    db_path = tmp_path / db_name
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_path}"
    env["PYTHONPATH"] = f"{_COORDINATOR_ROOT / 'src'}:{REPO_ROOT}"
    env.setdefault("AUDIT_LOG_DIR", str(tmp_path / "audit"))
    env.setdefault("TEST_MODE", "true")
    env.setdefault("AITBC_TEST_SQLITE_NOSYNC", "1")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        cwd=_COORDINATOR_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (exit {result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def _sqlite_master(db_path: Path, kind: str, name: str) -> str | None:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            return conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type=:k AND name=:n"), {"k": kind, "n": name}
            ).scalar()
    finally:
        engine.dispose()


def _scalar(db_path: Path, sql: str, **params: object) -> object:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            return conn.execute(text(sql), params).scalar()
    finally:
        engine.dispose()


@pytest.mark.slow
@pytest.mark.timeout(900)
def test_fkrepair_preserves_triggers_on_prod_shaped_db(tmp_path: Path) -> None:
    db_path = tmp_path / "test_migrations.db"

    # 1. Real chain through d38eb9f3a80b, but with the buggy revision — the
    #    exact state databases that upgraded before 6ec79a405e are in.
    buggy_ini = _buggy_script_tree(tmp_path)
    _run_alembic_ini(buggy_ini, tmp_path, "upgrade", "d38eb9f3a80b")

    corrupted = _sqlite_master(db_path, "table", "agent_reward_profiles")
    assert corrupted is not None and 'REFERENCES "agent_reputation_old"' in corrupted, (
        f"fixture did not reproduce the #4756 corruption:\n{corrupted}"
    )

    # 2. Prod-shaped extras that predate the repair: an audit table plus a
    #    user trigger on the table the repair will rebuild, and two rows.
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(_AUDIT_TABLE_SQL))
        conn.execute(text(_TRIGGER_SQL))
        for profile_id in ("prof-1", "prof-2"):
            conn.execute(text(_REPUTATION_ROW), {"id": f"agent-{profile_id}", "agent_id": f"miner-{profile_id}"})
            conn.execute(text(_PROFILE_ROW), {"id": profile_id, "agent_id": f"agent-{profile_id}"})
    engine.dispose()

    # Sanity: the trigger fires before the repair.
    assert _scalar(db_path, "SELECT COUNT(*) FROM trigger_audit_log") == 2

    # 3. Stamp past the intermediate revisions and run only the repair —
    #    alembic_version=b6f2payuniq001 is c4756fkrepair01's direct parent.
    _run_alembic(tmp_path, "stamp", "b6f2payuniq001")
    _run_alembic(tmp_path, "upgrade", "c4756fkrepair01")

    # 4. The dangling reference is repaired …
    repaired = _sqlite_master(db_path, "table", "agent_reward_profiles")
    assert repaired is not None
    assert "agent_reputation_old" not in repaired, f"dangling reference survived:\n{repaired}"
    assert 'REFERENCES "agent_reputation"' in repaired, f"FK target not restored:\n{repaired}"

    # … rows survived the rebuild …
    assert _scalar(db_path, "SELECT COUNT(*) FROM agent_reward_profiles") == 2

    # … fk_check is clean …
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        fk_violations = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
    engine.dispose()
    assert fk_violations == [], f"foreign_key_check violations: {fk_violations}"

    # … and the trigger survived, still bound to agent_reward_profiles.
    trigger_sql = _sqlite_master(db_path, "trigger", "trg_reward_profiles_audit")
    assert trigger_sql is not None, "trigger was dropped by the FK-repair rebuild"
    assert "ON agent_reward_profiles" in trigger_sql

    # 5. The restored trigger still fires on new rows.
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(_REPUTATION_ROW), {"id": "agent-prof-3", "agent_id": "miner-prof-3"})
        conn.execute(text(_PROFILE_ROW), {"id": "prof-3", "agent_id": "agent-prof-3"})
    engine.dispose()
    assert _scalar(db_path, "SELECT COUNT(*) FROM trigger_audit_log") == 3

    # 6. downgrade/re-upgrade: c4756fkrepair01's downgrade is a deliberate
    #    no-op; re-upgrade must leave trigger, rows, and fk_check intact.
    _run_alembic(tmp_path, "downgrade", "-1")
    _run_alembic(tmp_path, "upgrade", "c4756fkrepair01")
    assert _sqlite_master(db_path, "trigger", "trg_reward_profiles_audit") is not None
    assert _scalar(db_path, "SELECT COUNT(*) FROM agent_reward_profiles") == 3
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
    engine.dispose()
