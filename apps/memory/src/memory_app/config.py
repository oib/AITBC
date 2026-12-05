"""Configuration for the memory service."""

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from aitbc_shared import DatabaseConfig, ServiceSettings


class MemoryDatabaseConfig(DatabaseConfig):
    """Database configuration for the memory service."""

    db_filename: str = "memory.db"


class Settings(ServiceSettings):
    """Memory service settings."""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    service_name: str = "aitbc-memory"
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    app_host: str = "0.0.0.0"
    app_port: int = 8112
    api_prefix: str = "/v1"

    database: MemoryDatabaseConfig = Field(default_factory=MemoryDatabaseConfig)

    # Encryption-at-rest master key. If unset, data is stored plaintext with a warning.
    memory_master_key: str | None = None

    # Storage bounds (#1426): the store is in-memory only, so an unbounded
    # /store route is a heap-exhaustion vector. Per-blob cap and total blob
    # count cap; both env-overridable per deployment.
    memory_max_blob_bytes: int = 16 * 1024 * 1024
    memory_max_blobs: int = 10_000

    # MEMORY-RESIDUAL-1 (#1682): the count cap alone made StoreFullError
    # terminal — no eviction, TTL, or delete existed. TTL (seconds; 0
    # disables) expires blobs lazily; when the count cap is hit the store
    # evicts expired entries first, then least-recently-used ones, instead
    # of refusing the write.
    memory_blob_ttl_seconds: int = 7 * 24 * 3600

    # AUDIT-MM-TTL-ABSOLUTE-INVISIBLE-AND-EXPIRY-LAZY-1 (#4085): TTL used
    # to be absolute from first store, invisible to callers, and expiry
    # lazy — expired blobs kept their heap and inflated /health until a
    # write needed room. The contract is now extend-on-write (every
    # successful store/admission renews expires_at), expires_at is
    # returned in store/retrieve responses, and a periodic sweep frees
    # expired records without waiting for a write. Interval in seconds;
    # 0 disables the sweep (lazy expiry still applies on access/write).
    memory_sweep_interval_seconds: int = 300

    # MEMORYSTORE-EVICTION-OWNER-1 (#2177): the count cap bounds entries but
    # not bytes — 10k blobs at the 16 MiB per-blob cap is ~160 GiB of heap.
    # This bounds the sum of logical blob sizes (plaintext length, not the
    # larger Fernet ciphertext); on overflow the store evicts expired then
    # LRU entries exactly as it does for the count cap, and StoreFullError
    # remains only for a single blob larger than the cap or a degenerate
    # <= 0 configuration.
    memory_max_total_bytes: int = 1024**3

    # AUDIT-EDGE-MEMORY-METADATA-BOUNDS (#2910): owner/tags are stored
    # verbatim and were excluded from byte accounting — a ~20MB envelope
    # could hang ~40MB of heap metadata per 1-byte blob. Tags serialize
    # under this cap, owner is Field(max_length=256), and both count
    # toward memory_max_total_bytes via the record's accounted_bytes.
    memory_max_metadata_bytes: int = 64 * 1024

    # MEM-LATENT-BOUNDS-1 (#3860): the idempotent store path adds every
    # requesting owner to the blob's owner set, which was unbounded and
    # excluded from byte accounting — open mode let a caller grow one
    # blob's owners forever (256-byte owner strings, ~100 req/min),
    # bypassing MEMORY_MAX_BLOBS/BYTES. Cap owners per blob and count
    # each admitted owner toward accounted_bytes so the store byte bound
    # still applies.
    memory_max_blob_owners: int = 256

    # AUDIT-MM-NO-PER-OWNER-QUOTA-STARVES-OTHER-TENANTS-1 (#4080): every
    # bound above was global — one tenant could fill MEMORY_MAX_TOTAL_BYTES
    # (64 max-size blobs, under a minute at the rate limit) and, since
    # #2911 made eviction caller-namespace only, every other tenant's
    # store answered 507 until the filler's blobs expired (up to the
    # 7-day TTL). Each owner may now hold at most this share of the blob
    # count and byte bounds; a co-owned record counts its full
    # accounted_bytes against every owner's share. 1.0 disables the
    # per-owner bound (it then equals the global bound).
    memory_owner_max_blob_share: float = 0.25
    memory_owner_max_byte_share: float = 0.25

    # Optional shared-secret gate (#1682): when set, /store, /retrieve and
    # DELETE require the X-API-Key header (constant-time compare). Unset
    # keeps the previous open behavior — deployments that expose the port
    # beyond loopback should set it.
    memory_api_key: str | None = None

    # AUDIT-EDGE-MEMORY-OWNER-AUTHZ (#2801): the blob owner used to be a
    # self-asserted caller string, so any caller who learned a cid could
    # read/delete it by naming the storing owner. This JSON object maps
    # additional API keys to fixed owner identities — a request
    # authenticated with one of these keys is bound to that owner and the
    # caller-supplied owner is ignored. MEMORY_API_KEY itself binds all
    # its callers to the single tenant "shared".
    memory_api_key_owners: str | None = None

    # AUTHZ-MEMORY-OPEN-MODE-FAILOPEN-1 (#3029): with neither key configured
    # the service used to run "open mode" — any caller could store/read/
    # delete under ANY owner namespace, a fail-open default. Open mode now
    # requires this explicit opt-in (single-tenant/loopback deployments);
    # without it the authenticated routes refuse with 503. The fleet runs
    # no memory service today, so the fail-closed default strands nothing.
    memory_open_mode: bool = False


settings = Settings()
