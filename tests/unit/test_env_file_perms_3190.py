"""#3190 — env files carrying secrets must never be world-readable.

AUDIT-SCR-SETUP-POSTGRES-ENV-FILES-WORLD-READABLE-ON-NON-HUB-ROLES-1:

``setup_postgresql_databases.sh`` created the coordinator-api/exchange/
wallet/blockchain-p2p env files with ``echo >>`` under root's umask
(0644), and ``setup.sh`` later appended JWT_SECRET to
``aitbc-coordinator-api.env``. The only chmod pass —
``ensure_service_env_files`` (setup.sh) / ``ensure_env_files``
(update.sh) — covers env files of LINKED units only, so on
follower/customer roles these four files escaped it entirely and stayed
world-readable with DB passwords and JWT_SECRET inside.

Fix shape:

* ``setup_postgresql_databases.sh`` sets ``umask 077`` and chmods 600
  every env file it writes (also tightening pre-existing 0644 files).
* ``setup.sh`` ``setup_credentials`` chmods 600 the coordinator-api and
  agent-coordinator env files it writes/touches.
* Both ensure-functions now sweep EVERY ``${AITBC_ETC_DIR}/*.env``
  (``chmod o-rwx``), except ``bootstrap.env`` — the documented PUBLIC
  follower bootstrap served at ``/agent/bootstrap.env``.
* ``deploy.sh`` chmods 600 the env files it creates (same genus).

All runs happen in tmp_path scratch trees — never real /etc, /var, or
systemd. ``chown`` is stubbed for the non-root test context.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP_SH = REPO / "scripts" / "deployment" / "setup.sh"
UPDATE_SH = REPO / "scripts" / "deployment" / "update.sh"
PG_SH = REPO / "scripts" / "deployment" / "setup_postgresql_databases.sh"
DEPLOY_SH = REPO / "scripts" / "deployment" / "deploy.sh"


def _run(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _other_bits(mode: int) -> int:
    return mode & 0o007


def _stub_chown(tmp_path: Path) -> Path:
    """Non-root test context: setup.sh chowns root:aitbc on secrets envs."""
    bindir = tmp_path / "stub-bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "chown"
    stub.write_text("#!/bin/bash\nexit 0\n")
    stub.chmod(0o755)
    return bindir


# ---------------------------------------------------------------------------
# Static pins — setup_postgresql_databases.sh
# ---------------------------------------------------------------------------


def test_pg_script_sets_umask_077_before_any_write():
    text = PG_SH.read_text()
    assert "\numask 077\n" in text or text.startswith("umask 077"), (
        "setup_postgresql_databases.sh must run under umask 077 so every env file it creates is 0600 regardless of role"
    )
    # The umask must precede the first env-file write helper usage.
    assert text.index("umask 077") < text.index("write_env_database_url()")


def test_pg_script_chmods_env_files_it_writes():
    text = PG_SH.read_text()
    for fn in ("write_env_database_url", "set_env_key"):
        start = text.index(f"{fn}() {{")
        end = text.index("\n}\n", start)
        body = text[start:end]
        assert "chmod 600" in body, f"{fn} must chmod 600 — umask alone does not tighten pre-existing 0644 files"


# ---------------------------------------------------------------------------
# Functional — setup.sh ensure_service_env_files sweeps ALL *.env
# ---------------------------------------------------------------------------


def _run_setup_ensure(
    tmp_path: Path, units: dict[str, str], preexisting: dict[str, str]
) -> tuple[Path, subprocess.CompletedProcess]:
    systemd_dir = tmp_path / "systemd"
    etc_dir = tmp_path / "etc-aitbc"
    systemd_dir.mkdir()
    etc_dir.mkdir()
    for name, body in units.items():
        (systemd_dir / name).write_text(body)
    for name, content in preexisting.items():
        p = etc_dir / name
        p.write_text(content)
        p.chmod(0o644)

    bindir = _stub_chown(tmp_path)
    script = f"""
        export PATH={bindir}:$PATH
        source {SETUP_SH}
        ensure_service_env_files
        exit $?
    """
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "AITBC_ROOT": str(REPO),
        "AITBC_SYSTEMD_DIR": str(systemd_dir),
        "AITBC_ETC_DIR": str(etc_dir),
    }
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    return etc_dir, result


def test_setup_ensure_sweeps_env_files_without_linked_units(tmp_path):
    """Follower/customer shape: the four secret env files exist but their
    units are NOT linked — the sweep must still strip other-class access."""
    etc_dir, result = _run_setup_ensure(
        tmp_path,
        # Only an unrelated follower unit is linked.
        {"aitbc-node-follower.service": "[Service]\nUser=aitbc\n"},
        preexisting={
            "aitbc-coordinator-api.env": "DATABASE_URL=postgresql://u:p@localhost/db\nJWT_SECRET=s3cr3t\n",
            "aitbc-exchange.env": "DATABASE_URL=postgresql://u:p@localhost/db\n",
            "aitbc-wallet.env": "DATABASE_URL=postgresql://u:p@localhost/db\n",
            "aitbc-blockchain-p2p.env": "MEMPOOL_DB_URL=postgresql+psycopg2://u:p@localhost/db\n",
            "aitbc-stray.env": "API_KEY=x\n",
            "bootstrap.env": "# public bootstrap\n",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr

    for name in (
        "aitbc-coordinator-api.env",
        "aitbc-exchange.env",
        "aitbc-wallet.env",
        "aitbc-blockchain-p2p.env",
        "aitbc-stray.env",
    ):
        f = etc_dir / name
        assert f.exists(), f"{name} missing"
        assert _other_bits(_mode(f)) == 0, f"{name} still world-accessible: {_mode(f):o}"
        # Content must be preserved — only perms change.
        assert "p@localhost" in f.read_text() or "s3cr3t" in f.read_text() or "API_KEY" in f.read_text()

    # bootstrap.env is the documented PUBLIC file — must stay readable.
    boot = etc_dir / "bootstrap.env"
    assert _other_bits(_mode(boot)) != 0, "bootstrap.env must remain world-readable (public bootstrap)"


def test_setup_ensure_still_creates_unit_env_0600(tmp_path):
    etc_dir, result = _run_setup_ensure(
        tmp_path,
        {"aitbc-foo.service": "[Service]\nUser=aitbc\n"},
        preexisting={},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    f = etc_dir / "aitbc-foo.env"
    assert f.exists()
    assert _mode(f) == 0o600


# ---------------------------------------------------------------------------
# Functional — update.sh ensure_env_files sweeps ALL *.env
# ---------------------------------------------------------------------------


def _run_update_ensure(
    tmp_path: Path, units: dict[str, str], preexisting: dict[str, str]
) -> tuple[Path, subprocess.CompletedProcess]:
    systemd_dir = tmp_path / "systemd"
    etc_dir = tmp_path / "etc-aitbc"
    systemd_dir.mkdir()
    etc_dir.mkdir()
    for name, body in units.items():
        (systemd_dir / name).write_text(body)
    for name, content in preexisting.items():
        p = etc_dir / name
        p.write_text(content)
        p.chmod(0o644)

    bindir = _stub_chown(tmp_path)
    script = f"""
        export PATH={bindir}:$PATH
        source {UPDATE_SH}
        ensure_env_files
        exit $?
    """
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "AITBC_ROOT": str(REPO),
        "AITBC_SYSTEMD_DIR": str(systemd_dir),
        "AITBC_ETC_DIR": str(etc_dir),
        "AITBC_NODE_ENV_FILE": str(etc_dir / "node.env"),
        "AITBC_BLOCKCHAIN_ENV_FILE": str(etc_dir / "blockchain.env"),
    }
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    return etc_dir, result


def test_update_ensure_sweeps_env_files_without_active_units(tmp_path):
    etc_dir, result = _run_update_ensure(
        tmp_path,
        {"aitbc-node-follower.service": "[Service]\nUser=aitbc\n"},
        preexisting={
            "aitbc-coordinator-api.env": "JWT_SECRET=s3cr3t\n",
            "aitbc-exchange.env": "DATABASE_URL=postgresql://u:p@localhost/db\n",
            "aitbc-wallet.env": "DATABASE_URL=postgresql://u:p@localhost/db\n",
            "aitbc-blockchain-p2p.env": "MEMPOOL_DB_URL=x\n",
            "bootstrap.env": "# public\n",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in (
        "aitbc-coordinator-api.env",
        "aitbc-exchange.env",
        "aitbc-wallet.env",
        "aitbc-blockchain-p2p.env",
    ):
        f = etc_dir / name
        assert _other_bits(_mode(f)) == 0, f"{name} still world-accessible: {_mode(f):o}"
    assert _other_bits(_mode(etc_dir / "bootstrap.env")) != 0


# ---------------------------------------------------------------------------
# Functional — setup.sh setup_credentials writes secret envs 0600
# ---------------------------------------------------------------------------


def test_setup_credentials_env_files_owner_only(tmp_path):
    """Pre-existing 0644 coordinator/agent env files must be tightened to
    0600 — the JWT_SECRET/DB-password appends must not sit world-readable."""
    etc_dir = tmp_path / "etc-aitbc"
    creds = etc_dir / "credentials"
    run_dir = tmp_path / "run" / "secrets"
    audit = tmp_path / "audit" / "secrets-audit.log"
    (creds).mkdir(parents=True)
    run_dir.mkdir(parents=True)
    audit.parent.mkdir(parents=True)

    # Pre-seed the credential files setup_credentials reads.
    for name in ("jwt_secret", "api_hash_secret", "secret_key", "keystore_password"):
        (creds / name).write_text("x" * 64 + "\n")

    # Pre-existing env files at the defective 0644.
    coord_env = etc_dir / "aitbc-coordinator-api.env"
    coord_env.write_text("DATABASE_URL=postgresql://u:p@localhost/db\n")
    coord_env.chmod(0o644)
    agent_env = etc_dir / "aitbc-agent-coordinator.env"
    agent_env.write_text("# placeholder\n")
    agent_env.chmod(0o644)

    bindir = _stub_chown(tmp_path)
    script = f"""
        export PATH={bindir}:$PATH
        source {SETUP_SH}
        setup_credentials
        exit $?
    """
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "AITBC_ROOT": str(REPO),
        "AITBC_ETC_DIR": str(etc_dir),
        "AITBC_RUN_DIR": str(tmp_path / "run"),
        "AITBC_CREDENTIALS_DIR": str(creds),
        "AITBC_SECRETS_RUN_DIR": str(run_dir),
        "AITBC_SECRETS_AUDIT_LOG": str(audit),
        "AITBC_BLOCKCHAIN_ENV": str(etc_dir / "blockchain.env"),
    }
    result = _run(script, env)
    assert result.returncode == 0, result.stdout + result.stderr

    assert _mode(coord_env) == 0o600, f"coordinator env mode {_mode(coord_env):o}"
    assert _mode(agent_env) == 0o600, f"agent-coordinator env mode {_mode(agent_env):o}"
    # Secrets actually landed in the files.
    assert "JWT_SECRET=" in coord_env.read_text()
    assert "DATABASE_URL=" in coord_env.read_text()


# ---------------------------------------------------------------------------
# Static pins — sweep presence + bootstrap.env exclusion + deploy.sh
# ---------------------------------------------------------------------------


def _func_body(text: str, name: str) -> str:
    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start)
    return text[start:end]


def test_both_ensure_functions_sweep_all_env_files():
    for path, fn in ((SETUP_SH, "ensure_service_env_files"), (UPDATE_SH, "ensure_env_files")):
        body = _func_body(path.read_text(), fn)
        assert "/*.env" in body, f"{fn} must glob every *.env under AITBC_ETC_DIR"
        assert "bootstrap.env" in body, f"{fn} must exempt the public bootstrap.env"
        assert "chmod o-rwx" in body


def test_deploy_sh_chmods_created_env_files():
    text = DEPLOY_SH.read_text()
    assert 'chmod 600 "$AITBC_ETC_DIR/node.env"' in text
    assert 'chmod 600 "$AITBC_ETC_DIR/blockchain.env"' in text
    assert 'chmod 600 "$AITBC_SECRETS_DIR/.env"' in text
