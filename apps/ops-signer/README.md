# aitbc-ops-signer

Bounded, allow-listed payment signer for agent-initiated spends —
rollout step 3 of [docs/design/node-held-wallet-access.md](../../docs/design/node-held-wallet-access.md) (SEC-1).

The service listens on a unix socket (default
`/run/aitbc-ops-signer.sock`, mode 0660, group `aitbc-ops`) and accepts
exactly one request:

```json
{"op": "sign_payment", "to": "0x…", "amount_units": 360000, "memo": "S-10", "dry_run": false}
```

Replies `{ok, result, tx_hash|reason}` where `result` is `signed`,
`dry_run_pass`, `dry_run_replay` (+ `tx_hash`), `refused` (+ `reason`),
or `error`. It never returns a key, a password, or a signed blob.

## Policy (enforced inside the service, not by the caller)

- recipient must be in the allow-list file (`OPS_SIGNER_ALLOW_FILE`,
  default `/etc/aitbc/ops-signer.allow`: one `0x…` per line, `#`
  comments; a malformed line refuses the whole file);
- `amount_units` positive integer, ≤ `OPS_MAX_PER_TX` (default
  36,000,000 = 1 AIT);
- rolling 24 h total ≤ `OPS_MAX_PER_DAY` (default 180,000,000 = 5 AIT),
  kept in a local sqlite counter under `BEGIN IMMEDIATE` so two
  concurrent requests cannot both pass;
- `memo` required, pattern `^[A-Z]{1,8}-[0-9]{1,4}$` (a task id);
- peer must be uid 0 or a member of group `OPS_SIGNER_GROUP` (default
  `aitbc-ops`) — primary gid via `SO_PEERCRED` or a supplementary
  membership resolved with `getgrouplist` (the documented
  `usermod -aG` onboarding);
- `dry_run: true` runs all checks — including the `(memo, to, amount)`
  dedupe — and reports the verdict without signing, sending, or
  consuming day headroom: `dry_run_pass` when the payment would be
  admitted fresh, `dry_run_replay` when an identical payment already
  completed, `refused`/`send_in_flight` when an identical send's outcome
  is still unknown.

The wallet password is read only from the systemd credential
`ops-wallet-pass` in `$CREDENTIALS_DIRECTORY` — never env, argv, or
logs. A missing credential makes signing refuse, not start.

The wallet's `private_key` must be the encrypted dict written by
`aitbc wallet create` (`PBKDF2-SHA256-Fernet`). A bare hex string is
plaintext key material and `_load_wallet` refuses it — a wallet that
"works" without the credential is a bug, not a fallback (#3497).

## Nonce safety depends on the node's reservation drain

The nonce pick reads the chain counter plus the node's mempool occupancy
(#5222). That read is only truthful while a payment being built into a
block stays visible in the mempool — which is what the node's
`MEMPOOL_RESERVATION_ENABLED` reservation drain provides (#1300). Since
#5257 the node default is **on**: the legacy delete-on-read drain took
the payment out of the pool before its block was agreed, and in that
window neither pool nor chain showed the nonce as spent, so a payment
signed right then could reuse it — only one of the two payments can
ever seal (AUDIT-OPSSIGN-NONCE-REUSE-DURING-BUILD-1). Do not run a
signer against a node whose operator has explicitly disarmed the
reservation; the disarm is an escape hatch for node-side debugging,
never a supported signer configuration.

## Flag

The service is inert unless `AITBC_OPS_SIGNER_ENABLED=true`. Off by
default: shipped code, nothing installed, nothing running.

## Audit

Append-only `OPS_AUDIT_LOG` (default
`/var/lib/aitbc-ops-signer/audit.log`): time, memo, recipient, amount,
result, reason, tx hash, peer uid. No key material.

## Operator rollout

See [docs/ops/ops-signer-runbook.md](../../docs/ops/ops-signer-runbook.md)
for wallet creation, funding, credential, allow-list, unit install,
canary, dry-run and rollback — all operator-owned steps.
