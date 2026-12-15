#!/usr/bin/env python3
"""Deploy-manifest generator (DEPLOY-MANIFEST-SIGN-1).

Emits an unsigned ``aitbc-deploy-manifest/v1`` JSON describing a code deploy:
repository, target scope/hosts, deploy mode, commit, the AITBC tree-sync
digests (``tree.artifact``/``tree.expected``), and — for file artifacts —
the artifact's sha256 and byte size computed here from the file itself.

This is a *code-deploy* manifest, not the genesis snapshot manifest: it does
not reuse ``scripts/genesis/snapshot-manifest.py`` or its schema. Signing is
a separate deliberate operator step (``sign-deploy-manifest.py``); this tool
never reads a key, wallet, keystore or password and emits ``signature``
empty by construction.

Artifact kinds are derived from ``--deploy-mode``:
``archive-overlay`` → ``tar-gz``, ``git-bundle`` → ``git-bundle``,
``git-commit`` → ``git-commit``. For ``tar-gz``/``git-bundle`` the
``--artifact`` file is required and hashed here; ``artifact.path`` records
only the basename (never a host path). For ``tar-gz``, ``tree.artifact`` is
required and must equal ``tree.expected`` at creation time — the whole point
of the signed manifest is that the tree digest is bound independently of
the tar being deployed, so a self-consistent-but-wrong pair is refused.
For ``git-commit`` there is no artifact file: ``--commit`` is the binding.

``tree.expected`` is required for every mode; ``tree.artifact`` is
required for ``tar-gz`` and optional otherwise.

Usage:

    venv/bin/python scripts/deployment/deploy-manifest.py \
      --repository oib/aitbc --commit <40-hex> \
      --deploy-mode archive-overlay --target-scope sandbox-test \
      --target-host aitbc-test-hub --tree-expected <64-hex> \
      --tree-artifact <64-hex> --artifact /path/to/deploy.tar.gz \
      --out deploy-manifest.json

Exit status: 0 = manifest written; 2 = usage error / refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_FORMAT = "aitbc-deploy-manifest/v1"
TREE_ALGORITHM = "aitbc-tree-sync/v1"

DEPLOY_MODES = ("archive-overlay", "git-bundle", "git-commit")
MODE_TO_ARTIFACT_KIND = {
    "archive-overlay": "tar-gz",
    "git-bundle": "git-bundle",
    "git-commit": "git-commit",
}
ARTIFACT_KINDS_WITH_FILE = ("tar-gz", "git-bundle")

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_commit_sha(value: str) -> bool:
    return bool(_COMMIT_RE.match(value))


def _is_hex64(value: str) -> bool:
    return bool(_HEX64_RE.match(value))


def _sha256_file(path: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _norm_commit(value: str) -> str:
    commit = value.strip()
    if commit.lower().startswith("0x"):
        commit = commit[2:]
    if not _is_commit_sha(commit):
        raise ValueError("--commit must be a 40-hex git sha")
    return commit.lower()


def _norm_hex64(value: str, flag: str) -> str:
    norm = value.strip().lower()
    if not _is_hex64(norm):
        raise ValueError(f"{flag} must be 64 hex chars")
    return norm


def _artifact_block(args: argparse.Namespace, kind: str) -> dict[str, Any]:
    """artifact dict for the manifest; file kinds are hashed here."""
    if kind in ARTIFACT_KINDS_WITH_FILE:
        if not args.artifact:
            raise ValueError(f"--artifact is required for deploy-mode {args.deploy_mode} (artifact kind {kind})")
        sha256, size = _sha256_file(args.artifact)
        return {"kind": kind, "path": Path(args.artifact).name, "sha256": sha256, "bytes": size}
    if args.artifact:
        raise ValueError("--artifact is only valid for archive-overlay/git-bundle deploy modes")
    return {"kind": kind}


def _check_tar_tree(kind: str, tree_artifact: str | None, tree_expected: str) -> None:
    """tar-gz deploys must bind artifact tree == expected tree at creation."""
    if kind != "tar-gz":
        return
    if tree_artifact is None:
        raise ValueError("--tree-artifact is required for archive-overlay (tar-gz) deploys")
    if tree_artifact != tree_expected:
        raise ValueError(
            "tree.artifact != tree.expected — refusing to attest a tar whose own digest "
            "differs from the canonical expected tree (self-attestation is not a binding)"
        )


def build_manifest(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs and return the unsigned manifest dict."""
    commit = _norm_commit(args.commit)
    tree_expected = _norm_hex64(args.tree_expected, "--tree-expected")
    tree_artifact = _norm_hex64(args.tree_artifact, "--tree-artifact") if args.tree_artifact is not None else None
    kind = MODE_TO_ARTIFACT_KIND[args.deploy_mode]
    artifact = _artifact_block(args, kind)
    _check_tar_tree(kind, tree_artifact, tree_expected)
    hosts = list(args.target_host or [])
    return {
        "format": MANIFEST_FORMAT,
        "repository": args.repository,
        "created_utc": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "target": {"scope": args.target_scope, "hosts": hosts},
        "deploy": {"mode": args.deploy_mode, "base": args.base},
        "commit": commit,
        "tree": {
            "algorithm": TREE_ALGORITHM,
            "artifact": tree_artifact,
            "expected": tree_expected,
        },
        "artifact": artifact,
        "signature": "",
        "signature_note": (
            "Unsigned by construction — this tool reads no key, wallet, keystore or password. "
            "Signing is a separate operator step (sign-deploy-manifest.py) over the canonical "
            "manifest bytes (signature/signature_note excluded)."
        ),
    }


def _write_atomic(path: Path, payload: bytes, mode: int = 0o644) -> None:
    """Write payload to path via sibling temp file + fsync + os.replace."""
    fd, tmp_path = tempfile.mkstemp(prefix=".deploy-manifest-", suffix=".tmp", dir=str(path.parent))
    try:
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, str(path))
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass  # already replaced, or never created


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Create an unsigned aitbc-deploy-manifest/v1 JSON for a code deploy.")
    ap.add_argument("--repository", required=True, help="forge repo slug, e.g. oib/aitbc")
    ap.add_argument("--commit", required=True, help="deploy commit, 40-hex git sha")
    ap.add_argument(
        "--deploy-mode",
        required=True,
        choices=DEPLOY_MODES,
        help="archive-overlay (tar-gz), git-bundle, or git-commit",
    )
    ap.add_argument("--base", default=None, help="base sha the deploy applies on top of (optional)")
    ap.add_argument("--target-scope", required=True, help="deploy target scope, e.g. sandbox-test or fleet")
    ap.add_argument("--target-host", action="append", default=[], help="target host (repeatable; empty = unscoped)")
    ap.add_argument("--tree-expected", required=True, help="canonical aitbc-tree-sync/v1 expected tree digest (64-hex)")
    ap.add_argument("--tree-artifact", default=None, help="tree digest of the artifact itself (64-hex; required for tar-gz)")
    ap.add_argument("--artifact", default=None, help="artifact file to hash (tar.gz or bundle; basename recorded)")
    ap.add_argument("--out", required=True, help="output manifest path (must not already exist)")
    args = ap.parse_args(argv)

    out = Path(args.out)
    if out.exists():
        print(f"refusing to overwrite existing manifest: {out}", file=sys.stderr)
        return 2
    try:
        manifest = build_manifest(args)
    except (ValueError, OSError) as e:
        print(f"manifest refused: {e}", file=sys.stderr)
        return 2

    payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(out, payload)
    except OSError as e:
        print(f"cannot write manifest: {e}", file=sys.stderr)
        return 2

    print(f"wrote {out}")
    print(f"commit {manifest['commit']}  artifact {manifest['artifact']['kind']}  signature <none>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
