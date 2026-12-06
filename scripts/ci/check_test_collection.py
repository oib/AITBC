#!/usr/bin/env python3
"""Fail if any required-gate suite fails pytest collection from the repo root.

``make test-required`` runs pytest from the repository root, where a test
module's ``tests.`` / ``tests.<sub>.`` absolute imports resolve against the
root ``tests/`` package — not the app's own ``tests/`` package. Five files
shipped that way (#4237): collectible only when pytest's cwd was the app
directory, silently absent from the required gate. ``--collect-only`` from
the root reproduces the gate's import environment without running a single
test, so this check is cheap enough to sit beside the parity guard.

Sibling imports inside a suite must be relative (``from . import x`` /
``from .helpers import y``) — that is the pattern every other app suite
already uses.

Run with the repo venv interpreter (needs pytest):
    venv/bin/python scripts/ci/check_test_collection.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_suites import REPO_ROOT, fast_args


def main() -> int:
    env = os.environ.copy()
    # Same import-surface env as `make test-required`: the auth module must
    # not probe /var/lib/aitbc and blockchain-node tests need aitbc_chain.
    env["API_KEY_STORAGE_PATH"] = str(Path(tempfile.gettempdir()) / "aitbc-test-collection-api-keys.json")
    env["PYTHONPATH"] = os.pathsep.join(p for p in ("apps/blockchain-node/src", env.get("PYTHONPATH", "")) if p)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *fast_args()],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        tail = [ln for ln in proc.stdout.splitlines() if ln.strip()][-3:]
        print("collection ok: every fast suite collects from the repo root")
        for ln in tail:
            print(f"  {ln.strip()}")
        return 0

    print("test collection violations (pytest --collect-only from repo root):")
    for ln in (proc.stdout + proc.stderr).splitlines():
        if "error" in ln.lower() or "cannot" in ln.lower() or ln.startswith("_"):
            print(f"  {ln}")
    print("  fix: use relative imports (from . import x) for intra-suite helpers")
    return 1


if __name__ == "__main__":
    sys.exit(main())
