"""Pins for #5098: the nightly backup must cover the ops-signer ledger and audit log.

The ledger lives in the root-only state dir /var/lib/aitbc-ops-signer (#3496 —
deliberately outside the aitbc-writable /var/lib/aitbc tree), so the svc sweep
never sees it. The audit log path is deployment-configured (OPS_AUDIT_LOG in the
unit env file) and can sit anywhere — on the fleet it is a .log under
/var/lib/aitbc, which the *.db sweep never matches either. Both artifacts are
the cap/dedupe/audit record for the signing path: losing them in a restore
resets the daily cap, erases the #2827/#3491 dedupe rows, and removes the audit
trail.
"""

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")

import importlib.util as _ilu

_spec = _ilu.spec_from_file_location("test_aitbc_backup", Path(__file__).parent / "test_aitbc_backup.py")
_tab = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_tab)
_run = _tab._run
_log = _tab._log
env = _tab.env  # fixture reuse — the decorated object carries its pytest registration


def _sqlite3_backup_stub(env: SimpleNamespace) -> None:
    """The shared harness stub answers `.dump` on stdout but never writes the
    `.backup 'PATH'` target — a svc leg against it retries forever. This one
    handles both: prints the dump payload AND materializes the backup target."""
    bin_dir = Path(env.env["PATH"].split(":")[0])
    body = r"""#!/bin/sh
for a in "$@"; do
  case "$a" in
    .backup\ *)
      dest=$(printf '%s' "$a" | sed -n "s/^\.backup '\(.*\)'$/\1/p")
      [ -n "$dest" ] && seq 1 50000 > "$dest";;
  esac
done
seq 1 50000
"""
    # the case pattern needs a literal backslash-space escape in the shell
    # source; written without python string math above
    (bin_dir / "sqlite3").write_text(body)
    (bin_dir / "sqlite3").chmod(0o755)


def _ops_signer_state(env: SimpleNamespace, audit_inside: bool = False) -> tuple[Path, Path]:
    """A scratch ops-signer deployment: ledger in its own root-only-style state
    dir, audit log at the env-file-configured path — mirroring the fleet, where
    the audit log sits outside every backed tree."""
    _sqlite3_backup_stub(env)
    state = env.tmp / "aitbc-ops-signer"
    state.mkdir()
    (state / "ledger.db").write_bytes(b"ledger")
    audit = env.tmp / "ops-signer-audit.log"
    audit.write_text("audit-line\n")
    etc = Path(env.env["ETC_AITBC_DIR"])
    (etc / "ops-signer.env").write_text(f"OPS_LEDGER_PATH={state}/ledger.db\nOPS_AUDIT_LOG={audit}\n")
    return state, audit


def test_backup_includes_ops_signer_ledger(env):  # noqa: F811
    """The cap/dedupe ledger must reach the snapshot as a svc_* artifact —
    the svc_ prefix is what backup-verify.py discovers and opens as sqlite."""
    state, _audit = _ops_signer_state(env)
    r = _run(env, BACKUP_OPS_SIGNER_STATE_DIR=str(state))
    assert r.returncode == 0
    snaps = [d for d in env.base.iterdir() if d.is_dir()]
    assert len(snaps) == 1
    names = {p.name for p in snaps[0].iterdir()}
    assert any(n.startswith("svc_") and "ops-signer" in n and "ledger" in n for n in names), (
        f"no svc_* ops-signer ledger artifact in snapshot: {sorted(names)}"
    )


def test_backup_includes_ops_signer_audit_log(env):  # noqa: F811
    """The audit trail must reach the snapshot even though its path is
    deployment-configured — resolved from the unit env file, not hardcoded."""
    state, audit = _ops_signer_state(env)
    r = _run(env, BACKUP_OPS_SIGNER_STATE_DIR=str(state))
    assert r.returncode == 0
    snaps = [d for d in env.base.iterdir() if d.is_dir()]
    assert len(snaps) == 1
    names = {p.name for p in snaps[0].iterdir()}
    assert any("ops-signer" in n and "audit" in n for n in names), f"no ops-signer audit artifact in snapshot: {sorted(names)}"


def test_backup_ops_signer_audit_path_comes_from_env_file(env):  # noqa: F811
    """If the env file moves the audit log, the backup follows the env file —
    a hardcoded path would silently back up nothing (or the wrong file) on
    deployments that override it, which the fleet does."""
    state, _audit = _ops_signer_state(env)
    moved = env.tmp / "custom" / "deep" / "audit.log"
    moved.parent.mkdir(parents=True)
    moved.write_text("custom-audit\n")
    etc = Path(env.env["ETC_AITBC_DIR"])
    (etc / "ops-signer.env").write_text(f"OPS_LEDGER_PATH={state}/ledger.db\nOPS_AUDIT_LOG={moved}\n")
    r = _run(env, BACKUP_OPS_SIGNER_STATE_DIR=str(state))
    assert r.returncode == 0
    snaps = [d for d in env.base.iterdir() if d.is_dir()]
    names = {p.name for p in snaps[0].iterdir()}
    assert any("audit" in n for n in names), f"audit artifact missing: {sorted(names)}"


def test_backup_ops_signer_absent_deployment_is_not_an_error(env):  # noqa: F811
    """Hosts without the ops-signer (most of the fleet) must not fail or
    noise the run: no env file, no state dir — the leg skips quietly."""
    r = _run(env, BACKUP_OPS_SIGNER_STATE_DIR=str(env.tmp / "no-ops-signer"))
    assert r.returncode == 0
    assert "ops-signer" not in _log(env) or "skipping" in _log(env).lower() or "absent" in _log(env).lower()
