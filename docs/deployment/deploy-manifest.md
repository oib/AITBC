# Deploy manifests — signed code-deploy attestation

`aitbc-deploy-manifest/v1` binds a code deploy to a commit, an expected
AITBC tree digest, and (for file artifacts) the artifact's sha256 and byte
size, under an EIP-191 signature from the operator's offline manifest-signing
key. It closes the gap where a tar-overlay mesh deploy could self-attest:
the expected tree digest is signed independently of the tar being deployed,
so a swapped tar cannot produce a matching manifest.

This is **not** the genesis snapshot manifest
(`scripts/genesis/snapshot-manifest.py` and friends). Different schema,
different tool names, different verifier — only the offline signing pattern
is shared.

## Tools

| script | role |
|---|---|
| `scripts/deployment/deploy-manifest.py` | create an unsigned manifest (hashes the artifact file itself) |
| `scripts/deployment/sign-deploy-manifest.py` | EIP-191 `personal_sign` in place; mode-600 key file only; refuses re-sign; atomic write |
| `scripts/deployment/verify-deploy-manifest.py` | schema + signature + artifact sha256/bytes + `--commit`/`--target`/`--host` bindings |

## Custody

- v1 reuses the operator manifest-signing custody: the same key behind
  `TRUSTED_MANIFEST_SIGNER` (`0xD46bDC3002c6D00c4903A028B206dA7498EeAe59`)
  is exposed here only as `TRUSTED_DEPLOY_MANIFEST_SIGNER`. The private key
  stays on the operator workstation (`manifest_signing.key`, mode 600); it
  is never committed, never sent to mesh containers.
- Mesh containers and fleet nodes receive **only**
  `verify-deploy-manifest.py`. They never receive the signer or the key.

## Format (v1)

```json
{
  "format": "aitbc-deploy-manifest/v1",
  "repository": "oib/aitbc",
  "created_utc": "<rfc3339>",
  "target": {"scope": "sandbox-test", "hosts": ["<host>", "..."]},
  "deploy": {"mode": "archive-overlay", "base": "<sha-or-null>"},
  "commit": "<40-hex>",
  "tree": {"algorithm": "aitbc-tree-sync/v1", "artifact": "<64-hex-or-null>", "expected": "<64-hex>"},
  "artifact": {"kind": "tar-gz", "path": "<basename>", "sha256": "<64-hex>", "bytes": 0},
  "signature": "0x<sig>",
  "signature_note": "<note>"
}
```

- `deploy.mode` ∈ `archive-overlay` | `git-bundle` | `git-commit`; the
  `artifact.kind` is derived (`archive-overlay`→`tar-gz`,
  `git-bundle`→`git-bundle`, `git-commit`→`git-commit`) and the verifier
  fails on inconsistency.
- `tree.expected` is required for every mode. `tree.artifact` is required
  for `tar-gz` and must equal `expected` at creation time — the create tool
  refuses a self-inconsistent pair.
- `artifact.sha256`+`bytes` are required for `tar-gz`/`git-bundle` (computed
  from the file by the create tool) and omitted for `git-commit`, where
  `commit` is the binding.
- `signature`/`signature_note` are excluded from the signed bytes; the
  canonical form is `json.dumps(manifest-minus-those-fields, indent=2,
  sort_keys=True)`.

## Operator flow

```bash
# 1. create (unsigned; hashes the artifact itself)
venv/bin/python scripts/deployment/deploy-manifest.py \
  --repository oib/aitbc --commit "$(git rev-parse HEAD)" \
  --deploy-mode archive-overlay --target-scope sandbox-test \
  --target-host aitbc-test-hub --tree-expected "$EXPECTED" \
  --tree-artifact "$EXPECTED" --artifact /path/to/deploy.tar.gz \
  --out /secure/path/deploy-manifest.json

# 2. sign (key file stays on the operator workstation, mode 600)
venv/bin/python scripts/deployment/sign-deploy-manifest.py \
  /secure/path/deploy-manifest.json --key-file ~/windsurf/aitbc/credentials/manifest_signing.key

# 3. verify anywhere the artifact/repo is present
venv/bin/python scripts/deployment/verify-deploy-manifest.py \
  /secure/path/deploy-manifest.json \
  --artifact /path/to/deploy.tar.gz --commit "$SHA" --host aitbc-test-hub
```

`verify-deploy-manifest.py` exits 0 on `OK`, 1 on `FAIL`, 2 on usage/IO
error. `--trusted-address` overrides the trusted constant (tests only).
`--host` against an unscoped manifest (`target.hosts: []`) passes with a
printed NOTE — scope manifests deliberately when host binding matters.

## Enforcement posture

- **Mesh (sandbox)**: `aitbc-tree-sync.py --expected HEX` compares the real
  extracted tree to the signed expected digest instead of the tar-derived
  one; `DEPLOY_MANIFEST` hooks in the mesh sync scripts verify before
  extract. Default remains warn/backward-compatible until the operator
  flips to require.
- **Fleet**: `update.sh --deploy-manifest PATH` /
  `AITBC_DEPLOY_MANIFEST` runs the verifier after fetch and before merge
  under `AITBC_DEPLOY_MANIFEST_MODE=off|warn|require` (default `warn`).
  With a rollout pin (`AITBC_DEPLOY_SHA` / `--at`), the manifest must
  attest the pinned commit, not merely the latest fetched tip.
  This layers on top of the #4094 commit-signature guard
  (`git-update-guard.sh`); it does not replace it. Optional pins:
  `AITBC_DEPLOY_MANIFEST_SIGNER` (trusted-signer override),
  `AITBC_DEPLOY_MANIFEST_ARTIFACT` (re-hash a file artifact),
  `AITBC_DEPLOY_MANIFEST_TARGET` (require `target.scope`).
