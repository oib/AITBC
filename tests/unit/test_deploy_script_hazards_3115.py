"""#3115 pins: deployment-script hazards.

MEDIUM-1 — deploy.sh and setup_postgresql_databases.sh must honor the
AITBC_ETC_DIR scratch override (the #892 genus): a pin run may never write
node.env/blockchain.env/credentials into live /etc/aitbc.

MEDIUM-2 — deploy.sh rollback must stop live aitbc-* systemd units; the old
`for service in aitbc-*` was a CWD pathname glob that matched nothing.

LOW-MEDIUM-3 — update.sh --require-backup turns the availability-first
backup degradation into an abort.

All runs happen in tmp_path scratch trees with stubbed systemctl — never
against real /etc, /run, or systemd.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEPLOY_SH = REPO / "scripts" / "deployment" / "deploy.sh"
UPDATE_SH = REPO / "scripts" / "deployment" / "update.sh"
PG_SH = REPO / "scripts" / "deployment" / "setup_postgresql_databases.sh"


def _run(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


# --- MEDIUM-1a: deploy.sh honors AITBC_ETC_DIR / AITBC_SECRETS_DIR ---------


def test_configure_environment_writes_only_under_overrides(tmp_path):
    repo = tmp_path / "repo"
    (repo / "examples").mkdir(parents=True)
    (repo / "examples" / "node.env.example").write_text("NODE_ENV=test\n")
    (repo / "examples" / "blockchain.env.example").write_text("# comment\nCHAIN_ID=x\n")
    etc = tmp_path / "etc-aitbc"
    secrets = tmp_path / "run-secrets"

    script = f"""
        source {DEPLOY_SH}
        REPO_ROOT={repo}
        AITBC_ETC_DIR={etc}
        AITBC_SECRETS_DIR={secrets}
        configure_environment
    """
    result = _run(script)
    assert result.returncode == 0, result.stdout + result.stderr
    node_env = (etc / "node.env").read_text()
    assert "NODE_ENV=test" in node_env
    # #4147: missing NODE_ID/P2P_NODE_ID are generated — validate-env.sh
    # requires them and refuses the shared literals.
    assert re.search(r"^NODE_ID=node-[0-9a-f]{32}$", node_env, re.M)
    assert re.search(r"^P2P_NODE_ID=node-[0-9a-f]{32}$", node_env, re.M)
    assert "CHAIN_ID=x" in (etc / "blockchain.env").read_text()
    assert (secrets / ".env").exists()


def test_deploy_sh_has_no_unscoped_etc_aitbc_writes():
    """Every literal /etc/aitbc in deploy.sh must sit behind the override."""
    text = DEPLOY_SH.read_text()
    # Allowed occurrences: the :-default assignment and comments only.
    offenders = []
    for i, line in enumerate(text.splitlines(), 1):
        if "/etc/aitbc" in line and "AITBC_ETC_DIR" not in line and not line.lstrip().startswith("#"):
            offenders.append((i, line.strip()))
    assert offenders == [], f"unscoped /etc/aitbc references: {offenders}"


# --- MEDIUM-1b: setup_postgresql_databases.sh honors AITBC_ETC_DIR ---------


def test_pg_script_dir_vars_follow_aitbc_etc_dir():
    text = PG_SH.read_text()
    assert 'CREDENTIALS_DIR="$AITBC_ETC_DIR/credentials"' in text
    assert 'ENV_DIR="$AITBC_ETC_DIR"' in text
    # No remaining hardcoded assignments to the live paths.
    assert 'CREDENTIALS_DIR="/etc/aitbc' not in text
    assert 'ENV_DIR="/etc/aitbc"' not in text


# --- MEDIUM-2: rollback stops live units via systemctl, not a glob ---------


def test_rollback_stops_running_aitbc_units(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "old-marker.txt").write_text("old\n")
    backup = tmp_path / "backups" / "backup_20260101_000000"
    backup.mkdir(parents=True)
    (backup / "old-marker.txt").write_text("restored\n")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "systemctl.log"
    fake = bindir / "systemctl"
    fake.write_text(
        "#!/bin/bash\n"
        f'echo "systemctl $*" >> "{log}"\n'
        'if [ "$1" = "list-units" ]; then\n'
        '  echo "aitbc-blockchain-node.service loaded active running AITBC"\n'
        '  echo "aitbc-wallet.service loaded active running AITBC"\n'
        '  echo "ssh.service loaded active running SSH"\n'
        "fi\n"
        "exit 0\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    script = f"""
        export PATH={bindir}:$PATH
        source {DEPLOY_SH}
        REPO_ROOT={repo}
        BACKUP_DIR={tmp_path / "backups"}
        check_root() {{ :; }}
        start_services() {{ :; }}
        ROLLBACK_ASSUME_YES=yes rollback_deployment
    """
    result = _run(script)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text()
    assert "systemctl stop aitbc-blockchain-node.service" in calls
    assert "systemctl stop aitbc-wallet.service" in calls
    assert "systemctl stop ssh.service" not in calls
    assert "systemctl stop aitbc-*" not in calls
    # tree actually restored
    assert (repo / "old-marker.txt").read_text() == "restored\n"


# --- LOW-MEDIUM-3: --require-backup aborts on backup failure ---------------


def test_require_backup_aborts_when_unit_missing(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemctl").write_text("#!/bin/bash\nexit 0\n")  # no units at all
    (bindir / "systemctl").chmod(0o755)

    script = f"""
        export PATH={bindir}:$PATH
        source {UPDATE_SH}
        LINK_SYSTEMD_SCRIPT=/nonexistent
        REQUIRE_BACKUP=true
        run_pre_update_backup
    """
    result = _run(script)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "no pre-update backup possible" in result.stderr


def test_require_backup_unset_still_degrades_to_warning(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemctl").write_text("#!/bin/bash\nexit 0\n")
    (bindir / "systemctl").chmod(0o755)

    script = f"""
        export PATH={bindir}:$PATH
        source {UPDATE_SH}
        LINK_SYSTEMD_SCRIPT=/nonexistent
        run_pre_update_backup
    """
    result = _run(script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no pre-update backup possible" in result.stderr


def test_require_backup_flag_parses():
    text = UPDATE_SH.read_text()
    assert "--require-backup) REQUIRE_BACKUP=true" in text
