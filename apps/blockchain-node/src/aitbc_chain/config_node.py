from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel

from aitbc.constants import DATA_DIR


class NodeConfig(BaseModel):
    # Node profiles (set during setup.sh)
    blockchain_mode: str = "follower"  # follower or hub
    market_role: str = "customer"  # customer or shop
    hardware_profile: str = "nogpu"  # gpu or nogpu

    chain_id: str = ""
    supported_chains: str = ""  # Comma-separated list of supported chain IDs (defaults to chain_id if empty)
    db_path: Path = DATA_DIR / "data" / "chain.db"
    db_encryption_enabled: bool = False  # Phase 2: SQLCipher database encryption flag (applies to the configured chain)
    db_encryption_key_path: Path = Path("/etc/aitbc/secrets/db_encryption.key")  # Phase 2: Encryption key file path
    # Hold one idle SQLite connection per chain for the life of the process. Chain sessions
    # draw from the shared QueuePool (#3828), so connections stay open between sessions — but
    # whenever the pool drains to empty the closing one is the *last*, and SQLite
    # checkpoints and deletes the WAL under an EXCLUSIVE lock while it syncs the disk. On btrfs over
    # spinning disks (fsync median ~220 ms, outliers over 1.7 s) that lock was held for seconds, and
    # every connection opened meanwhile failed after a 5 s wait with "database is locked". With a
    # keeper nobody is last: the WAL stays on disk and is only checkpointed passively. Off by default.
    # While it is on, copy chain.db with `sqlite3 .backup` or with the node stopped, never with a bare
    # `cp`, and only open a `.backup` copy with immutable=1: a live file's recent commits sit in the WAL.
    db_keeper_connection: bool = False
    # #1265: verify chain.db via PRAGMA quick_check at init_db() (fail-fast)
    # and periodically during runtime (alert-and-quarantine: a corrupt chain
    # refuses block import, block proposal, and attestation signing).
    db_integrity_check_enabled: bool = True
    db_integrity_check_interval_seconds: float = 60.0
    # #2205: the node process writes its metrics_registry to
    # DATA_DIR/node_metrics.<chain_id>.prom (legacy node_metrics.prom when
    # chain_id is empty; #4701) every interval so the RPC /metrics can show
    # consensus counters that live in the node process (separate registry).
    # No port; staleness <= one interval.
    node_metrics_snapshot_enabled: bool = True
    node_metrics_snapshot_interval_seconds: float = 5.0
    # #1615 CHAINDB-FK-ENFORCE-1: enforce declared FOREIGN KEY constraints on
    # every chain.db connection (PRAGMA foreign_keys=ON in _set_sqlite_pragmas).
    # Default OFF pending the escrow write-path audit: the Escrow row is
    # persisted when the lock is admitted — before the provider's Account row
    # exists (provider accounts are materialized at block apply for v2+ locks,
    # and only then) — so blanket enforcement would fail escrow creation for
    # first-time providers. A PRAGMA foreign_key_check scan of the live bc-2
    # store found zero violations, so existing data is clean; the risk is
    # write ordering, not data.
    db_foreign_keys_enabled: bool = False
    # #1616 CHAINDB-VACUUM-1: bounded freelist reclaim, run once per db
    # integrity sweep per chain. Only databases created after this change
    # carry auto_vacuum=INCREMENTAL (set in _set_sqlite_pragmas before
    # create_all); existing stores keep auto_vacuum=NONE, where
    # incremental_vacuum is a no-op — reclaiming those needs a one-time
    # offline VACUUM. The pass also publishes chain_db_page_count /
    # chain_db_freelist_pages gauges so growth stays visible. 0 disables the
    # vacuum (the gauges still run).
    db_incremental_vacuum_max_pages: int = 500

    # Connection pooling (v0.6.0). Pool size for PostgreSQL/QueuePool-backed
    # engines. Env var: DB_CONNECTION_POOL_SIZE (default 20).
    db_connection_pool_size: int = 20

    # SQLite chain-engine pooling (#3828 MEM-RPC-SQLITE-POOL-1). NullPool
    # opened a fresh connection per session, each carrying its own SQLite
    # page cache — under the RPC's wide threadpool that multiplied anonymous
    # RSS. QueuePool bounds concurrent connections so page caches are shared
    # and reused. Idle pooled connections hold no open read transaction, so
    # they do not pin the WAL snapshot the way the old StaticPool single
    # connection did (#344558e9af). Env vars: DB_SQLITE_POOL_SIZE (default
    # 10), DB_SQLITE_POOL_MAX_OVERFLOW (default 20); pool_size<=0 falls back
    # to NullPool (fresh connection per session, the pre-#3828 behaviour).
    db_sqlite_pool_size: int = 10
    db_sqlite_pool_max_overflow: int = 20
    # Per-connection SQLite page cache in KiB, applied as ``PRAGMA cache_size=-N`` on every
    # chain connection (#3867 MEM-SQLITE-CACHESIZE-1). #3828 bounded the connection count but
    # not this: the old hardcoded -64000 gave ~64 MiB per connection, so a full pool of 30
    # connections committed ~1.9 GiB of page cache per chain engine — multiplied again across
    # per-chain engines. 8000 (~8 MiB) keeps hot index/B-tree pages resident for the RPC+node
    # read/write mix while capping worst-case cache at ~240 MiB per engine; raise it on hosts
    # with spare RAM and scan-heavy workloads, lower it on memory-tight ones. 0 falls back to
    # SQLite's built-in default. This is a read-performance knob only — a smaller cache just
    # means more disk reads under heavy scans, never a correctness or WAL-safety change.
    # Env var: DB_SQLITE_CACHE_SIZE_KIB (default 8000).
    db_sqlite_cache_size_kib: int = 8000

    # Auto-resync configuration for Phase 1.3
    auto_resync_enabled: bool = True  # Enable automatic re-sync on rejection threshold
    auto_resync_after_rejections: int = 3  # Trigger re-sync after N consecutive rejections
    auto_resync_source_url: str | None = None  # Trusted peer URL for auto re-sync (fallback to default_peer_rpc_url)

    # Divergence reporting (V23-90). Divergence is not auto-resolved: pulling cannot fix it, since
    # the peer is behind us, and discarding accepted local history is an operator's decision.
    divergence_after_rejections: int = 3  # Report after N consecutive divergent pushed blocks
    divergence_report_interval: int = 300  # Seconds between repeated reports for the same chain

    # CORS configuration
    cors_origins: list[str] = (
        os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
        if os.getenv("CORS_ORIGINS")
        else ["http://localhost:3000"]
    )

    # Loopback by default (#1871): the RPC surface is reached through nginx
    # or co-located services; a deployment that deliberately exposes it
    # sets RPC_BIND_HOST in its env file.
    rpc_bind_host: str = "127.0.0.1"
    rpc_bind_port: int = 8202

    # Loopback by default as well: the only live consumer is the
    # hub-internal gossip relay (its wrapper already defaults 127.0.0.1,
    # #1065) and the advertised-endpoint calc treats loopback like
    # bind-all. The dormant TCP mesh (p2p_network.py) can widen via env if
    # it is ever re-enabled.
    p2p_bind_host: str = "127.0.0.1"
    p2p_bind_port: int = 8200
    p2p_node_id: str = ""
    # Dormant TCP-mesh hardening bounds (#1630/#1631). p2p_network.py is not
    # deployed (aitbc-blockchain-p2p runs gossip.relay), but its docstring
    # requires admission parity if it is ever re-enabled — these caps bound
    # inbound connections (total + per source IP), the post-handshake read
    # loop (silence timeout = dead-peer reap), and per-peer message rate.
    p2p_max_connections: int = 64
    p2p_max_connections_per_ip: int = 8
    p2p_stream_read_timeout_seconds: float = 300.0
    p2p_peer_messages_per_second: float = 100.0

    # #2417: empty by default — /rpc/network-info omits contact_email when
    # unset rather than advertising a placeholder address.
    contact_email: str = os.getenv("CONTACT_EMAIL", "")

    proposer_id: str = ""
    proposer_key: str | None = None

    # Treasury key (legacy GENESIS_* env names) used for governance execution,
    # fee subsidies, and other chain-level operations. Preferably loaded from node.env / secrets.
    genesis_private_key: str | None = None
    genesis_address: str | None = None

    mint_per_unit: int = 0  # No new minting after genesis for production
    coordinator_ratio: float = 0.05

    block_time_seconds: int = 10

    # Block production toggle (set false on followers)
    enable_block_production: bool = True
    block_production_chains: str = ""  # Comma-separated list of chains to produce blocks for (empty = all supported chains)

    # Block production limits
    max_block_size_bytes: int = 1_000_000  # 1 MB
    max_txs_per_block: int = 500

    # Only propose blocks if mempool is not empty (prevents empty blocks)
    propose_only_if_mempool_not_empty: bool = False  # Deprecated: use block_generation_mode

    # Hybrid block generation settings
    block_generation_mode: str = "hybrid"  # "always", "mempool-only", "hybrid"
    max_empty_block_interval: int = 60  # seconds before forcing empty block (heartbeat)

    # Monitoring interval (in seconds)
    blockchain_monitoring_interval_seconds: int = 60
    min_fee: int = 0  # Minimum fee to accept into mempool

    # Mempool settings
    mempool_backend: str = "database"  # "database" or "memory" (database recommended for persistence)
    mempool_db_url: str = ""  # PostgreSQL URL for mempool (set via MEMPOOL_DB_URL env var - no hardcoded credentials)
    mempool_max_size: int = 10_000
    mempool_eviction_interval: int = 60  # seconds between staleness sweeps
    # How long an entry may sit unmined before the sweeper drops it. A follower
    # never proposes, so nothing drains its mempool; a transaction submitted
    # there whose peer fan-out failed would otherwise sit forever, and the
    # sqlite backend means it survives restarts. Generous by design -- this is a
    # garbage collector for stranded entries, not a fee-pressure mechanism.
    mempool_entry_ttl: int = 3600  # seconds; 0 disables the sweeper
    # #4967 arm A (v34+): how long a nonce-AHEAD apply refusal may keep
    # deferring before it goes terminal as ``nonce_gap_unfilled``. The drain
    # -> defer -> requeue cycle refreshes ``received_at``, so mempool_entry_ttl
    # can never fire for these txs — this bound is their effective lifetime.
    # 0 or negative disables the bound (pre-v34 infinite-deferral semantics).
    mempool_nonce_gap_deferral_ttl_seconds: float = 3600.0
    # Per-transaction body cap at intake. Anything larger can never fit a block
    # (max_block_size_bytes) and would only squat in the pool until expiry.
    mempool_max_tx_size_bytes: int = 131072  # 128 KiB
    # Seconds between settlement-mark sweeps (demote-only lite reconciler).
    # 0 disables it.
    escrow_settlement_sweep_interval: int = 60
    # Periodic fee-residue pass (Task A4): runs inside the settlement-mark
    # sweeper's tick, so it shares escrow_settlement_sweep_interval. A job is
    # only a candidate when its newest sealed settlement leg is older than
    # the grace period, so a metered multi-leg settle is never interrupted.
    escrow_fee_sweep_pass_grace_seconds: int = 300
    # Ignore any job with a settlement leg below this height. Defaults to the
    # v11 activation: sweeps have no consensus meaning below it, and the
    # pre-v11 custody census is an operator decision the pass must not take.
    escrow_fee_sweep_pass_min_height: int = 35400
    # Bounded work per pass: at most this many settled rows are inspected.
    escrow_fee_sweep_pass_max_jobs: int = 50
    # Orphan tx-only lock refund pass (#2380): sw_job_* ESCROW_LOCKs carry no
    # job/escrow row, so no other pass sees them. A lock older than the min
    # age with no settlement leg gets a full buyer refund. The floor is
    # max(state_transition_v3_height, escrow_fee_sweep_pass_min_height).
    escrow_orphan_refund_pass_min_age_seconds: int = 21600
    escrow_orphan_refund_pass_max_jobs: int = 25
    # Phantom-lock void pass (#2390): escrow rows written ``locked`` against
    # a mempool-admitted ESCROW_LOCK that never sealed read funded forever.
    # A row whose lock_tx_hash is absent from both the sealed table and the
    # proposer mempool past the min age is marked ``void`` — no funds moved.
    escrow_phantom_void_min_age_seconds: int = 3600
    escrow_phantom_void_max_rows: int = 50
    # Stake phantom-close pass (#5075): Stake rows written active against a
    # STAKE_LOCK that never sealed (rejected at apply, evicted) read as real
    # consensus weight and voting power forever. Past the min age, a row
    # with no confirmed backing and no pending lock is marked ``void`` —
    # bookkeeping for "no funds ever moved"; a late-sealing lock revives it.
    stake_phantom_min_age_seconds: int = 3600
    stake_phantom_max_rows: int = 50
    stake_phantom_sweep_interval: int = 300
    # Known-unproven baseline (#2604): comma-separated job_ids whose deferred
    # unproven rows are recorded dispositions. The settlement passes count
    # these under the deferred_unproven_baseline result instead of
    # deferred_unproven, so the Escrow*UnprovenRows alerts fire only on rows
    # outside the recorded baseline. Runbook: docs/ops/escrow-settlement-ops.md.
    escrow_unproven_baseline_job_ids: str = ""
    # How many nonces ahead of the account nonce a pending transaction may sit.
    # Admission rejects beyond this so one sender cannot queue an unbounded
    # pipeline of not-yet-executable transactions.
    mempool_nonce_lookahead: int = 16
    # #1300 P2-v2.4: PostgreSQL lock/statement timeout (ms) applied via
    # SET LOCAL inside mempool admission transactions before advisory-lock
    # acquisition. A hashtext collision or stuck lock surfaces as a typed
    # MempoolAdmissionTimeout, never a raw OperationalError.
    mempool_admission_lock_timeout_ms: int = 5000
    # #1300 P2-v2.4: owner/epoch reservation drain (peek_reserve). ON by
    # default since #5257 — the legacy delete-on-read drain() took a
    # transaction out of the pool while its block was still being built,
    # and in that window the nonce probe could not see the slot as occupied,
    # so a signer paying again right then was handed the same nonce twice
    # (AUDIT-OPSSIGN-NONCE-REUSE-DURING-BUILD-1: nonces 7,7 — only one of
    # the two payments can ever seal, the other is lost without a clear
    # error). The whole validator fleet already ran this armed via env;
    # operators needing the legacy drain can still explicitly set it off.
    mempool_reservation_enabled: bool = True
    # #2193 F2: release chain.db's write lock while the proposer waits for the
    # PBFT/attestation gates, then re-apply and require a byte-identical block
    # hash before committing. Local scheduling only (the sealed block is
    # unchanged), so no consensus height gate. OFF by default; armed per host.
    proposer_release_write_lock_during_gates: bool = False
    # Reservation TTL is derived by the caller from attempt-time config
    # (collect deadline + apply budget + gate timeouts + commit bound +
    # broadcast reconcile bound); this is only the fallback when a caller
    # does not supply one.
    mempool_reservation_ttl_seconds: int = 120
    # #4659: durable fallback for txs whose proposal-abort requeue
    # mempool.add() raised (#4607 residual). Failed requeues park in
    # mempool_requeue_outbox and retry through full admission at each
    # proposal selection; rows drop after this many failed retries, or
    # after the TTL (0 disables the TTL bound).
    mempool_requeue_outbox_max_attempts: int = 25
    mempool_requeue_outbox_ttl_seconds: int = 3600
    # #4962: sandbox/DLQ-drill induction for the requeue outbox. When enabled,
    # POST /rpc/mempool/requeue/outbox/seed can deliberately park an
    # operator-supplied tx payload so S98-class plays do not depend on
    # environmental induction. OFF by default and never set on the live fleet —
    # the route answers 403 while disabled.
    mempool_requeue_seed_enabled: bool = False

    # Circuit breaker
    circuit_breaker_threshold: int = 5  # failures before opening
    circuit_breaker_timeout: int = 30  # seconds before half-open

    # Sync settings
    trusted_proposers: str = ""  # comma-separated list of trusted proposer IDs
