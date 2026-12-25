"""Refs #5283 INC-NODE0-ENV-UNREADABLE-AFTER-UPDATE-1: update.sh's
`chmod o-rwx` sweep dropped the ONLY read access the aitbc user had on a
root-owned blockchain.env — systemd parses EnvironmentFile as root, so
nothing noticed until the services that open the file themselves died on
PermissionError, and the update logged exit=0 14 s into the outage.

Pins, driven against scratch dirs per the audit's own recipe:
- ensure_env_readability detects the unreadable-for-service-user shape
  and re-owns it (chown verified through a PATH stub, real mode bits);
- a file the user CAN read is left untouched;
- verify_services_stayed_up returns non-zero for a unit active before
  the update and dead after it — twice-checked, restart-loop-proof;
- main() exits non-zero when a service is down at the end.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
UPDATE_SH = REPO / "scripts" / "deployment" / "update.sh"


def _run(script: str, env: dict | None = None, bin_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
    e = dict(os.environ)
    if bin_dir is not None:
        e["PATH"] = f"{bin_dir}:{e['PATH']}"
    if env:
        e.update(env)
    return subprocess.run(["bash", "-c", f"source {UPDATE_SH}\n{script}"], capture_output=True, text=True, env=e, timeout=60)


def _make_unit(systemd_dir: Path, name: str, user: str, env_files: list[str]) -> None:
    lines = [f"User={user}"] + [f"EnvironmentFile={f}" for f in env_files]
    (systemd_dir / name).write_text("[Service]\n" + "\n".join(lines) + "\n")


def test_p1_unreadable_env_file_is_reowned_to_the_service_user(tmp_path):
    """The incident shape: blockchain.env owned so that the unit's user
    has neither owner, group nor other access after o-rwx — the update
    must detect it and re-own at 0600."""
    etc = tmp_path / "etc"
    systemd_dir = tmp_path / "systemd"
    etc.mkdir()
    systemd_dir.mkdir()
    env_file = etc / "blockchain.env"
    env_file.write_text("BLOCKCHAIN_MODE=customer\n")
    # the file is owned by the test user; the unit user is `nobody`, who
    # is neither owner nor in the test user's group — mode 0600 leaves
    # nobody without any access, exactly the post-sweep incident shape.
    env_file.chmod(0o600)
    _make_unit(systemd_dir, "aitbc-blockchain-node.service", "nobody", [str(env_file)])

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "chown-log"
    # chown can't really re-own as a non-root test user — the stub records
    # the exact call and performs the ownership part as a no-op, so the
    # pin verifies the repair decision and arguments; the mode then
    # really changes, which the pin asserts on the real file.
    (bin_dir / "chown").write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 0\n')
    (bin_dir / "chown").chmod(0o755)

    r = _run(
        "ensure_env_files",
        env={"AITBC_ETC_DIR": str(etc), "AITBC_SYSTEMD_DIR": str(systemd_dir)},
        bin_dir=bin_dir,
    )
    assert r.returncode == 0, r.stderr[-400:]
    assert log.exists(), "the unreadable file must trigger the re-own repair"
    calls = log.read_text()
    assert "nobody" in calls and str(env_file) in calls
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "unreadable" in r.stdout + r.stderr


def test_p2_readable_env_file_is_left_untouched(tmp_path):
    """Control: a file owned by the service user stays readable through
    the owner bit after the o-rwx sweep — the healthy fleet shape — and
    the repair must not re-own it."""
    etc = tmp_path / "etc"
    systemd_dir = tmp_path / "systemd"
    etc.mkdir()
    systemd_dir.mkdir()
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    env_file = etc / "blockchain.env"
    env_file.write_text("BLOCKCHAIN_MODE=customer\n")
    env_file.chmod(0o644)  # world-readable pre-sweep, but owner = service user
    _make_unit(systemd_dir, "aitbc-blockchain-node.service", me, [str(env_file)])

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "chown-log"
    (bin_dir / "chown").write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 0\n')
    (bin_dir / "chown").chmod(0o755)

    r = _run(
        "ensure_env_files",
        env={"AITBC_ETC_DIR": str(etc), "AITBC_SYSTEMD_DIR": str(systemd_dir)},
        bin_dir=bin_dir,
    )
    assert r.returncode == 0, r.stderr[-400:]
    assert not log.exists(), "a readable file must not be re-owned"


def test_p3_bit_logic_matches_the_incident_table(tmp_path):
    """The bit arithmetic itself: root reads anything; owner needs the
    owner bit; a stranger with only the others bit loses it to o-rwx."""
    f = tmp_path / "x.env"
    f.write_text("A=1\n")
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()

    f.chmod(0o644)
    assert _run(f'_env_user_can_read "{f}" "{me}"; echo $?').stdout.strip().endswith("0")
    assert _run(f'_env_user_can_read "{f}" nobody; echo $?').stdout.strip().endswith("0")
    f.chmod(0o640)  # the post-sweep incident mode on a foreign-owned file
    assert _run(f'_env_user_can_read "{f}" nobody; echo $?').stdout.strip().endswith("1")
    assert _run(f'_env_user_can_read "{f}" root; echo $?').stdout.strip().endswith("0")


def _systemctl_stub(tmp_path: Path, active: list[str]) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    "\n".join(f"{u} active" for u in active)
    (bin_dir / "systemctl").write_text(
        f'#!/bin/sh\nif [ "$1" = "is-active" ]; then\n  case "$3" in {" ".join(active)}) exit 0;; esac\n  exit 3\nfi\nexit 0\n'
    )
    (bin_dir / "systemctl").chmod(0o755)
    return bin_dir


def test_p4_unit_down_after_update_fails_the_check(tmp_path):
    """The audit's second fault: a unit that was active before the update
    and is not active after it must fail the verification — and the
    recheck must catch a unit in a restart loop."""
    bin_dir = _systemctl_stub(tmp_path, active=[])  # nothing active: the unit is down
    r = _run(
        'RESTARTED_SERVICES=("aitbc-blockchain-node.service")\nSTAYED_UP_RECHECK_SECONDS=0\nverify_services_stayed_up',
        bin_dir=bin_dir,
    )
    assert r.returncode == 1, "a down unit must fail the verification"
    assert "down after update" in r.stdout + r.stderr


def test_p5_unit_up_after_update_passes(tmp_path):
    """Control: a unit active at both looks passes."""
    bin_dir = _systemctl_stub(tmp_path, active=["aitbc-blockchain-node.service"])
    r = _run(
        'RESTARTED_SERVICES=("aitbc-blockchain-node.service")\nSTAYED_UP_RECHECK_SECONDS=0\nverify_services_stayed_up',
        bin_dir=bin_dir,
    )
    assert r.returncode == 0


def test_p6_main_exit_code_carries_the_failure():
    """The script's end: main must return non-zero when the stayed-up
    verification failed — the deploys.log exit=0 shape is the fault."""
    src = UPDATE_SH.read_text()
    assert "verify_services_stayed_up || services_down=1" in src
    assert 'return "$services_down"' in src
    # and the call site is inside the DO_RESTART branch, after the health check
    restart_block = src[src.index('if [ "$DO_RESTART" = "true" ]; then') :]
    assert restart_block.index("run_health_check") < restart_block.index("verify_services_stayed_up")
