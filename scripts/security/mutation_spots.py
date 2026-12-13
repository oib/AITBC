#!/usr/bin/env python3
"""Mutation spot-checks for the security-pin suite (#1213, layout: #1196 c16932).

Each registered spot applies a small, surgical revert of a security fix in
place, runs the pin that is supposed to catch it, and requires the pin to
FAIL. A pin that still passes means the regression coverage is decorative —
the nightly run reports it.

Safety contract:

* Spots run against a throwaway ``git worktree`` of this checkout at HEAD
  (#3191), never against the live tree: weakened security code can never sit
  in ``/opt/aitbc`` while a pin runs, and a crash mid-window leaves nothing
  behind but an orphaned scratch checkout that ``git worktree prune`` reaps.
* Mutates exactly one file at a time inside the scratch copy, restores
  original bytes in ``finally`` and verifies the SHA-256 matches afterwards.
* SIGTERM/SIGINT/SIGHUP raise ``KeyboardInterrupt`` so the ``finally``
  cleanup (file restore + scratch removal) still runs; a second line of
  defence is an ``atexit`` hook that removes the scratch copy even if the
  interpreter exits abnormally.
* Refuses to run a spot if the ``old`` string is absent or ambiguous — a
  drifted source file is reported as SKIP, not silently patched around.

Run from anywhere inside the repo checkout::

    python3 scripts/security/mutation_spots.py            # all spots
    python3 scripts/security/mutation_spots.py client_ip  # substring filter

Exit 0 = every executed spot produced the expected pin failure (or SKIP).
Exit 1 = a pin passed under mutation (coverage hole) or infra error.
Exit 2 = scratch-copy setup/teardown failure or bad filter.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_SCRATCH_ROOT: Path | None = None

# Subprocess budgets — the pytest timeout on tests that exercise these paths
# is derived from them so the harness can never kill a run the implementation
# still considers in-budget (#4602).
_WORKTREE_ADD_TIMEOUT = 300
_WORKTREE_REMOVE_TIMEOUT = 120

# Scratch placement (#4602): tempfile's default on fleet nodes is an 8G tmpfs
# (/tmp) or RAID1 HDDs, where a cold-boot `git worktree add` can exceed the
# pytest timeout. Prefer an ops-approved fast disk — an explicit env override
# first, then /nvme-tmp where it exists (node2's NVMe bind mount) — and fall
# back to the default tempdir when neither is usable.
_SCRATCH_DIR_ENV = "AITBC_MUTATION_SPOTS_TMPDIR"
_PREFERRED_SCRATCH_DIRS = (Path("/nvme-tmp"),)


def _scratch_parent() -> str | None:
    """Parent directory for the scratch worktree, or None for mkdtemp's default."""
    candidates = []
    env_dir = os.environ.get(_SCRATCH_DIR_ENV)
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(_PREFERRED_SCRATCH_DIRS)
    for candidate in candidates:
        try:
            if candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


@dataclass(frozen=True)
class MutationSpot:
    name: str
    file: str  # repo-relative
    old: str
    new: str
    pin: str  # pytest target that must FAIL under the mutation
    why: str


SPOTS: tuple[MutationSpot, ...] = (
    MutationSpot(
        name="client_ip_leftmost_xff",
        file="aitbc/rate_limiting.py",
        old='for hop in reversed(headers.get("x-forwarded-for", "").split(",")):',
        new='for hop in headers.get("x-forwarded-for", "").split(","):',
        pin="tests/security/unit/test_client_ip_trust.py",
        why="#1177/#1244 — leftmost XFF is client-spoofable; reverts the trust fix (logic moved to aitbc.rate_limiting)",
    ),
    MutationSpot(
        name="gossip_unbounded_send",
        file="apps/blockchain-node/src/aitbc_chain/rpc/websocket.py",
        old="    await asyncio.wait_for(\n        websocket.send_text(text),\n        timeout=_GOSSIP_WS_OP_TIMEOUT,\n    )",
        new="    await websocket.send_text(text)",
        pin="apps/blockchain-node/tests/test_websocket.py::test_gossip_websocket_hung_fanout_send_still_releases_ip_count",
        why="#3923/#1165 — unbounded fanout send_text wedges the forwarder + IP slot (was pinned on the dead _gossip_ws_send_json path)",
    ),
    MutationSpot(
        name="gossip_unbounded_send_json",
        file="apps/blockchain-node/src/aitbc_chain/rpc/websocket.py",
        old="await asyncio.wait_for(websocket.send_json(payload), timeout=_GOSSIP_WS_OP_TIMEOUT)",
        new="await websocket.send_json(payload)",
        pin="apps/blockchain-node/tests/test_websocket.py::test_gossip_ws_send_json_is_bounded",
        why="#1165 — unbounded send_json wedges the handler + IP slot (control/ping path; the end-to-end pin cannot reach it)",
    ),
    MutationSpot(
        name="hop_by_hop_te_forwarded",
        file="apps/api-gateway/src/api_gateway/proxy_route.py",
        old='        "te",\n',
        new="",
        pin="tests/security/unit/test_gateway_hop_by_hop.py",
        why="#1192 — TE is RFC 7230 hop-by-hop; forwarding it caused the TE+CL conflict",
    ),
    MutationSpot(
        name="config_guard_selftest",
        file="examples/blockchain.env.example",
        old="CHAIN_ID=ait-testnet",
        new="CHAIN_ID=ait-testnet\nJWT_NO_EXPIRATION=1",
        pin="tests/security/config/test_repo_config_guards.py::test_no_repo_config_enables_jwt_no_expiration",
        why="self-check — proves the config guard actually scans env examples",
    ),
)


def _python() -> str:
    """Interpreter for the pin runs.

    The scratch worktree has no ``venv/`` of its own, so the venv candidate
    stays anchored at ``REPO_ROOT`` (the live checkout the script lives in) —
    on fleet nodes that is the real venv with all deps installed.
    """
    for candidate in (
        os.environ.get("PYTHON"),
        str(REPO_ROOT / "venv" / "bin" / "python"),
        sys.executable,
    ):
        if candidate and Path(candidate).exists():
            return candidate
    return sys.executable


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_scratch_copy() -> Path:
    """Create a throwaway ``git worktree`` of REPO_ROOT at HEAD.

    The checkout lands under ``_scratch_parent()`` — an ops-approved fast
    disk when one is configured/present, else the default tempdir (#4602).
    Returns the scratch checkout path. Raises ``RuntimeError`` on failure —
    running the spots in-place is exactly the defect #3191 removes, so there
    is deliberately no in-place fallback.
    """
    scratch = Path(tempfile.mkdtemp(prefix="aitbc-mutation-spots-", dir=_scratch_parent()))
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "worktree", "add", "--detach", str(scratch), "HEAD"],
            capture_output=True,
            text=True,
            timeout=_WORKTREE_ADD_TIMEOUT,
        )
    except BaseException:
        # Includes KeyboardInterrupt from a signal mid-checkout — never leave
        # a half-populated scratch dir behind.
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    if proc.returncode != 0:
        shutil.rmtree(scratch, ignore_errors=True)
        raise RuntimeError(f"git worktree add failed: {proc.stderr.strip()}")
    return scratch


def _remove_scratch(scratch: Path) -> None:
    """Remove the scratch worktree; idempotent and interrupt-safe.

    ``git worktree remove`` clears both the directory and the admin entry
    under ``.git/worktrees``; if it fails (or is itself interrupted by a
    second signal) the plain ``rmtree`` still guarantees the directory is
    gone — a stale admin entry is reaped later by ``git worktree prune``.
    """
    global _SCRATCH_ROOT
    if _SCRATCH_ROOT is None:
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "worktree", "remove", "--force", str(scratch)],
            capture_output=True,
            text=True,
            timeout=_WORKTREE_REMOVE_TIMEOUT,
        )
        if proc.returncode != 0:
            print(f"warning: git worktree remove failed: {proc.stderr.strip()}", file=sys.stderr)
    finally:
        # Runs even if the git call itself is interrupted — the directory
        # must not linger; a stale admin entry is reaped by `git worktree prune`.
        _SCRATCH_ROOT = None
        shutil.rmtree(scratch, ignore_errors=True)


def _install_signal_handlers() -> None:
    """Turn fatal signals into KeyboardInterrupt so ``finally`` cleanup runs.

    Without this, a SIGTERM (systemd stop, operator kill, OOM-adjacent
    reaper) terminates the interpreter instantly — no ``finally``, no
    atexit — which is how a mutation used to be left on disk permanently.
    """

    def _raise(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt(f"received signal {signum}")

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _raise)
        except (ValueError, OSError, RuntimeError):
            pass  # not the main thread — nothing we can do here


def run_spot(spot: MutationSpot, python: str, root: Path) -> str:
    """Returns PASS (pin failed as required), FAIL (pin passed = hole), or SKIP.

    ``root`` is the scratch checkout the mutation lands in — never REPO_ROOT.
    """
    target = root / spot.file
    original = target.read_bytes()
    text = original.decode()
    count = text.count(spot.old)
    if count != 1:
        return f"SKIP ({spot.file}: pattern occurs {count}x — source drifted, update the spot)"

    mutated = text.replace(spot.old, spot.new, 1).encode()
    target.write_bytes(mutated)
    try:
        proc = subprocess.run(
            [python, "-m", "pytest", spot.pin, "-x", "-q", "--no-header"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired:
        return "FAIL (pin timed out under mutation — inconclusive)"
    finally:
        target.write_bytes(original)
        if _sha(target.read_bytes()) != _sha(original):
            print(f"FATAL: failed to restore {spot.file}", file=sys.stderr)
            sys.exit(2)

    if proc.returncode == 0:
        tail = "\n".join(proc.stdout.splitlines()[-5:])
        return f"FAIL — pin passed under mutation ({spot.why})\n{tail}"
    return "PASS"


def main() -> int:
    global _SCRATCH_ROOT
    flt = sys.argv[1] if len(sys.argv) > 1 else ""
    python = _python()
    _install_signal_handlers()

    try:
        scratch = _make_scratch_copy()
    except RuntimeError as exc:
        print(f"mutation spots: cannot create scratch worktree: {exc}", file=sys.stderr)
        return 2
    _SCRATCH_ROOT = scratch
    atexit.register(_remove_scratch, scratch)
    print(f"mutation spots against scratch worktree {scratch} of {REPO_ROOT} (pytest via {python})")

    failures = 0
    ran = 0
    try:
        for spot in SPOTS:
            if flt and flt not in spot.name:
                continue
            ran += 1
            result = run_spot(spot, python, scratch)
            status = result.split(" ", 1)[0] if result.startswith(("PASS", "FAIL", "SKIP")) else "FAIL"
            print(f"  [{status:4}] {spot.name}: {result}")
            if status == "FAIL":
                failures += 1
    except KeyboardInterrupt:
        print("interrupted — scratch copy cleanup in progress", file=sys.stderr)
        return 130
    finally:
        _remove_scratch(scratch)

    if ran == 0:
        print(f"  no spots matched filter {flt!r}")
        return 2
    print(f"{ran - failures} pass, {failures} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
