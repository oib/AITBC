"""Pins for examples/local-testnet/check.sh — #4875 validator bounce.

The validator reproduced the vacuous-convergence hole: four nodes ready at
height 1 returning four DIFFERENT head hashes, and check.sh exited 0 with
"smoke OK". Liveness is not correctness — the smoke must require one
identical non-empty head hash across all validators (height agreement
follows from hash agreement).

These tests drive the real script end-to-end against a fake ``curl`` on
PATH — no mesh, no network — in three shapes:

- ``fork``:     every node ready + height 1, but each reports a different
  head hash -> must FAIL (the bounce repro).
- ``agree``:    all four report the same head hash -> must PASS.
- ``missing``:  one node's /rpc/head carries no hash field -> must FAIL
  (non-empty is part of the contract).
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHECK = Path(os.environ.get("CHECK_SH") or REPO / "examples" / "local-testnet" / "check.sh")

FAKE_CURL = """#!/usr/bin/env bash
# Hermetic curl for check.sh pins. FAKE_CURL_MODE selects the /rpc/head
# shape; /ready always reports ready. The URL is the last argument.
url="${!#}"
port="${url##*:}"; port="${port%%/*}"
case "$url" in
    */ready)
        printf '{"status":"ready"}\\n'
        ;;
    */rpc/head)
        case "${FAKE_CURL_MODE:-agree}" in
            fork)
                # A distinct non-empty hash per node — the forked-head shape.
                printf '{"height": 1, "hash": "0xdeadbeef%04d"}\\n' "$((10#$port))"
                ;;
            missing)
                if [ "$port" = "8205" ]; then
                    printf '{"height": 1}\\n'
                else
                    printf '{"height": 1, "hash": "0xdeadbeefcafe"}\\n'
                fi
                ;;
            *)
                printf '{"height": 1, "hash": "0xdeadbeefcafe"}\\n'
                ;;
        esac
        ;;
    *)
        exit 22
        ;;
esac
"""


def _run_check(tmp_path: Path, mode: str) -> subprocess.CompletedProcess:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    curl = fake_bin / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{fake_bin}:{env['PATH']}",
            "FAKE_CURL_MODE": mode,
            # Small deadline: the agree/fail decision lands on the first
            # hash poll for agree, and after ~2 poll intervals for the
            # divergent shapes — keeps the pin fast without touching the
            # production default.
            "CHECK_TIMEOUT": "12",
        }
    )
    return subprocess.run(
        ["bash", str(CHECK)],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_forked_heads_fail(tmp_path):
    """The validator's repro: ready + height>=1 on all four but divergent
    head hashes must NOT print smoke OK."""
    proc = _run_check(tmp_path, "fork")
    assert proc.returncode != 0, (
        f"check.sh passed on forked heads — vacuous convergence is back.\n"
        f"stdout={proc.stdout[-500:]}\nstderr={proc.stderr[-500:]}"
    )
    assert "converge" in proc.stderr.lower() or "hash" in proc.stderr.lower()


def test_agreeing_heads_pass(tmp_path):
    proc = _run_check(tmp_path, "agree")
    assert proc.returncode == 0, f"check.sh failed on a converged mesh:\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}"
    assert "smoke OK" in proc.stdout


def test_missing_hash_fails(tmp_path):
    """Non-empty is part of the contract: a node whose head carries no hash
    field can never satisfy agreement — must FAIL, not pass vacuously."""
    proc = _run_check(tmp_path, "missing")
    assert proc.returncode != 0, (
        f"check.sh passed with a missing head hash — vacuous convergence.\nstdout={proc.stdout[-500:]}"
    )


# --- public-surface contract (validator respin 2) -------------------------
#
# The row requires written-for-public docs: zero internal host/project
# references and no host assumptions. The bounce named two leaks — a
# ``raid1`` sandbox mention and an ``INCUS="incus --project raid1"`` knob
# example that was both internal AND broken (``"$INCUS"`` is invoked as a
# single executable, so a multi-word value can never work). These pins bind
# the scrubbed contract so it cannot silently regress.

EXAMPLE_DIR = REPO / "examples" / "local-testnet"

# Internal infrastructure names that must never appear in the public
# example: the fleet's Incus project, host aliases, LAN IPs and home paths.
_FORBIDDEN_TOKENS = (
    "raid1",
    "aitbc-test",
    "bubuit",
    "windsurf",
    "ns1",
    "redacted-host",
    "redacted-host",
    "redacted-host",
    "80.109.",
    "/home/oib",
)


def test_example_has_no_internal_references():
    """Public-surface sweep: no fleet project names, host aliases, LAN IPs
    or home paths anywhere under examples/local-testnet/."""
    offenders = []
    for path in sorted(EXAMPLE_DIR.rglob("*")):
        if not path.is_file() or path.suffix in {".pyc", ".png", ".img"}:
            continue
        try:
            text = path.read_text(errors="replace").lower()
        except OSError:
            continue
        for token in _FORBIDDEN_TOKENS:
            if token in text:
                offenders.append(f"{path.relative_to(REPO)}: '{token}'")
    assert not offenders, "internal references in public example:\n" + "\n".join(offenders)


def test_incus_knob_is_documented_path_only():
    """``INCUS`` is invoked as ``"$INCUS"`` — a single executable — so the
    documented contract must be path-only; project selection belongs to
    ``INCUS_PROJECT``. Guards against re-introducing a broken multi-word
    assignment like ``INCUS="incus --project <anything>"`` (operator command
    examples that literally type ``incus --project`` stay legal — they are
    not the env override)."""
    import re

    up = (EXAMPLE_DIR / "up.sh").read_text()
    down = (EXAMPLE_DIR / "down.sh").read_text()
    readme = (EXAMPLE_DIR / "README.md").read_text()
    for name, doc in (("up.sh", up), ("down.sh", down), ("README.md", readme)):
        assert not re.search(r"INCUS=[\"'][^\"'\n]*--project", doc), (
            f'{name}: INCUS assigned a multi-word value — "$INCUS" is one '
            f"executable; project selection is INCUS_PROJECT's job"
        )
    # The defaults stay single-word executables.
    assert "INCUS=${INCUS:-incus}" in up
    assert "INCUS=${INCUS:-incus}" in down
    # And the path-only contract is actually written down.
    assert "path only" in up
    assert "INCUS_PROJECT" in readme


def test_template_stopped_before_publish():
    """Incus refuses ``publish`` on a RUNNING instance — the validator's
    cold-run blocker: a fresh ``up.sh`` always died at the publish step
    after provisioning+seeding succeeded. The template must be stopped
    before ``ic publish`` (it is deleted two lines later, so a plain stop
    is correct — ``--force`` would needlessly restart it)."""
    up = (EXAMPLE_DIR / "up.sh").read_text()
    stop_idx = up.find('ic stop "$TPL"')
    publish_idx = up.find('ic publish "$TPL"')
    assert publish_idx != -1, "up.sh lost its image publish step"
    assert stop_idx != -1, "up.sh publishes a running template — incus refuses"
    assert stop_idx < publish_idx, "ic stop must precede ic publish"
