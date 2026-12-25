# Backup & restore runbook

How to take a consistent copy of a live AITBC node, verify it, and rebuild a
node from it. Validated by a live drill on 2026-10-13
(`TOPOLOGY/2026-10-13-backup-drill.md`): an operator-held chain DB copy passed
`PRAGMA integrity_check`, matched the live chain at 4 sampled heights, and
loaded under the node's own model layer.

## What to back up

Per host, in order of what hurts most to lose:

| data | where it lives | covered by `aitbc-backup.timer`? |
|---|---|---|
| chain DB | `/var/lib/aitbc/data/<island>/chain.db` | yes — `sqlite3 .dump` → `chain_*.db.gz` |
| coordinator DB | postgres `aitbc_*` databases | yes — `pg_dump` → `postgres_*.sql.gz` (where the DBs exist) |
| marketplace/service SQLite DBs | under `CHAIN_DB_DIR` (`*.db`) | yes — same `.dump` sweep |
| keystore + wallets | keystore dir, wallets dir, `/root/.aitbc/wallets` (legacy) | yes — `keystore.tar.gz`, `wallets.tar.gz` |
| env files | `/etc/aitbc/*.env` | yes — `etc-aitbc.tar.gz` |
| redis state | `redis.rdb` | yes — `BGSAVE` + copy |

The nightly timer lands at `/var/backups/aitbc/YYYYMMDD_HHMMSS/` on the same
host and prunes at `RETENTION_DAYS` (default 30).

**Off-host copies (updated 2026-11, R13-00):** the documented
`BACKUP_OFFSITE_SCRIPT` push hook remains unset fleet-wide — the actual
offsite mechanism is the **pull model**: `offsite-pull-backups.timer`
runs on the IDE host as a *user* unit at 02:30, rsyncs each host's
latest generation over ssh, verifies a sha256 manifest in-session, and
lands age-encrypted copies under
`~/windsurf/aitbc/backups/fleet-nightly/<host>/<gen>/` (KEEP=14
generations, `pull.log` records each run). On-host `BACKUP_GPG_RECIPIENT`
encryption of key-material tarballs is still unset — on-host copies are
root-600 plaintext by design; the offsite copies are the encrypted ones.
See `docs/ops/offsite-infra-loss.md` for the IDE-host-loss procedure.

**`etc-aitbc.tar.gz` carries live secrets by design.** The env files hold
production credentials — the coordinator's `RECEIPT_SIGNING_KEY_HEX`, API
keys, service passwords — and the tarball is the working disaster-recovery
copy: the Oct 2026 receipt-key restore came from exactly this artifact.
Custody bounds are root-600 files inside root-750 generation directories,
30-day name-date retention, and the same trust domain as `/etc/aitbc`
itself. Do not copy it off the host except through the GPG-encrypted
off-site path (`BACKUP_GPG_ARTIFACTS` already lists `etc-aitbc.tar.gz`),
and do not filter secret vars out of it — that would silently break the
restore path it exists to serve.

## Taking a consistent copy of a live chain DB

The chain DB runs in WAL mode. **Never `cp` a live `.db` file** — a raw copy
can catch the main file mid-checkpoint while transactions still sit in the
`-wal`, producing a torn or stale image. Use one of:

```bash
# Option A — SQLite online backup API (preferred: minimal read footprint,
# preserves pages as they are):
sqlite3 /var/lib/aitbc/data/<island>/chain.db \
  ".backup '/var/backups/aitbc/manual/chain-$(date +%Y%m%d-%H%M%S).db'"

# Option B — VACUUM INTO (also defragments; slower, result is checkpoint-free):
sqlite3 /var/lib/aitbc/data/<island>/chain.db \
  "VACUUM INTO '/var/backups/aitbc/manual/chain-$(date +%Y%m%d-%H%M%S).db'"
```

Both run inside SQLite's own locking, so the copy is a consistent snapshot of
a committed state. Copying a `-wal`/`-shm` alongside the `.db` is only needed
when the service is stopped; for a live copy, let SQLite produce the snapshot.

Inspecting a live DB read-only: prefer `mode=ro` and short, niced queries.
Never open a live WAL DB with `immutable=1` — that asserts there is no WAL and
silently ignores everything in it.

## Verifying a copy

On the destination, before trusting it:

```bash
sha256sum <source.db>            # compare with the remote hash after transfer
sqlite3 "file:copy.db?mode=ro" "PRAGMA integrity_check;"   # expect: ok
sqlite3 "file:copy.db?mode=ro" "PRAGMA quick_check;"       # expect: ok
sqlite3 "file:copy.db?mode=ro" "SELECT COUNT(*), MAX(height) FROM block;"
```

Then compare the head against a live node:

```bash
H=$(sqlite3 "file:copy.db?mode=ro" "SELECT MAX(height) FROM block;")
sqlite3 "file:copy.db?mode=ro" "SELECT hash, parent_hash FROM block WHERE height=$H;"
curl -s "http://127.0.0.1:8202/rpc/block/$H"   # compare hash + parent_hash
```

A backup that hash-matches the live chain at its head is a proven,
canonical-history prefix. Sample a few earlier heights too — the drill used
heights spread across the range and all four matched.

## Paying services: hold and compare before they restart

A restore brings back the past. The chain itself catches up through sync —
consensus is self-healing — but the services that move money keep their own
off-chain records of what they already paid, and those records freeze at
snapshot time. A bridge payout that went out after the snapshot looks unsent
in the restored ledger; an escrow settlement already released looks unsigned;
a grant payout already disbursed looks due. A service that restarts against
stale records **pays again** — the double-payment shape no chain-level
correctness protects against, because the money stores are the fleet's memory
of what it already did.

So a restore is not finished when the database opens: the paying services
stay down until the restored state has been compared against the world that
moved on without it.

### The paying inventory

Services that sign outbound value autonomously:

- `aitbc-bridge-monitor` — external-chain payouts. Worst blast radius: value
  leaves the fleet entirely and cannot be un-sent.
- `aitbc-wallet` — auto-mint and withdrawal signing.
- `aitbc-coordinator-api` — the sweepers live here: grant payouts, slash
  authority, bounty payouts, acceptance-window releases.
- `aitbc-blockchain-node` / `aitbc-blockchain-rpc` — escrow settlement and
  fee sweeps sign inside the node itself. The node cannot simply stay down —
  it is needed for sync — so hold its sweeps instead:
  `escrow_settlement_sweep_interval=0` in the node env stops the settlement
  sweeper, and `ESCROW_FEE_SWEEP_PASS_DRY_RUN=1` makes the fee sweep log-only.
- `aitbc-ops-signer` — signs operator-lane transactions autonomously and
  keeps its own ledger under `/var/lib/aitbc/ops-signer-ledger`. Same freeze
  logic as every signer: the restored ledger is its memory of what it
  already sent.
- `aitbc-agent-coordinator` — the faucet signs payouts from the `FAUCET_*`
  wallet for coin requests. A granted payout already disbursed looks due in
  the restored records.
- `aitbc-pool-hub` — **signs autonomously when rewards are switched on**
  (`POOL_REWARD_PRIVATE_KEY`, see `poolhub/clients/blockchain.py`). Treat it
  as a paying service whenever the reward gate is enabled; only with rewards
  verifiably off does it belong to the read-only group below.

Market-facing services (`aitbc-market`, `aitbc-exchange`, `aitbc-trading`)
do not sign autonomously in the same way, but they read the
same frozen stores — keep them down until the comparison is done; they cost
nothing to hold and their wrong answers mislead operators during the most
confusing minutes of the restore.

### The hold

Before placing any backup file, stop **and mask** the paying units so nothing
— a dependency pull, a timer, a well-meaning colleague — starts them early:

```bash
sudo systemctl stop aitbc-bridge-monitor aitbc-wallet aitbc-coordinator-api \
    aitbc-market aitbc-exchange aitbc-trading aitbc-pool-hub \
    aitbc-ops-signer aitbc-agent-coordinator
sudo systemctl mask aitbc-bridge-monitor aitbc-wallet aitbc-coordinator-api \
    aitbc-ops-signer aitbc-agent-coordinator
# pool-hub: stop and mask too whenever POOL_REWARD_PRIVATE_KEY is set —
# with rewards on it is a paying service, not a market-facing one.
# node env: escrow_settlement_sweep_interval=0 while the restore is in flight
```

Unmask only after the comparison below passes. `mask` is the load-bearing
part: a stopped unit can be pulled up by a dependency; a masked one cannot.

### The comparison

Once the node is up and sync has caught up (`/rpc/height` advancing at the
fleet's head — compare against a healthy peer, not against your own restored
node's self-report), walk the money stores before unmasking anything:

1. **How far back did the restore go?** Compare the snapshot's height with
   the fleet head. Every block in that gap is a window where the world moved
   and your records did not.
2. **Bridge ledger — start from the chain, not from the ledger.** The
   dangerous case is invisible in the restored database: a deposit that
   arrived and was paid *after* the snapshot has **no row at all** in the
   restored ledger, so a ledger-first check cannot even see it — and the
   monitor will scan the deposit again and pay it a second time. The
   comparison therefore begins with what the chain proves went out:

   ```bash
   # Every payout the bridge account sealed — filter to the gap heights:
   curl -s "http://127.0.0.1:8202/rpc/transactions?transaction_type=TRANSFER&sender=<bridge-payout-address>&limit=500"
   ```

   **Every payout sealed inside the gap window must be accounted for** —
   either it is the seal of a row the restored ledger already knows, or you
   have found a deposit the restored ledger cannot see. For each such
   payout, find the deposit it paid (the recipient and amount are in the
   transaction) and decide deliberately before the monitor runs; a payout
   you cannot account for stops the restore — unmasking the monitor with an
   unexplained seal in the gap is how the double payment happens.
3. **Then the reverse direction**: every row the restored ledger shows as
   unpaid or in-flight must be checked against the chain before the monitor
   runs. The monitor's own admin tooling is the interface —
   `bridge_monitor.admin status <tx_hash>` / `list` — never a raw SQL edit.
   Rows that provably paid post-snapshot are settled ledger-first:

   - **A row that was paid post-snapshot** (the chain shows the payout
     sealed, typically re-signed with an envelope the restored ledger never
     knew) is finished with
     `write-off <tx_hash> --reason "<chain evidence>" --envelope-dead --unpaid-with-recipient`.
     Both flags are load-bearing and both are true here: the row's *stored*
     envelope is dead because the account nonce passed it when the real
     payout sealed (the same nonce proof `abandon-and-resign` uses), and the
     row still carries a valid recipient the ledger considers unpaid. The
     reason records the sealed payout hash as evidence. **Never
     `abandon-and-resign` a paid row** — abandoning re-queues the deposit
     for a fresh payout, which is the double payment you are preventing.
     `abandon-and-resign` is only for rows provably *unpaid* whose stuck
     signed envelope blocks the re-payout.
   - A row provably unpaid whose envelope is dead is re-queued with
     `abandon-and-resign` as before; a row genuinely lost is written off
     with `--reason` alone.

   Newer payouts carry the deposit number signed into the payout itself
   (#5091/#5094), so the monitor recognizes its own post-restore scans —
   but payouts sealed before that code deployed carry no such marker. For
   those, this comparison is the *only* protection: there is no second
   chance.
4. **Escrow settlements**: compare sealed settlement transactions on-chain
   against what the restored state considers outstanding. Settlement signing
   is dedupe-guarded per escrow, but the restore edge is exactly where the
   guards meet states they were not tested against — check before enabling.
5. **Grant/bounty payouts** (coordinator): the chain is the truth for what
   was paid; the coordinator's sweeps re-derive from chain state, so the risk
   is lower — but verify the first sweep cycle's log before trusting it.
6. **The smaller paying records** — each signs or records value and each
   freezes at snapshot time:
   - **wallet** (`aitbc-wallet`): withdrawal signing records, sell locks and
     exchange settlement records are its memory of what it already paid.
     Compare the wallet's own store before unmasking — see #5092/#5093 for
     the known gaps there.
   - **ops-signer**: its ledger under `/var/lib/aitbc/ops-signer-ledger` —
     compare signed rows against the chain the same way.
   - **faucet** (agent-coordinator): compare granted coin-request payouts
     against sealed TRANSFERs from the `FAUCET_*` address in the gap window.
   - **exchange.db ordering**: the exchange settles against bridge payouts,
     so `exchange.db` must not be restored *older* than
     `bridge_deposits.db` — a bridge ledger that remembers less than the
     exchange ledger re-pays settlements the exchange already counts as
     done. Restore both from the same backup generation, and when that is
     impossible prefer the *newer* exchange copy with the older bridge copy,
     never the reverse.
   - **pool-hub** (with rewards on): compare reward payouts against sealed
     transfers from the reward address in the gap window.

### Validator nodes: the rollback-and-revote hazard

A consensus validator carries a second, non-money restore risk the money
comparison cannot see: **votes the copy does not remember**. Double-vote
evidence counts against a validator with no expiry (#5312), and a node
rolled back to a copy made before a height it had already voted on no
longer knows it voted — it votes again at that height, the peers record
conflicting votes, and three such events switch the validator off on every
peer. The three events can be arbitrarily far apart (the count never
decays), and the restored node itself has recorded nothing — it still
counts itself in.

The rule until further notice:

- **Never start a validator from a copy older than a height it has already
  voted on while the chain is running past that height.** If the copy's
  tip is behind the fleet head and the validator was active in the gap,
  do not boot the copy into consensus participation.
- The chain database itself needs no copy at all — sync is self-healing.
  A validator restore that cannot rule the gap out should wipe the chain
  DB and resync from peers rather than boot the stale copy; the wallet and
  service state restore exactly as the money comparison above describes.
- If a rollback-and-revote already happened, do not restart the node into
  a second one. The peers' evidence counts are what they are; operator
  coordination (reactivation and, where needed, chain-level review) is the
  repair path, not another boot of the same copy.

### The ordered restart

1. Node up, sweeps held → sync to fleet head.
2. Comparison above passes — every gap-window payment accounted for.
3. Unmask and start payers **one at a time**, least blast radius first:
   coordinator-api, watch one full sweep cycle; then the ops-signer and the
   agent-coordinator faucet, watching their first signing decisions; then
   wallet; then bridge-monitor last, watching its first ledger pass line by
   line.
4. Only then start the market-facing services — and pool-hub only after its
   reward rows are accounted for when rewards are switched on.
5. Remove the node's sweep overrides and confirm the escrow sweeps resume
   (one log line each) — a restore that ends with sweeps silently disabled
   is its own incident.

## Restoring on a replacement node

1. Stop the node's AITBC services on the replacement host — and hold the
   paying ones: mask `aitbc-bridge-monitor` and `aitbc-wallet`, hold the
   node's escrow sweeps (`escrow_settlement_sweep_interval=0`,
   `ESCROW_FEE_SWEEP_PASS_DRY_RUN=1`), exactly as in
   *Paying services: hold and compare before they restart* above. The
   restore is not safe until step 5's comparison has run, and nothing that
   signs value may come up before it.
2. Place the verified copy at the chain path:
   `install -m 600 -o root copy.db /var/lib/aitbc/data/<island>/chain.db`
   (remove any stale `chain.db-wal`/`chain.db-shm` next to it).
3. Start the node. Schema repair is built into startup:
   `chain_metadata.create_all` plus `_migrate_existing_columns` adds missing
   columns additively. The drill backup predated `block.aux_state_root` and
   carried no `alembic_version` table; startup repair covers that drift — the
   node does **not** run `alembic upgrade` on the chain DB at start (that is a
   manual step via `DATABASE_URL`), so no version stamp is required.
4. Confirm the node resumes: `curl -s http://127.0.0.1:8202/rpc/height` should
   report the restored height and then advance as sync catches up.
5. Before starting anything that signs value, run the money-store
   comparison from the hold-and-compare section — bridge ledger rows,
   escrow settlements, coordinator sweeps — and only then unmask and start
   payers one at a time, bridge-monitor last.
6. Restore the other data types from the same backup generation:
   `postgres_*.sql.gz` via `psql` — **owner roles first**: every role
   that owns an object in the dump must exist before the load
   (`create role <owner>` in the restore cluster), same class as the
   node0 table-ownership repair; `keystore.tar.gz`/`wallets.tar.gz` into
   place (check ownership and modes), `etc-aitbc.tar.gz` into `/etc/aitbc`
   with per-service review, `redis.rdb` into the redis dir before redis
   starts.

Nightly artifacts under `/var/backups/aitbc/` are `sqlite3 .dump` output —
SQL text, not a DB file. Rebuild from them with
`zcat chain_<name>.db.gz | sqlite3 restored.db`, then run the same
verification block — opening the `.gz` directly reports "not a database".
Operator file copies (like the drill file) can be used directly.
`coordinator.db` lands in the same `.dump` sweep when it lives under
`data/` (`chain_*_coordinator.db.gz` — rebuild via `zcat | sqlite3`);
`svc_*.gz` copies of stray service DBs are **binary** `.backup` files
and load as-is (`PRAGMA integrity_check` + alembic head check).

## Off-site pull

The fleet-side `BACKUP_OFFSITE_SCRIPT` hook stays unset **on purpose**: this
deployment uses a pull model — no fleet host holds credentials for the
destination, and nothing inbound needs to reach the hosts. The operator's
machine pulls each host's newest complete generation over the existing ssh
aliases with `aitbc-ops:scripts/ops/offsite-pull-backups.sh`.

What is pulled: the newest generation dir under `/var/backups/aitbc/` that
has been untouched for `STABLE_MIN` (10) minutes — the nightly job finishes
in under a minute at ~01:0x, so the 02:30 pull always sees a complete one.
Where it lands: `DEST/<host>/<generation>/` (default
`~/windsurf/aitbc/backups/fleet-nightly/`), staging at `<gen>.partial/` until
the sha256 manifest — computed on the host in the same ssh session that
picked the generation — verifies. Every pulled file is then stored
**age-encrypted** (`<name>.age`, including `SHA256SUMS.age` carrying the
plaintext manifest for restore-time re-verification); plaintext staging is
removed. `AGE_RECIPIENT` is required — the script refuses to store plaintext.
Keep the age **identity** file separately; it is the only thing that can
decrypt the pulls.

Retention: newest `KEEP` (14) name-matched generations per host; the newest
verified generation is never deleted; foreign directory names are never
touched. A 20 GB free-space floor (`MIN_FREE_GB`) is enforced before pulling.

Run visibility (BK-4): the unit appends stdout/stderr to
`fleet-nightly/pull.log` (0600, rotated at 1 MB keeping 3 by the script).
After a fully successful run the script writes `DEST/last-success.txt`
(UTC timestamp + generation per host, 0600) and pushes
`aitbc_offsite_pull_last_success_timestamp_seconds{host="ide"}` into hub's
node-exporter textfile dir over the ssh alias — atomic temp+rename, and a
failure there only warns, never fails the pull. `offsite-pull-backups.sh
--status` prints the marker age and exits non-zero when it is missing or
older than 36 h; Prometheus' `OffsitePullStale` alert covers it the rest
of the time.

```bash
# upgrade to the BK-4 unit (adds the log file + 0600 umask):
cp /opt/aitbc-ops/scripts/ops/offsite-pull-backups.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart offsite-pull-backups.timer
tail -f ~/windsurf/aitbc/backups/fleet-nightly/pull.log
```

Verify a pulled generation after decrypt:

```bash
age -d -i <identity> <host>/<gen>/SHA256SUMS.age > SHA256SUMS
for f in *.age; do age -d -i <identity> "$f" > "${f%.age}"; done
sha256sum -c SHA256SUMS   # all files OK
```

Restore from a pulled generation: decrypt to a scratch dir, then follow the
ordinary restore path above — `zcat chain_*.db.gz | sqlite3 chain.db` for the
dump artifacts (or use the file directly when it is already a DB file),
`integrity_check`, hash-compare, place at the chain path, start.

### Install (operator, on the pull host)

```bash
# one-time: create the identity that owns AGE_RECIPIENT (keep it safe &
# separate -- it decrypts every pulled generation)
age-keygen -o ~/.config/aitbc-backup-age-identity.txt
# -> prints "Public key: age1..."; that line's key is AGE_RECIPIENT

mkdir -p ~/.config/systemd/user
cp /opt/aitbc-ops/scripts/ops/offsite-pull-backups.{service,timer} ~/.config/systemd/user/
# edit the service's Environment=AGE_RECIPIENT= to the public key
systemctl --user daemon-reload
systemctl --user enable --now offsite-pull-backups.timer
journalctl --user -u offsite-pull-backups   # read the last run

# only if the timer should also run while the operator is logged out:
loginctl enable-linger oib
```

## Schedule and retention — recommendation

- **Keep the existing nightly timer** (`aitbc-backup.timer`, ~01:00 + splay,
  30-day retention) — it already covers every data type above on all five
  hosts. Changing cadence is not justified by the drill.
- **Add off-site copies**: the timer's `BACKUP_OFFSITE_SCRIPT` hook is the
  intended path; nightly pull or push of the latest generation to a second
  host (or the IDE host) closes the single-host-loss gap. Until then, the
  operator's manual copies are the only off-fleet recovery point.
- **Encrypt key-material archives** by setting `BACKUP_GPG_RECIPIENT` so
  `keystore.tar.gz`/`wallets.tar.gz`/`etc-aitbc.tar.gz` are not stored
  unencrypted alongside the data they protect.
- **Retention**: keep 30 days on-host plus the operator's off-fleet copies as
  the long-tail archive; one full verified generation per month off-host is a
  reasonable floor.

## Drill checklist (repeat quarterly or after schema migrations)

1. Pick a generation, copy it to scratch (0700 dir, file 0600).
2. `sha256sum` before and after transfer.
3. `integrity_check` + `quick_check` = `ok`.
4. Compare head hash + 3 sampled heights against live RPC.
5. Open read-only through the app's own model layer; note column drift that
   startup repair will additively fix.
6. Walk the hold-and-compare on paper: which units get masked, which env
   holds the escrow sweeps, which bridge rows would need checking. A drill
   that never practices the hold practices an incomplete restore.
7. Record timings and age; delete the scratch copy; write the drill record.

## Nightly restore check

`scripts/maintenance/backup-verify.py` replays the drill automatically against a
backup generation: every `chain_*.db.gz` is rebuilt via
`zcat | sqlite3` and `PRAGMA integrity_check`, `postgres_*.sql.gz`
must carry a pg_dump header (its `OWNER TO` roles are listed), and
`svc_*.gz` binaries are gunzipped and integrity-checked. It writes only
to a scratch dir removed at the end — read-only on the backups. Exit
1 on any artefact failure, 2 when the set is unreadable; optional
`--textfile` exports `aitbc_backup_verify_success` for the textfile
collector. Run by hand (`backup-verify.py --set <dir>`) or from the
gate — no systemd unit is installed for it. The default scratch is the
system temp dir, which is tmpfs (RAM-backed) on the nodes — rebuilt
dumps live in memory; pass `--scratch <dir on disk>` on small hosts,
especially the hub VPS.
