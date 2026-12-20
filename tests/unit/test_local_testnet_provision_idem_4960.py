"""Pins for examples/local-testnet/provision.sh re-runnability — #4960.

Lane A hit the defect firsthand on the aitbc-lt mesh: a provision run that
died after `git remote add origin` (e.g. fetch failure) left /opt/aitbc/.git
behind, and the retry died on "remote origin already exists". up.sh never
sees it because it deletes and recreates the template instance — the bug
only bites when provision.sh itself is re-run inside a live instance.

The fix wipes the checkout up front (``rm -rf "${OPT_DIR}"``) — runtime
state lives in /var/lib/aitbc and the config volume, never under the
checkout — and AITBC_PROVISION_ROOT prefixes every absolute path so the
real script can be driven end-to-end against a scratch root with stubbed
apt-get/python3/systemctl and a real git against a local file:// remote.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROVISION = Path(os.environ.get("PROVISION_SH") or REPO / "examples" / "local-testnet" / "provision.sh")

FAKEBIN = {
    # apt-get: the pin is about the git/checkout contract, not package mgmt.
    "apt-get": "#!/usr/bin/env bash\nexit 0\n",
    # systemctl enable is a no-op outside a real instance.
    "systemctl": "#!/usr/bin/env bash\nexit 0\n",
    # python3: satisfy the -c version assert and -V, and fake `-m venv`
    # by dropping a stub pip into <dir>/bin so the script's absolute
    # "${OPT_DIR}/venv/bin/pip" invocations succeed.
    "python3": (
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
        '    mkdir -p "$3/bin"\n'
        "    printf '#!/usr/bin/env bash\\nexit 0\\n' > \"$3/bin/pip\"\n"
        '    chmod +x "$3/bin/pip"\n'
        "fi\n"
        'if [ "$1" = "-V" ]; then echo "Python 3.13.5"; fi\n'
        "exit 0\n"
    ),
}


def _write_fakebin(tmp_path: Path) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    for name, body in FAKEBIN.items():
        p = bindir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir


def _make_remote(tmp_path: Path) -> tuple[Path, Path]:
    """A bare repo on branch main with one commit; returns (bare, work)."""
    bare = tmp_path / "remote.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    for args in (
        ["config", "user.email", "pin@example.invalid"],
        ["config", "user.name", "pin"],
    ):
        subprocess.run(["git", "-C", str(work), *args], check=True)
    (work / "provisioned.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "v1"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", str(bare), "main"], check=True)
    return bare, work


def _bump_remote(work: Path, bare: Path, content: str) -> None:
    (work / "provisioned.txt").write_text(content)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "bump"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", str(bare), "main"], check=True)


def _provision(
    tmp_path: Path,
    repo_url: str,
    ref: str = "main",
) -> subprocess.CompletedProcess:
    root = tmp_path / "root"
    for d in ("opt", "etc/systemd/system", "var/lib/apt/lists"):
        (root / d).mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "PATH": f"{_write_fakebin(tmp_path)}:{os.environ['PATH']}",
        "AITBC_PROVISION_ROOT": str(root),
        "AITBC_REPO_URL": repo_url,
        "AITBC_REF": ref,
    }
    return subprocess.run(
        ["bash", str(PROVISION)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_rerun_after_failed_provision_succeeds(tmp_path: Path) -> None:
    """The lane-A repro: run 1 dies after `remote add` (bad URL -> fetch
    fails), leaving .git+origin; run 2 must still provision cleanly."""
    bare, _ = _make_remote(tmp_path)
    good_url = f"file://{bare}"

    failed = _provision(tmp_path, "file:///nonexistent-remote")
    assert failed.returncode != 0
    opt = tmp_path / "root" / "opt" / "aitbc"
    # The poisoned state the bug feeds on: .git survives with origin set.
    assert (opt / ".git").is_dir()
    assert (
        subprocess.run(
            ["git", "-C", str(opt), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "file:///nonexistent-remote"
    )

    ok = _provision(tmp_path, good_url)
    assert ok.returncode == 0, ok.stderr
    assert (opt / "provisioned.txt").read_text() == "v1\n"
    assert not (opt / ".git").exists()
    assert (opt / "venv" / "bin" / "pip").exists()


def test_successful_rerun_is_idempotent_and_refreshes(tmp_path: Path) -> None:
    """Two clean runs both succeed, and a re-run after the remote moved
    forward actually picks up the new tree (not just 'does not crash')."""
    bare, work = _make_remote(tmp_path)
    url = f"file://{bare}"

    first = _provision(tmp_path, url)
    assert first.returncode == 0, first.stderr
    opt = tmp_path / "root" / "opt" / "aitbc"
    unit = tmp_path / "root" / "etc" / "systemd" / "system" / "aitbc-local-node.service"
    assert unit.is_file()
    assert f"ExecStart={opt}/examples/local-testnet/node-start.sh" in unit.read_text()

    _bump_remote(work, bare, "v2\n")
    second = _provision(tmp_path, url)
    assert second.returncode == 0, second.stderr
    assert (opt / "provisioned.txt").read_text() == "v2\n"
    assert not (opt / ".git").exists()


def test_production_default_paths_unchanged() -> None:
    """Static pin: with AITBC_PROVISION_ROOT unset every write still lands
    on the real /opt/aitbc, /etc/systemd/system, /var/lib/apt/lists — the
    seam must be a pure prefix, not a behavior change."""
    text = PROVISION.read_text()
    for var, default in (
        ("OPT_DIR", "/opt/aitbc"),
        ("UNIT_DIR", "/etc/systemd/system"),
        ("APT_LISTS", "/var/lib/apt/lists"),
    ):
        assert f"{var}=${{ROOT}}{default}" in text
    # The checkout wipe must precede `git init` — that ordering IS the fix.
    assert text.index('rm -rf "${OPT_DIR}"') < text.index('git init "${OPT_DIR}"')


def test_up_sh_publish_reuses_existing_alias() -> None:
    """up.sh rebuilds die at `incus publish` once any image carries the
    alias ("Aliases already exists") — the done_when's second up.sh can
    never pass without --reuse. Static pin on the publish line."""
    up = PROVISION.parent / "up.sh"
    publish_lines = [line for line in up.read_text().splitlines() if "publish" in line and "--alias" in line]
    assert publish_lines, "up.sh lost its `ic publish --alias` step"
    assert all("--reuse" in line for line in publish_lines)
