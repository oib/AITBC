#!/usr/bin/env python3
"""Verify a signed deploy manifest (DEPLOY-MANIFEST-SIGN-1).

Re-derives the canonical bytes exactly as ``sign-deploy-manifest.py``
produces them (manifest minus ``signature``/``signature_note``, serialized
``json.dumps(obj, indent=2, sort_keys=True)``), recovers the EIP-191 signer,
and compares it against the trusted deploy-manifest signer.

Beyond the signature, every structural claim is checked: the
``aitbc-deploy-manifest/v1`` schema (format, repository, target,
deploy mode, commit/tree/artifact fields and their hex shapes), the
artifact sha256/bytes when ``--artifact`` is given, and the optional
``--commit``/``--target``/``--host`` bindings a deployer pins the manifest
to. A manifest whose signature is fine but whose content does not match
still fails — the signature attests content, not the other way around.

This is the *deploy* manifest verifier; it is deliberately separate from
``scripts/genesis/verify-snapshot-manifest.py`` (genesis snapshot schema,
different trusted-signer constant name, different content checks).

Reads no key, wallet, keystore or password.

Output: signer address, canonical-byte digest, per-check OK/FAIL/NOTE
lines, final ``OK`` or ``FAIL``. Exit status: 0 = OK, 1 = FAIL, 2 = error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from typing import Any

# The trusted deploy-manifest signer. v1 reuses the operator's offline
# manifest-signing custody (the same address as TRUSTED_MANIFEST_SIGNER in
# scripts/genesis/verify-snapshot-manifest.py — deploy manifests are
# manifests); the private key lives outside the repo under operator custody.
# Update only via an operator-approved change.
TRUSTED_DEPLOY_MANIFEST_SIGNER = "0xD46bDC3002c6D00c4903A028B206dA7498EeAe59"

MANIFEST_FORMAT = "aitbc-deploy-manifest/v1"
TREE_ALGORITHM = "aitbc-tree-sync/v1"
DEPLOY_MODES = ("archive-overlay", "git-bundle", "git-commit")
ARTIFACT_KINDS = ("tar-gz", "git-bundle", "git-commit")
ARTIFACT_KINDS_WITH_FILE = ("tar-gz", "git-bundle")
MODE_TO_ARTIFACT_KIND = {
    "archive-overlay": "tar-gz",
    "git-bundle": "git-bundle",
    "git-commit": "git-commit",
}

SIGNING_METADATA_FIELDS = ("signature", "signature_note")

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def canonical_bytes(manifest: dict) -> bytes:
    body = {k: v for k, v in manifest.items() if k not in SIGNING_METADATA_FIELDS}
    return json.dumps(body, indent=2, sort_keys=True).encode("utf-8")


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _is_commit_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_COMMIT_RE.match(value))


def _top_level_problems(manifest: dict) -> list[str]:
    problems: list[str] = []
    if manifest.get("format") != MANIFEST_FORMAT:
        problems.append(f"format: {manifest.get('format')!r} != {MANIFEST_FORMAT!r}")
    if not isinstance(manifest.get("repository"), str) or not manifest.get("repository"):
        problems.append("repository: missing or empty")
    if not isinstance(manifest.get("created_utc"), str) or not manifest.get("created_utc"):
        problems.append("created_utc: missing or empty")
    return problems


def _target_problems(target: Any) -> list[str]:
    if not isinstance(target, dict):
        return ["target: missing or not an object"]
    problems: list[str] = []
    if not isinstance(target.get("scope"), str) or not target.get("scope"):
        problems.append("target.scope: missing or empty")
    hosts = target.get("hosts")
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        problems.append("target.hosts: must be a list of strings")
    return problems


def _deploy_problems(deploy: Any) -> list[str]:
    if not isinstance(deploy, dict):
        return ["deploy: missing or not an object"]
    problems: list[str] = []
    mode = deploy.get("mode")
    if mode not in DEPLOY_MODES:
        problems.append(f"deploy.mode: {mode!r} not in {DEPLOY_MODES}")
    base = deploy.get("base")
    if base is not None and not isinstance(base, str):
        problems.append("deploy.base: must be a string or null")
    return problems


def _tree_problems(tree: Any) -> list[str]:
    if not isinstance(tree, dict):
        return ["tree: missing or not an object"]
    problems: list[str] = []
    if tree.get("algorithm") != TREE_ALGORITHM:
        problems.append(f"tree.algorithm: {tree.get('algorithm')!r} != {TREE_ALGORITHM!r}")
    if not _is_hex64(tree.get("expected")):
        problems.append("tree.expected: missing or not 64-hex")
    artifact_tree = tree.get("artifact")
    if artifact_tree is not None and not _is_hex64(artifact_tree):
        problems.append("tree.artifact: present but not 64-hex")
    return problems


def _file_artifact_problems(artifact: dict, tree: Any) -> list[str]:
    problems: list[str] = []
    if not isinstance(artifact.get("path"), str) or not artifact.get("path"):
        problems.append("artifact.path: missing for file artifact")
    if not _is_hex64(artifact.get("sha256")):
        problems.append("artifact.sha256: missing or not 64-hex")
    if not isinstance(artifact.get("bytes"), int) or isinstance(artifact.get("bytes"), bool):
        problems.append("artifact.bytes: missing or not an integer")
    if artifact.get("kind") == "tar-gz":
        tree_map = tree if isinstance(tree, dict) else {}
        if not _is_hex64(tree_map.get("artifact")):
            problems.append("tree.artifact: required for tar-gz artifacts")
        elif tree_map.get("artifact") != tree_map.get("expected"):
            problems.append("tree.artifact != tree.expected for tar-gz artifact")
    return problems


def _artifact_problems(manifest: dict) -> list[str]:
    artifact = manifest.get("artifact")
    if not isinstance(artifact, dict):
        return ["artifact: missing or not an object"]
    kind = artifact.get("kind")
    if kind not in ARTIFACT_KINDS:
        return [f"artifact.kind: {kind!r} not in {ARTIFACT_KINDS}"]
    problems: list[str] = []
    deploy = manifest.get("deploy")
    mode = deploy.get("mode") if isinstance(deploy, dict) else None
    if mode in MODE_TO_ARTIFACT_KIND and kind != MODE_TO_ARTIFACT_KIND[mode]:
        problems.append(f"artifact.kind {kind!r} inconsistent with deploy.mode {mode!r}")
    if kind in ARTIFACT_KINDS_WITH_FILE:
        problems += _file_artifact_problems(artifact, manifest.get("tree"))
    elif artifact.get("sha256") is not None or artifact.get("bytes") is not None:
        problems.append("artifact.sha256/bytes must be omitted for git-commit artifacts")
    return problems


def _schema_problems(manifest: dict) -> list[str]:
    """Structural problems in an aitbc-deploy-manifest/v1 document."""
    problems = _top_level_problems(manifest)
    problems += _target_problems(manifest.get("target"))
    problems += _deploy_problems(manifest.get("deploy"))
    if not _is_commit_sha(manifest.get("commit")):
        problems.append("commit: missing or not a 40-hex sha")
    problems += _tree_problems(manifest.get("tree"))
    problems += _artifact_problems(manifest)
    return problems


def _sha256_file(path: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _artifact_check(manifest: dict, artifact_path: str | None) -> tuple[bool, str]:
    """Re-hash the artifact file when given; compare to the manifest's claims."""
    artifact = manifest.get("artifact")
    if not isinstance(artifact, dict):
        return False, "artifact block missing"
    if artifact_path is None:
        if artifact.get("sha256") is not None:
            return True, "NOTE (--artifact not given: sha256/bytes not re-hashed)"
        return True, "NOTE (git-commit artifact: bound by --commit, nothing to re-hash)"
    kind = artifact.get("kind")
    if kind not in ARTIFACT_KINDS_WITH_FILE:
        return False, f"--artifact given but artifact.kind is {kind!r} (no file binding)"
    try:
        sha256, size = _sha256_file(artifact_path)
    except OSError as e:
        return False, f"cannot read artifact {artifact_path}: {e}"
    want_sha = artifact.get("sha256")
    want_bytes = artifact.get("bytes")
    if sha256 != want_sha:
        return False, f"artifact.sha256 mismatch: file {sha256} != manifest {want_sha}"
    if size != want_bytes:
        return False, f"artifact.bytes mismatch: file {size} != manifest {want_bytes}"
    return True, f"artifact {kind} sha256+bytes OK"


def _binding_checks(manifest: dict, args: argparse.Namespace) -> list[tuple[bool, str]]:
    checks: list[tuple[bool, str]] = []
    commit = getattr(args, "commit", None)
    if commit:
        commit = commit.strip()
        if commit.lower().startswith("0x"):
            commit = commit[2:]
        got = manifest.get("commit")
        checks.append((got == commit.lower(), f"commit binding: manifest {got} vs expected {commit.lower()}"))
    target = getattr(args, "target", None)
    if target:
        scope = (manifest.get("target") or {}).get("scope") if isinstance(manifest.get("target"), dict) else None
        checks.append((scope == target, f"target binding: manifest scope {scope!r} vs expected {target!r}"))
    host = getattr(args, "host", None)
    if host:
        t = manifest.get("target") if isinstance(manifest.get("target"), dict) else {}
        hosts = t.get("hosts") or []
        if not hosts:
            checks.append((True, f"host binding: NOTE unscoped manifest (no target.hosts) — {host} not enforced"))
        else:
            checks.append((host in hosts, f"host binding: {host} in target.hosts {hosts}"))
    return checks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify a signed aitbc-deploy-manifest/v1 JSON.")
    ap.add_argument("manifest", help="signed manifest JSON file")
    ap.add_argument(
        "--trusted-address",
        default=TRUSTED_DEPLOY_MANIFEST_SIGNER,
        help="expected signer (default: the repo's trusted deploy-manifest constant)",
    )
    ap.add_argument("--artifact", default=None, help="artifact file to re-hash against artifact.sha256/bytes")
    ap.add_argument("--commit", default=None, help="require manifest.commit to equal this sha")
    ap.add_argument("--target", default=None, help="require manifest.target.scope to equal this scope")
    ap.add_argument(
        "--host", default=None, help="require this host in manifest.target.hosts (unscoped manifests pass with a note)"
    )
    args = ap.parse_args(argv)

    try:
        manifest = json.load(open(args.manifest))
    except (OSError, json.JSONDecodeError) as e:
        print(f"cannot read manifest: {e}", file=sys.stderr)
        return 2
    if not isinstance(manifest, dict):
        print("manifest is not a JSON object", file=sys.stderr)
        return 2

    body = canonical_bytes(manifest)
    digest = hashlib.sha256(body).hexdigest()

    ok = True
    for problem in _schema_problems(manifest):
        print(f"schema-check FAIL ({problem})")
        ok = False
    if ok:
        print("schema-check OK")

    sig = manifest.get("signature") or ""
    if not sig:
        print("signer <none>")
        print(f"digest 0x{digest}")
        print("signature-check FAIL (manifest carries no signature)")
        print("FAIL")
        return 1

    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
    except ImportError as e:
        print(f"signature-check FAIL (eth_account unavailable: {e})")
        print("FAIL")
        return 2

    try:
        signer = Account.recover_message(encode_defunct(body), signature=sig)
    # unrecoverable signature reports FAIL
    except Exception as e:  # noqa: BLE001
        print(f"signature-check FAIL (unrecoverable: {e})")
        print("FAIL")
        return 1

    print(f"signer {signer}")
    print(f"digest 0x{digest}")

    if signer.lower() == args.trusted_address.lower():
        print("signature-check OK")
    else:
        print(f"signature-check FAIL (signer {signer} != trusted {args.trusted_address})")
        ok = False

    artifact_ok, artifact_msg = _artifact_check(manifest, args.artifact)
    print(f"artifact-check {'OK' if artifact_ok else 'FAIL'} ({artifact_msg})")
    ok = ok and artifact_ok

    for passed, msg in _binding_checks(manifest, args):
        print(f"binding-check {'OK' if passed else 'FAIL'} ({msg})")
        ok = ok and passed

    print("OK" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
