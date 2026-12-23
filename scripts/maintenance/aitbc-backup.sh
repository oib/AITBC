#!/bin/bash
# AITBC Production Backup Script
# Backs up: PostgreSQL, blockchain + service SQLite DBs, keystore, wallets,
# non-database /var/lib/aitbc state (catch-all), aitbc systemd units/drop-ins,
# and service configs
# Schedule: Daily via systemd timer
# Retention: 30 days

set -euo pipefail

BACKUP_BASE="${BACKUP_BASE:-/var/backups/aitbc}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_DIR="${BACKUP_BASE}/${TIMESTAMP}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
# Minimum number of good snapshots pruning must keep. Good = the directory
# holds the production chain DB dump: a file matching BACKUP_GOOD_CHAIN_GLOB
# (excluding pre-migration snapshots) of at least BACKUP_GOOD_MIN_BYTES that
# passes gzip -t (integrity check, on by default;
# BACKUP_GOOD_REQUIRE_GZIP_TEST=no restores the size-only rule). The default
# is the *exact* production filename — a wildcard like
# chain_ait-hub*_chain.db.gz is too loose: node2 snapshots carry a stray
# chain_ait-hub_chain.db.gz (~4.6 KB) that matches it and clears any small
# floor, and broken dumps of the real name down to ~130 bytes exist, so the
# floor catches stubs/broken dumps while the name selects the right file.
# The name derives from the chain id rather than pinning one island's id:
# an explicit BACKUP_GOOD_CHAIN_GLOB (e.g. /etc/aitbc/aitbc-backup.env)
# wins, then CHAIN_ID from the service environment, then the CHAIN_ID line
# of BLOCKCHAIN_ENV — the same env file the PostgreSQL section already
# reads. An id that resolves nowhere falls back to the generic product
# quickstart chain id ait-hub; operators preserving dumps for a differently
# named legacy chain should set CHAIN_ID or BACKUP_GOOD_CHAIN_GLOB explicitly.
# Other islands may still set the glob outright.
BLOCKCHAIN_ENV="${BLOCKCHAIN_ENV:-/etc/aitbc/blockchain.env}"
BACKUP_CHAIN_ID="${CHAIN_ID:-}"
if [ -z "$BACKUP_CHAIN_ID" ] && [ -f "$BLOCKCHAIN_ENV" ]; then
    # grep exits 1 when the file carries no CHAIN_ID line; under pipefail that
    # killed the whole script before the ait-hub fallback could apply.
    BACKUP_CHAIN_ID=$(grep '^CHAIN_ID=' "$BLOCKCHAIN_ENV" 2>/dev/null | tail -1 | cut -d= -f2- || true)
fi
BACKUP_KEEP_MIN_GOOD="${BACKUP_KEEP_MIN_GOOD:-7}"
BACKUP_GOOD_REQUIRE_GZIP_TEST="${BACKUP_GOOD_REQUIRE_GZIP_TEST:-yes}"
BACKUP_GOOD_CHAIN_GLOB="${BACKUP_GOOD_CHAIN_GLOB:-chain_${BACKUP_CHAIN_ID:-ait-hub}_chain.db.gz}"
BACKUP_GOOD_MIN_BYTES="${BACKUP_GOOD_MIN_BYTES:-4096}"
# BACKUP_PRUNE_DRYRUN=yes: run the full prune decision loop but log
# "would remove" instead of deleting. First deploy should run this once so the
# operator sees the one-off deletion list before it happens for real.
BACKUP_PRUNE_DRYRUN="${BACKUP_PRUNE_DRYRUN:-}"
# #2950: cold-start tolerance for the sqlite legs. Post-boot Persistent
# catch-up can reach a chain/service db while its node is still opening or
# recovering it — the 25 Nov node1 outage showed a ~3min lock window, far
# beyond the old fixed 2x30s budget. Each attempt additionally carries a
# sqlite busy timeout, so short lock bursts are absorbed inside a single
# attempt and the retry budget only pays for real recovery windows.
BACKUP_DB_ATTEMPTS="${BACKUP_DB_ATTEMPTS:-5}"
BACKUP_DB_RETRY_SLEEP="${BACKUP_DB_RETRY_SLEEP:-45}"
BACKUP_DB_SQLITE_TIMEOUT_MS="${BACKUP_DB_SQLITE_TIMEOUT_MS:-15000}"
LOG_TAG="aitbc-backup"
# Exit status of the run; legs that leave no usable snapshot set it nonzero.
_BACKUP_RC=0
# error() runs inside `find | while read` subshells — a variable would die
# with the subshell, so the flag is a file: any error anywhere flips the
# final exit status (#895).
_BACKUP_ERR_FLAG="$(mktemp)"
# #2932: permission normalization must run on EVERY exit path. The finalize
# block used to be the only place modes were tightened, so any hard `set -e`
# exit between `mkdir -m 0700` and Finalize left the generation
# drwx------ root:root — unreadable to the User=aitbc backup-metrics
# exporter, which cascaded into unit failures and stale freshness metrics
# (node0, 24 Nov). Running it from the EXIT trap covers every exit,
# including the `exit "${_BACKUP_RC}"` at the bottom.
_normalize_perms() {
    [ -d "${BACKUP_DIR:-}" ] || return 0
    find "${BACKUP_DIR}" -type f -exec chmod 600 {} + 2>/dev/null || true
    find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name 'chain_*_chain.db.gz' -o -name 'varlib-state.skipped.txt' \) -exec chmod 640 {} + 2>/dev/null || true
    find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name 'chain_*_chain.db.gz' -o -name 'varlib-state.skipped.txt' \) -exec chgrp aitbc {} + 2>/dev/null || true
    find "${BACKUP_DIR}" -type d -exec chmod 750 {} + 2>/dev/null || true
    find "${BACKUP_DIR}" -type d -exec chgrp aitbc {} + 2>/dev/null || true
}
trap '_normalize_perms; rm -f "$_BACKUP_ERR_FLAG"' EXIT

# Use the active project Python if available, falling back to whatever is on PATH.
# This keeps the backup compatible with both Poetry `.venv` and `venv` layouts.
PYTHON="${PYTHON:-/opt/aitbc/venv/bin/python}"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

# Optional encrypted off-site backup configuration:
#   BACKUP_GPG_RECIPIENT      GPG key ID/recipient used to encrypt key material.
#   BACKUP_OFFSITE_SCRIPT     Operator-provided script that uploads $BACKUP_DIR.
#   BACKUP_SHRED_PLAINTEXT    Set to "yes" to remove unencrypted key archives after
#                             a successful off-site upload (only when GPG recipient
#                             and off-site script are set).
BACKUP_GPG_RECIPIENT="${BACKUP_GPG_RECIPIENT:-}"
BACKUP_OFFSITE_SCRIPT="${BACKUP_OFFSITE_SCRIPT:-}"
BACKUP_SHRED_PLAINTEXT="${BACKUP_SHRED_PLAINTEXT:-}"
# Space-separated list of backup artifacts to encrypt for the off-site copy.
# The default is the long-standing list; extending it to wallets-legacy_*,
# chain_keystore.db.gz or chain_peer_keys.db.gz is an operator decision —
# see the off-site allow-list discussion in the restore runbook (§8).
BACKUP_GPG_ARTIFACTS="${BACKUP_GPG_ARTIFACTS:-keystore.tar.gz wallets.tar.gz etc-aitbc.tar.gz}"

# Log to journal with proper priority levels (info/warning/err).
# When running interactively (TTY), also echo to console.
_log() { local pri="$1" msg="$2"; systemd-cat -t "$LOG_TAG" -p "$pri" <<< "$msg"; [[ -t 1 ]] && echo "$msg" || true; }
log()  { _log info    "$1"; }
warn() { _log warning "WARN: $1"; }
error(){ _log err     "ERROR: $1" >&2; echo 1 >> "$_BACKUP_ERR_FLAG"; }

# Key archives must never exist group/world-readable — create them under a
# tight umask rather than tightening at the end of the run (#897).
umask 077
log "Starting AITBC backup to ${BACKUP_DIR}"
mkdir -p -m 0700 "${BACKUP_DIR}"

# ── PostgreSQL ────────────────────────────────────────────────────────────────
# Back up AITBC PostgreSQL databases that actually exist.
# aitbc_user is a role, not a database; aitbc_poolhub is added for the pool-hub service.
# aitbc/aitbc_ai/aitbc_coordinator/aitbc_exchange/aitbc_wallet were empty
# fleet-wide at the 24 Oct census (BACKUP-COVERAGE-1) and sat unlisted — but
# "empty today" is not "empty forever": coordinator-api's DATABASE_URL once
# pointed migrations at aitbc_coordinator while the app ran SQLite
# (PG-TARGET-1), so a service can start writing there with no code change.
# An empty pg_dump is ~20 KB, so they are listed anyway: the existence check
# below skips hosts where they were never created, and the moment anything
# lands in one the next nightly run covers it (#1528 BACKUP-AUDIT-1).
# aitbc_edge/aitbc_prod/aitbc_staging exist only on node0 — no repo script
# creates them (live census 11 Nov, #1777): aitbc_edge holds a real
# edge/pool-hub schema (17 tables, node0's pool-hub env DSNs point at it),
# aitbc_prod holds a full coordinator-scale schema (126 tables), and
# aitbc_staging is currently empty but listed for the same
# empty-today-is-not-empty-forever reason.
PG_DBS=(
    "aitbc_governance"
    "aitbc_marketplace"
    "aitbc_trading"
    "aitbc_mempool"
    "aitbc_gpu"
    "aitbc_poolhub"
    "aitbc"
    "aitbc_ai"
    "aitbc_coordinator"
    "aitbc_exchange"
    "aitbc_wallet"
    "aitbc_edge"
    "aitbc_prod"
    "aitbc_staging"
)

# Nodes without PostgreSQL (no postgres user, or no reachable server) skip the
# whole section once: the per-db `sudo -u postgres` probes would otherwise log
# err-level 'unknown user postgres' lines — tripping AITBCJournalErrors — and
# the existence check would report a misleading 'database does not exist'
# because psql never reached a server (#4890).
if ! id postgres >/dev/null 2>&1 || ! pg_isready -q >/dev/null 2>&1; then
    log "PostgreSQL backup skipped: no postgres user or reachable server on this host"
else
for pg_db in "${PG_DBS[@]}"; do
    # Map database name to service/env name for credential discovery
    pg_service="aitbc-${pg_db#aitbc_}"
    pg_creds="/etc/aitbc/credentials/postgres_${pg_db}_password"
    pg_env="/etc/aitbc/${pg_service}.env"
    pg_pw=""
    pg_user="${pg_db}"

    # aitbc_poolhub is managed by aitbc-pool-hub and uses the poolhub user
    if [ "$pg_db" = "aitbc_poolhub" ]; then
        pg_service="aitbc-pool-hub"
        pg_env="/etc/aitbc/${pg_service}.env"
        pg_user="poolhub"
    fi

    # The mempool has no service or env file of its own -- it belongs to
    # blockchain-node, which selects its backend via MEMPOOL_DB_URL. That URL is
    # sqlite on every host in this fleet, so the aitbc_mempool database exists
    # (setup_postgresql_databases.sh creates it unconditionally) but nothing ever
    # writes to it. Dumping it is pointless, and the stale role password made the
    # attempt fail nightly. Skip unless the node is actually pointed at postgres.
    if [ "$pg_db" = "aitbc_mempool" ]; then
        pg_env="$BLOCKCHAIN_ENV"
        mempool_url=$(grep "^MEMPOOL_DB_URL=" "$pg_env" 2>/dev/null | cut -d= -f2- || true)
        case "$mempool_url" in
            postgres*) ;;
            *)
                log "PostgreSQL backup skipped for ${pg_db}: MEMPOOL_DB_URL is not postgres, so this database is unused"
                continue
                ;;
        esac
    fi

    if [ -f "$pg_creds" ]; then
        pg_pw=$(cat "$pg_creds")
    elif [ -f "$pg_env" ]; then
        pg_pw=$(grep "^DB_PASS=" "$pg_env" 2>/dev/null | cut -d= -f2- || true)
        # aitbc-pool-hub stores its DSN in POOLHUB_POSTGRES_DSN
        if [ -z "$pg_pw" ]; then
            pg_pw=$(grep "^POOLHUB_POSTGRES_DSN=" "$pg_env" 2>/dev/null | cut -d= -f2- | sed -E 's|^[^/]+://[^:]*:([^@]+)@.*$|\1|' || true)
        fi
        # The mempool DSN carries its own credentials; blockchain.env has no DB_PASS.
        if [ -z "$pg_pw" ] && [ "$pg_db" = "aitbc_mempool" ]; then
            pg_pw=$(grep "^MEMPOOL_DB_URL=" "$pg_env" 2>/dev/null | cut -d= -f2- | sed -E 's|^[^/]+://[^:]*:([^@]+)@.*$|\1|' || true)
        fi
    fi

    if [ -f "$pg_env" ]; then
        pg_user_env=$(grep "^DB_USER=" "$pg_env" 2>/dev/null | cut -d= -f2- || true)
        [ -n "$pg_user_env" ] && pg_user="$pg_user_env"
    fi

    # Only back up databases that actually exist; this removes DUMP_FAILED
    # artifacts and tiny backup files for unused or corrupt PostgreSQL databases.
    if ! sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='${pg_db}'" 2>/dev/null | grep -q 1; then
        warn "PostgreSQL backup SKIPPED for ${pg_db}: database does not exist"
        continue
    fi

    log "Backing up PostgreSQL ${pg_db}..."
    # Dump as the postgres superuser via peer auth — a same-named role dump
    # fails silently on tables owned by postgres (node0's aitbc_marketplace
    # had 4 such tables; BACKUP-PG-OWNER-1). pg_pw/pg_user stay for any
    # external consumer; the superuser can lock every table.
    if ! sudo -u postgres psql -d "${pg_db}" -tc "SELECT 1" >/dev/null 2>&1; then
        warn "PostgreSQL backup SKIPPED for ${pg_db}: postgres cannot connect"
    else
        if sudo -u postgres pg_dump "${pg_db}" \
            | gzip > "${BACKUP_DIR}/postgres_${pg_db}.sql.gz"; then
            chmod 600 "${BACKUP_DIR}/postgres_${pg_db}.sql.gz"
            log "PostgreSQL backup: OK for ${pg_db} ($(du -sh "${BACKUP_DIR}/postgres_${pg_db}.sql.gz" | cut -f1))"
        else
            # pipefail makes the pipeline report pg_dump's failure, but gzip has
            # already created the output file -- an empty 20-byte archive that
            # looks like a backup in a directory listing. Remove it so a failed
            # dump leaves no artifact to mistake for one.
            rm -f "${BACKUP_DIR}/postgres_${pg_db}.sql.gz"
            error "PostgreSQL backup FAILED for ${pg_db}"
        fi
    fi
done
fi

# ── Blockchain SQLite DB ──────────────────────────────────────────────────────
CHAIN_DB_DIR="${CHAIN_DB_DIR:-/var/lib/aitbc/data}"
if [ -d "$CHAIN_DB_DIR" ]; then
    log "Backing up blockchain SQLite databases..."
    # .pre-* dirs are pre-reset/migration archives staged by operators —
    # dumping them every night would keep an archived old chain in every
    # generation (and could satisfy the good-chain glob with a stale dump).
    find "$CHAIN_DB_DIR" -name "*.db" -not -path "*/.pre-*" | while read -r dbfile; do
        # 0-byte *.db files are accidental sqlite3 creations (it silently
        # creates an empty db on a wrong path) — strays, not databases. The
        # svc sweep below already skips them; mirror it here or the dump
        # lands as chain_<name>.db.gz and backup-verify fails the set on
        # "no block table" (#2427: chain_chain.db.gz on hub).
        if [ ! -s "$dbfile" ]; then
            log "SQLite $(basename "$dbfile"): skipped (0 bytes)"
            continue
        fi
        rel=$(echo "$dbfile" | sed "s|${CHAIN_DB_DIR}/||")
        dest="${BACKUP_DIR}/chain_$(echo "$rel" | tr '/' '_').gz"
        # Use SQLite online backup via .dump to get consistent snapshot.
        # sqlite3 exits 0 even when .dump aborts on a corrupt page: it writes
        # the rows it could read and finishes with "ROLLBACK; -- due to
        # errors" (stderr is discarded above). A dump carrying that marker is
        # not a valid snapshot — delete it so the prune step can't take it
        # for a good one and throw away older good dumps (#894).
        # Post-boot Persistent catch-up can reach a chain.db that is still
        # being created or locked by its starting/recovering node — retry on
        # the BACKUP_DB_* budget before declaring failure (#1304, #2950).
        _dump_ok=false
        for ((_attempt = 1; _attempt <= BACKUP_DB_ATTEMPTS; _attempt++)); do
            if sqlite3 -cmd ".timeout ${BACKUP_DB_SQLITE_TIMEOUT_MS}" "$dbfile" ".dump" 2>/dev/null | gzip > "$dest" \
                && ! zcat "$dest" | grep -qE '^ROLLBACK; -- due to errors$'; then
                _dump_ok=true
                break
            fi
            if [ "$_attempt" -lt "$BACKUP_DB_ATTEMPTS" ]; then
                warn "SQLite $(basename "$dbfile") dump attempt $_attempt/$BACKUP_DB_ATTEMPTS failed — retrying in ${BACKUP_DB_RETRY_SLEEP}s"
                sleep "$BACKUP_DB_RETRY_SLEEP"
            fi
        done
        if [ "$_dump_ok" = true ]; then
            chmod 600 "$dest"
            log "SQLite $(basename "$dbfile"): OK"
        else
            rm -f "$dest"
            error "SQLite $(basename "$dbfile") FAILED (dump aborted or unreadable — artifact deleted)"
        fi
    done
else
    warn "Chain DB dir not found at ${CHAIN_DB_DIR}, skipping"
fi

# ── Service SQLite DBs outside data/ (BACKUP-1) ──────────────────────────────
# hermes/*.db, ops-signer/ledger.db (#3498 state dir) and any future stray
# live under /var/lib/aitbc outside the CHAIN_DB_DIR sweep (only
# bridge_deposits.db moved under data/ in DATA-LAYOUT Phase 3 and is
# covered by the main sweep as a chain_* artifact). Sweep strays as
# svc_* artifacts.
# .backup (not .dump): hermes/state.db is ~230 MB and a binary copy is far
# cheaper; the source is opened -readonly so this can never create or write a
# database. 0-byte files are skipped, not failed.
SVC_DB_DIR="${SVC_DB_DIR:-/var/lib/aitbc}"
if [ -d "$SVC_DB_DIR" ]; then
    log "Backing up service SQLite databases outside data/..."
    find "$SVC_DB_DIR" -maxdepth 2 -name "*.db" -type f \
        -not -path "*/data/*" -not -path "*/backups/*" -not -path "*/fork-export/*" \
        -not -path "*/.pre-*" -not -name "*.bak.*" | while read -r dbfile; do
        if [ ! -s "$dbfile" ]; then
            log "SQLite svc $(basename "$dbfile"): skipped (0 bytes)"
            continue
        fi
        rel="${dbfile#"${SVC_DB_DIR}"/}"
        dest="${BACKUP_DIR}/svc_$(echo "$rel" | tr '/' '_')"
        # Same post-boot transient as the chain sweep (#1304, #2950): a
        # service db can be locked while its unit is still starting.
        _svc_ok=false
        for ((_attempt = 1; _attempt <= BACKUP_DB_ATTEMPTS; _attempt++)); do
            if sqlite3 -cmd ".timeout ${BACKUP_DB_SQLITE_TIMEOUT_MS}" -readonly "$dbfile" ".backup '${dest}'" 2>/dev/null \
                && gzip -f "$dest"; then
                _svc_ok=true
                break
            fi
            if [ "$_attempt" -lt "$BACKUP_DB_ATTEMPTS" ]; then
                warn "SQLite svc $(basename "$dbfile") backup attempt $_attempt/$BACKUP_DB_ATTEMPTS failed — retrying in ${BACKUP_DB_RETRY_SLEEP}s"
                sleep "$BACKUP_DB_RETRY_SLEEP"
            fi
        done
        if [ "$_svc_ok" = true ]; then
            chmod 600 "${dest}.gz"
            log "SQLite svc $(basename "$dbfile"): OK ($(du -sh "${dest}.gz" | cut -f1))"
        else
            rm -f "$dest" "${dest}.gz"
            error "SQLite svc $(basename "$dbfile") FAILED"
        fi
    done
fi

# ── ops-signer ledger + audit log (#5098) ─────────────────────────────────────
# The cap/dedupe ledger lives in the root-only state dir /var/lib/aitbc-ops-signer
# (#3496: deliberately OUTSIDE the aitbc-writable /var/lib/aitbc tree) — the svc
# sweep above never sees it. The audit log path is deployment-configured
# (OPS_AUDIT_LOG in the unit env file; the fleet points it at a .log under
# /var/lib/aitbc, which the *.db sweep never matches either). Both are the
# signing path's cap/dedupe/audit record: a restore without them resets the
# daily cap, erases the #2827/#3491 dedupe rows, and drops the audit trail.
# Resolution order for each artifact: BACKUP_ override > unit env file > state
# dir default. Hosts without the ops-signer skip quietly — absence is normal on
# most of the fleet, not an error.
OPS_SIGNER_STATE_DIR="${BACKUP_OPS_SIGNER_STATE_DIR:-/var/lib/aitbc-ops-signer}"
OPS_SIGNER_ENV_FILE="${BACKUP_OPS_SIGNER_ENV:-${ETC_AITBC_DIR:-/etc/aitbc}/ops-signer.env}"

_ops_env_value() {
    # KEY=value from the unit env file (last wins, quotes stripped); nothing
    # if the file or the key is absent.
    [ -f "$OPS_SIGNER_ENV_FILE" ] || return 0
    sed -n "s/^$1=//p" "$OPS_SIGNER_ENV_FILE" | tail -1 | tr -d "\"'"
}

OPS_LEDGER="${BACKUP_OPS_LEDGER_PATH:-$(_ops_env_value OPS_LEDGER_PATH)}"
OPS_LEDGER="${OPS_LEDGER:-${OPS_SIGNER_STATE_DIR}/ledger.db}"
OPS_AUDIT="${BACKUP_OPS_AUDIT_LOG:-$(_ops_env_value OPS_AUDIT_LOG)}"
OPS_AUDIT="${OPS_AUDIT:-${OPS_SIGNER_STATE_DIR}/audit.log}"

if [ -s "$OPS_LEDGER" ]; then
    dest="${BACKUP_DIR}/svc_ops-signer-ledger.db"
    _ops_ok=false
    for ((_attempt = 1; _attempt <= BACKUP_DB_ATTEMPTS; _attempt++)); do
        if sqlite3 -cmd ".timeout ${BACKUP_DB_SQLITE_TIMEOUT_MS}" -readonly "$OPS_LEDGER" ".backup '${dest}'" 2>/dev/null \
            && gzip -f "$dest"; then
            _ops_ok=true
            break
        fi
        if [ "$_attempt" -lt "$BACKUP_DB_ATTEMPTS" ]; then
            warn "SQLite svc ops-signer ledger backup attempt $_attempt/$BACKUP_DB_ATTEMPTS failed — retrying in ${BACKUP_DB_RETRY_SLEEP}s"
            sleep "$BACKUP_DB_RETRY_SLEEP"
        fi
    done
    if [ "$_ops_ok" = true ]; then
        chmod 600 "${dest}.gz"
        # svc_* prefix is load-bearing beyond consistency: backup-verify.py
        # discovers svc_*.gz artifacts and opens them as sqlite, so the ledger
        # leg is verified by the nightly verify with no change there.
        log "SQLite svc ops-signer ledger: OK ($(du -sh "${dest}.gz" | cut -f1))"
    else
        rm -f "$dest" "${dest}.gz"
        error "SQLite svc ops-signer ledger FAILED"
    fi
else
    log "ops-signer ledger not present at ${OPS_LEDGER} — skipping (absent on hosts without the signer)"
fi

if [ -s "$OPS_AUDIT" ]; then
    # Plain copy, not sqlite: the audit trail is append-only text. No svc_
    # prefix — backup-verify.py would try to open it as a database.
    if gzip -c "$OPS_AUDIT" > "${BACKUP_DIR}/ops-signer-audit.log.gz" 2>/dev/null; then
        chmod 600 "${BACKUP_DIR}/ops-signer-audit.log.gz"
        log "ops-signer audit log: OK ($(du -sh "${BACKUP_DIR}/ops-signer-audit.log.gz" | cut -f1))"
    else
        rm -f "${BACKUP_DIR}/ops-signer-audit.log.gz"
        error "ops-signer audit log backup FAILED"
    fi
else
    log "ops-signer audit log not present at ${OPS_AUDIT} — skipping"
fi

# ── Keystore ──────────────────────────────────────────────────────────────────
KEYSTORE_DIR="${KEYSTORE_DIR:-/var/lib/aitbc/keystore}"
if [ -d "$KEYSTORE_DIR" ]; then
    log "Backing up keystore..."
    tar czf "${BACKUP_DIR}/keystore.tar.gz" -C "$(dirname "$KEYSTORE_DIR")" "$(basename "$KEYSTORE_DIR")" \
        && log "Keystore backup: OK ($(du -sh "${BACKUP_DIR}/keystore.tar.gz" | cut -f1))" \
        || { rm -f "${BACKUP_DIR}/keystore.tar.gz"; error "Keystore backup FAILED"; }
fi

# ── Wallet files ──────────────────────────────────────────────────────────────
WALLETS_DIR="${WALLETS_DIR:-/var/lib/aitbc/wallets}"
if [ -d "$WALLETS_DIR" ]; then
    log "Backing up wallet files..."
    tar czf "${BACKUP_DIR}/wallets.tar.gz" -C "$(dirname "$WALLETS_DIR")" "$(basename "$WALLETS_DIR")" \
        && log "Wallets backup: OK ($(du -sh "${BACKUP_DIR}/wallets.tar.gz" | cut -f1))" \
        || { rm -f "${BACKUP_DIR}/wallets.tar.gz"; error "Wallets backup FAILED"; }
fi

# ── Legacy wallet directories (pre-standard) ──────────────────────────────────
# Plain-text file wallets may still live under ~/.aitbc/wallets on nodes that
# have not yet migrated to /var/lib/aitbc/wallets. Back them up until the
# migration is complete so private keys are not lost. Backup artifacts are
# restricted to root:aitbc-services.
# Space-separated in env form; defaults are the two historical locations.
read -ra LEGACY_WALLET_DIRS <<< "${LEGACY_WALLET_DIRS:-/home/aitbc/.aitbc/wallets /root/.aitbc/wallets}"
for LEGACY_WALLET_DIR in "${LEGACY_WALLET_DIRS[@]}"; do
    if [ -d "$LEGACY_WALLET_DIR" ]; then
        log "Backing up legacy wallet directory ${LEGACY_WALLET_DIR}..."
        _legacy_parent=$(dirname "$LEGACY_WALLET_DIR")
        _legacy_name=$(basename "$LEGACY_WALLET_DIR")
        _legacy_suffix=$(echo "$LEGACY_WALLET_DIR" | tr '/' '_')
        tar czf "${BACKUP_DIR}/wallets-legacy${_legacy_suffix}.tar.gz" -C "${_legacy_parent}" "${_legacy_name}" \
            && log "Legacy wallets ${LEGACY_WALLET_DIR}: OK" \
            || { rm -f "${BACKUP_DIR}/wallets-legacy${_legacy_suffix}.tar.gz"; error "Legacy wallets ${LEGACY_WALLET_DIR} backup FAILED"; }
    fi
done

# ── Misc /var/lib/aitbc state (non-database catch-all) ────────────────────────
# The legs above only capture *.db files plus the keystore/ and wallets/ trees.
# Everything else under /var/lib/aitbc -- island_credentials.json, IPFS
# island/daemon repos, agent key files, token files, media uploads, JSON state,
# stray secrets -- would otherwise never reach a snapshot. WAL/SHM sidecars and
# *.bak / *.pre-* / *.db.* crumbs are skipped: they are meaningless without
# their .db or deliberately stale by name. keystore/ and wallets/ are excluded
# only at top level -- they already have their own legs; a nested data/keystore
# on a follower is not covered anywhere else and stays in scope.
# Regenerable caches and vendored runtimes are excluded outright: model
# weights re-download, ffmpeg cache rebuilds, hermes/node is a Node.js
# install, and hermes/tools/* holds Hermes-downloaded ffmpeg/node/python/
# chromium bundles (node2 skip manifest, 10 Dec 2026) — backing them up
# daily would be pure weight (MON-BACKUP-MISC-CAP).
BACKUP_MISC_MAX_KB="${BACKUP_MISC_MAX_KB:-65536}"
_MISC_LIST="$(mktemp)" || _MISC_LIST=""
_misc_skip_list="$(mktemp)" || _misc_skip_list=""
if [ -d "$SVC_DB_DIR" ]; then
    ( cd "$SVC_DB_DIR" && find . -type f \
        -not -name "*.db" -not -name "*.db-*" -not -name "*.db.*" \
        -not -name "*.bak*" -not -name "*.pre-*" -not -path "./.pre-*" \
        -not -path "./keystore/*" -not -path "./wallets/*" \
        -not -path "./backups/*" -not -path "./fork-export/*" \
        -not -path "./cache/*" -not -path "./whisper-cache/*" \
        -not -path "./ffmpeg-cache/*" -not -path "./hermes/node/*" \
        -not -path "./hermes/tools/*" \
        -size -"${BACKUP_MISC_MAX_KB}"k -print0 ) > "$_MISC_LIST" 2>/dev/null || true
    ( cd "$SVC_DB_DIR" && find . -type f \
        -not -name "*.db" -not -name "*.db-*" -not -name "*.db.*" \
        -not -name "*.bak*" -not -name "*.pre-*" -not -path "./.pre-*" \
        -not -path "./keystore/*" -not -path "./wallets/*" \
        -not -path "./backups/*" -not -path "./fork-export/*" \
        -not -path "./cache/*" -not -path "./whisper-cache/*" \
        -not -path "./ffmpeg-cache/*" -not -path "./hermes/node/*" \
        -not -path "./hermes/tools/*" \
        -size +"${BACKUP_MISC_MAX_KB}"k -print ) 2>/dev/null > "$_misc_skip_list" || true
fi
if [ -s "$_misc_skip_list" ]; then
    # Persist the skips in the generation so backup-textfile.py can export
    # them — a journal WARN alone left oversized non-DB files invisible to
    # alerting (#2189). Format: "<bytes>\t<relpath>", one per line.
    _skip_manifest="${BACKUP_DIR}/varlib-state.skipped.txt"
    : > "$_skip_manifest"
    while IFS= read -r _big; do
        warn "varlib-state: skipping ${_big} (>${BACKUP_MISC_MAX_KB}K; raise BACKUP_MISC_MAX_KB to include)"
        _skip_bytes=$(stat -c %s "${SVC_DB_DIR}/${_big#./}" 2>/dev/null || echo 0)
        printf '%s\t%s\n' "$_skip_bytes" "$_big" >> "$_skip_manifest"
    done < "$_misc_skip_list"
fi
if [ -s "$_MISC_LIST" ]; then
    _misc_count=$(tr -cd '\0' < "$_MISC_LIST" | wc -c)
    _varlib_tar_rc=0
    tar czf "${BACKUP_DIR}/varlib-state.tar.gz" -C "$SVC_DB_DIR" --null --files-from "$_MISC_LIST" 2>/dev/null || _varlib_tar_rc=$?
    # tar rc 1 is "some files differ as they were read"; rc >= 2 can also be
    # live churn — a file listed by find vanishing before tar stats it makes
    # GNU tar report "Cannot stat" and exit 2 while still archiving everything
    # else (BACKUP-VARLIB-TAR-RC2-1, node1 BackupFailed 20 Nov). The archive
    # still holds every file it could read; failing the whole unit on churn is
    # a false BackupFailed (MON-BACKUP-VARLIB-TAR-FLAP-1). Accept ANY rc only
    # when the archive is actually readable — a truncated/corrupt archive
    # (e.g. disk full) fails `tar -tzf` and stays fatal.
    if [ "$_varlib_tar_rc" -ne 0 ]; then
        # tar -tzf proves the archive parses, NOT that it is complete: a
        # member find listed that vanished before tar stat'ed it is silently
        # omitted (rc>=2, its "Cannot stat" went to /dev/null with the rest
        # of tar's stderr) — readable but missing state (#2323). Diff the
        # archive listing against _MISC_LIST and WARN the omissions by
        # name. Warn, not fatal: the vanished file is already gone from
        # disk so failing the run cannot recover it, and tolerating live
        # churn is the whole point of the rc>=2 accept path
        # (BACKUP-VARLIB-TAR-RC2-1) — same warn-not-fail precedent as rc=1
        # (#1157). A snapshot of what exists beats no snapshot.
        _archived_rc=0
        _archived_members="$(tar -tzf "${BACKUP_DIR}/varlib-state.tar.gz" 2>/dev/null)" || _archived_rc=$?
        if [ "$_archived_rc" -eq 0 ]; then
            # mktemp/comm failures here are diagnostics-only — degrade to
            # "no diff reported" instead of a hard set -e exit that would
            # strand the generation at 0700 root:root (#2932).
            _expected_members="$(mktemp)" || _expected_members=""
            _archived_names="$(mktemp)" || _archived_names=""
            _missing_members=""
            if [ -n "$_expected_members" ] && [ -n "$_archived_names" ]; then
                _expected_count=$(tr '\0' '\n' < "$_MISC_LIST" | sed 's|^\./||; s|/$||' | LC_ALL=C sort -u | tee "$_expected_members" | wc -l)
                _archived_count=$(printf '%s\n' "$_archived_members" | sed 's|^\./||; s|/$||; /^$/d' | LC_ALL=C sort -u | tee "$_archived_names" | wc -l)
                _missing_members="$(comm -23 "$_expected_members" "$_archived_names" 2>/dev/null)" || _missing_members=""
                rm -f "$_expected_members" "$_archived_names"
            fi
            warn "varlib-state: tar rc=${_varlib_tar_rc} during archive (live churn); accepting readable snapshot"
            if [ -n "$_missing_members" ]; then
                _missing_count=$(printf '%s\n' "$_missing_members" | grep -c .)
                _missing_preview=$(printf '%s\n' "$_missing_members" | sed -n '1,20p' | tr '\n' ' ')
                warn "varlib-state: INCOMPLETE snapshot — ${_missing_count} of ${_expected_count} expected members absent from archive (${_archived_count} archived): ${_missing_preview}"
            fi
            _varlib_tar_rc=0
        fi
    fi
    if [ "$_varlib_tar_rc" -eq 0 ]; then
        chmod 600 "${BACKUP_DIR}/varlib-state.tar.gz"
        log "varlib-state catch-all: OK (${_misc_count} files, $(du -sh "${BACKUP_DIR}/varlib-state.tar.gz" | cut -f1))"
    else
        rm -f "${BACKUP_DIR}/varlib-state.tar.gz"
        error "varlib-state catch-all FAILED (tar rc=${_varlib_tar_rc})"
    fi
else
    log "varlib-state catch-all: no non-database state files found"
fi
rm -f "$_MISC_LIST" "$_misc_skip_list"

# ── Service Configuration ─────────────────────────────────────────────────────
ETC_AITBC_DIR="${ETC_AITBC_DIR:-/etc/aitbc}"
ETC_PROMETHEUS_DIR="${ETC_PROMETHEUS_DIR:-/etc/prometheus}"
log "Backing up service configurations..."
tar czf "${BACKUP_DIR}/etc-aitbc.tar.gz" "${ETC_AITBC_DIR}" 2>/dev/null \
    && log "/etc/aitbc: OK" || { rm -f "${BACKUP_DIR}/etc-aitbc.tar.gz"; error "/etc/aitbc backup FAILED"; }

if [ -d "${ETC_PROMETHEUS_DIR}" ]; then
    tar czf "${BACKUP_DIR}/prometheus-config.tar.gz" "${ETC_PROMETHEUS_DIR}" 2>/dev/null \
        && log "/etc/prometheus: OK" || { rm -f "${BACKUP_DIR}/prometheus-config.tar.gz"; error "Prometheus config backup FAILED"; }
else
    warn "${ETC_PROMETHEUS_DIR} not found, skipping"
fi

# ── aitbc systemd units and drop-ins ──────────────────────────────────────────
# Unit files are redeployable from the repo, but *.service.d/*.timer.d drop-ins
# carry host-local overrides (env pins, secret-exclusion flags) that exist
# nowhere else. Archive the whole aitbc-* set, dirs included recursively.
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
if [ -d "$SYSTEMD_DIR" ]; then
    # mktemp failure must degrade to "no unit backup", not a hard exit that
    # strands the generation at 0700 root:root (#2932).
    if _unit_list="$(mktemp)"; then
        ( cd "$SYSTEMD_DIR" && find . -maxdepth 1 -name "aitbc-*" -print0 ) > "$_unit_list" 2>/dev/null || true
        if [ -s "$_unit_list" ]; then
            if tar czf "${BACKUP_DIR}/systemd-aitbc.tar.gz" -C "$SYSTEMD_DIR" --null --files-from "$_unit_list" 2>/dev/null; then
                chmod 600 "${BACKUP_DIR}/systemd-aitbc.tar.gz"
                log "systemd aitbc units: OK ($(du -sh "${BACKUP_DIR}/systemd-aitbc.tar.gz" | cut -f1))"
            else
                rm -f "${BACKUP_DIR}/systemd-aitbc.tar.gz"
                rm -f "${BACKUP_DIR}/systemd-aitbc.tar.gz"
                error "systemd aitbc units backup FAILED"
            fi
        else
            log "systemd aitbc units: none found"
        fi
        rm -f "$_unit_list"
    else
        warn "systemd aitbc units: mktemp failed — skipping unit backup"
    fi
else
    warn "${SYSTEMD_DIR} not found, skipping systemd unit backup"
fi

# ── Redis RDB Snapshot ────────────────────────────────────────────────────────
# REDISCLI_AUTH comes from the backup env file (aitbc-backup.env). redis-cli
# reads it natively from the environment, so the password never appears on the
# command line or in process arguments. Exported only when set.
if [ -n "${REDISCLI_AUTH:-}" ]; then
    export REDISCLI_AUTH
fi
if command -v redis-cli >/dev/null 2>&1; then
    log "Triggering Redis snapshot..."
    # Post-boot catch-up can hit redis while it is still loading its dataset —
    # retry BGSAVE once before declaring failure (#1304).
    _redis_ok=false
    for _attempt in 1 2; do
        _redis_rc=0
        _redis_out="$(redis-cli BGSAVE 2>&1)" || _redis_rc=$?
        # Only the acknowledged reply passes; NOAUTH/ERR/any other text is a
        # failure, and a failed BGSAVE means no fresh snapshot -- do not go on
        # to copy a possibly stale dump file afterwards.
        if [ "$_redis_rc" -eq 0 ] && [ "$_redis_out" = "Background saving started" ]; then
            _redis_ok=true
            break
        fi
        if [ "$_attempt" -eq 1 ]; then
            warn "Redis BGSAVE attempt 1 failed (rc=${_redis_rc}): ${_redis_out:-no output} — retrying in 20s"
            sleep 20
        fi
    done
    if [ "$_redis_ok" = true ]; then
        log "Redis BGSAVE: ${_redis_out}"
        sleep 2
        # CONFIG GET can fail after a successful BGSAVE (redis restart,
        # dropped connection) — under pipefail the failed substitution used
        # to hard-exit here, stranding the generation (#2932). Degrade to
        # the not-found error path instead.
        REDIS_RDB=$(redis-cli CONFIG GET dir 2>/dev/null | tail -1) || true
        REDIS_FILE=$(redis-cli CONFIG GET dbfilename 2>/dev/null | tail -1) || true
        if [ -f "${REDIS_RDB}/${REDIS_FILE}" ]; then
            if cp "${REDIS_RDB}/${REDIS_FILE}" "${BACKUP_DIR}/redis.rdb"; then
                log "Redis RDB: OK ($(du -sh "${BACKUP_DIR}/redis.rdb" | cut -f1))"
            else
                error "Redis RDB copy FAILED"
                _BACKUP_RC=1
            fi
        else
            error "Redis RDB not found at ${REDIS_RDB}/${REDIS_FILE} after BGSAVE reported started"
            _BACKUP_RC=1
        fi
    else
        error "Redis BGSAVE FAILED after 2 attempts (rc=${_redis_rc}): ${_redis_out:-no output}"
        _BACKUP_RC=1
    fi
else
    warn "redis-cli not installed, skipping Redis snapshot"
fi

# ── Key audit ─────────────────────────────────────────────────────────────────
log "Running key/address audit..."
if PYTHONPATH="/opt/aitbc" "$PYTHON" /opt/aitbc/scripts/maintenance/key-audit.py --report "${BACKUP_DIR}/key-audit.json"; then
    if "$PYTHON" -c "import json,sys; sys.exit(0 if json.load(open('${BACKUP_DIR}/key-audit.json')).get('ok') else 1)"; then
        log "Key audit: OK (see ${BACKUP_DIR}/key-audit.json)"
    else
        warn "Key audit: mismatches detected (see ${BACKUP_DIR}/key-audit.json)"
    fi
else
    error "Key audit: script failed"
fi

# ── Optional encrypted off-site copy of key material ───────────────────────────
# If a GPG recipient and an off-site upload script are configured, create an
# encrypted copy of keystore/wallet artifacts and upload it. The plaintext local
# archives remain in place for quick restore unless BACKUP_SHRED_PLAINTEXT=yes.
_OFFSITE_OK=false
if [ -n "$BACKUP_GPG_RECIPIENT" ]; then
    if command -v gpg >/dev/null 2>&1; then
        # Intentionally unquoted: BACKUP_GPG_ARTIFACTS is a space-separated list.
        for artifact in ${BACKUP_GPG_ARTIFACTS}; do
            src="${BACKUP_DIR}/${artifact}"
            if [ -f "$src" ]; then
                log "Encrypting ${artifact} for off-site backup..."
                if gpg --batch --yes --trust-model always \
                       -r "$BACKUP_GPG_RECIPIENT" \
                       -o "${src}.gpg" --encrypt "$src"; then
                    chmod 600 "${src}.gpg"
                    log "Encrypted ${artifact}: OK"
                else
                    error "Encryption FAILED for ${artifact}"
                fi
            fi
        done
    else
        warn "BACKUP_GPG_RECIPIENT set but gpg not installed; skipping encryption"
    fi
fi

if [ -n "$BACKUP_OFFSITE_SCRIPT" ]; then
    if [ -x "$BACKUP_OFFSITE_SCRIPT" ]; then
        log "Uploading backup to off-site destination via ${BACKUP_OFFSITE_SCRIPT}..."
        if "$BACKUP_OFFSITE_SCRIPT" "$BACKUP_DIR"; then
            log "Off-site backup: OK"
            _OFFSITE_OK=true
        else
            error "Off-site backup FAILED"
        fi
    else
        error "BACKUP_OFFSITE_SCRIPT is not executable: ${BACKUP_OFFSITE_SCRIPT}"
    fi
fi

if [ "$BACKUP_SHRED_PLAINTEXT" = "yes" ] && [ -n "$BACKUP_GPG_RECIPIENT" ] && [ "$_OFFSITE_OK" = true ]; then
    log "Removing plaintext key archives after successful off-site upload..."
    # Deliberately a fixed list, not BACKUP_GPG_ARTIFACTS: shredding covers only
    # the key-material archives; config artifacts stay plaintext for restore.
    # Per-artifact gate (#896): shred an archive only when THIS archive's
    # encrypted copy was written this run and the upload above succeeded —
    # a failed/skipped encrypt (or missing gpg) must never remove the only
    # copy of the keys.
    for artifact in keystore.tar.gz wallets.tar.gz; do
        src="${BACKUP_DIR}/${artifact}"
        if [ -f "$src" ] && [ -s "${src}.gpg" ]; then
            shred -u "$src" 2>/dev/null || rm -f "$src"
        elif [ -f "$src" ]; then
            warn "Not shredding ${artifact}: ${src}.gpg missing or empty — keeping the plaintext copy"
        fi
    done
fi

# ── Finalize ──────────────────────────────────────────────────────────────────
TOTAL=$(du -sh "${BACKUP_DIR}" | cut -f1)
log "Backup complete: ${BACKUP_DIR} (total: ${TOTAL})"

# Ensure backup artifacts are not world-readable. Files stay 600 root:root
# (#897: key archives must never be group-readable); directories get
# group traverse+read so the User=aitbc backup-metrics exporter can stat
# generation contents (#1821). The exporter also runs `gzip -t` on the
# chain DB dumps for its good-generation check and reads the
# varlib-state.skipped.txt skip manifest (#2189), so those alone get
# group-read — chain state / skip metadata, not key material. chgrp is
# best-effort: a host without an aitbc group keeps root-only access.
# Same normalization the EXIT trap runs (#2932) — kept explicit here so the
# happy path tightens modes before pruning rather than only at exit.
_normalize_perms

# ── Prune old backups ─────────────────────────────────────────────────────────
# Age is read from the directory NAME (YYYYMMDD_HHMMSS), never mtime — any
# touch resets mtime (a Sep-8 touch preserved Aug-named dirs on hub/node2).
# Names that do not parse are never pruned. At least BACKUP_KEEP_MIN_GOOD good
# snapshots are kept — good is defined by _is_good_snapshot above.
# Nothing is pruned when this run produced no good snapshot itself: emptying
# the vault during a broken-backup stretch is how the last restorable copy
# gets lost.
_is_good_snapshot() {
    local dir="$1" f base size
    while IFS= read -r f; do
        base="$(basename "$f")"
        case "$base" in
        *pre-0x-migration*) continue ;;
        esac
        size=$(stat -c %s "$f" 2>/dev/null || echo 0)
        [ "$size" -lt "$BACKUP_GOOD_MIN_BYTES" ] && continue
        if [ "$BACKUP_GOOD_REQUIRE_GZIP_TEST" = "no" ] || gzip -t "$f" 2>/dev/null; then
            return 0
        fi
    done < <(find "$dir" -maxdepth 1 -name "$BACKUP_GOOD_CHAIN_GLOB" -print 2>/dev/null)
    return 1
}

if _is_good_snapshot "${BACKUP_DIR}"; then
    _good_kept=0
    for d in "${BACKUP_BASE}"/*/; do
        [ -d "$d" ] || continue
        if _is_good_snapshot "${d%/}"; then
            _good_kept=$((_good_kept + 1))
        fi
    done
    log "Pruning backups older than ${RETENTION_DAYS} days by name-date; ${_good_kept} good snapshot(s), keep-min ${BACKUP_KEEP_MIN_GOOD}"
    _now_epoch=$(date +%s)
    for d in "${BACKUP_BASE}"/*/; do
        [ -d "$d" ] || continue
        d="${d%/}"
        _name="$(basename "$d")"
        [ "$d" = "${BACKUP_DIR}" ] && continue
        if ! [[ "$_name" =~ ^[0-9]{8}_[0-9]{6}$ ]]; then
            warn "Prune: '${_name}' does not match YYYYMMDD_HHMMSS — leaving untouched"
            continue
        fi
        _snap_epoch=$(date -d "${_name:0:4}-${_name:4:2}-${_name:6:2} ${_name:9:2}:${_name:11:2}:${_name:13:2}" +%s 2>/dev/null) || {
            warn "Prune: '${_name}' failed date parse — leaving untouched"
            continue
        }
        _age_days=$(( (_now_epoch - _snap_epoch) / 86400 ))
        [ "$_age_days" -le "$RETENTION_DAYS" ] && continue
        if _is_good_snapshot "$d"; then
            if [ "$_good_kept" -le "$BACKUP_KEEP_MIN_GOOD" ]; then
                warn "Prune: '${_name}' is old but among the last ${_good_kept} good snapshots (min ${BACKUP_KEEP_MIN_GOOD}) — keeping"
                continue
            fi
            _good_kept=$((_good_kept - 1))
        fi
        if [ "$BACKUP_PRUNE_DRYRUN" = "yes" ]; then
            log "Prune: would remove '${_name}' (age ${_age_days}d)"
        else
            log "Prune: removing '${_name}' (age ${_age_days}d)"
            rm -rf "$d"
        fi
    done
    log "Prune complete"
else
    warn "This run produced no good snapshot (no nonzero chain_*_chain.db.gz) — pruning skipped entirely"
fi

# #2933: completion marker, written last — backup-verify.py's newest_set()
# treats a generation without it and younger than its settle window as
# still in progress and skips it, so a verify racing a running backup
# checks the previous complete generation instead of false-FAILing on the
# half-written one.
touch "${BACKUP_DIR}/.backup-complete"

KEPT=$(find "${BACKUP_BASE}" -maxdepth 1 -type d | grep -c "^${BACKUP_BASE}/[0-9]" || echo 0)
log "Retained backup snapshots: ${KEPT}"

[ -s "$_BACKUP_ERR_FLAG" ] && _BACKUP_RC=1
exit "${_BACKUP_RC}"
