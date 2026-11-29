from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import SettingsConfigDict

from aitbc.constants import BLOCKCHAIN_RPC_URL, DATA_DIR
from aitbc.utils.env import is_production
from aitbc_shared import DatabaseConfig, ServiceSettings


class Settings(ServiceSettings):
    """Runtime configuration for the wallet daemon service."""

    app_name: str = Field(default="AITBC Wallet Daemon")
    # WALLET_-prefixed env names (#3305): bare DEBUG/HOST/PORT are generic
    # names other services on a shared env file also bind.
    debug: bool = Field(default=False, alias="WALLET_DEBUG")

    coordinator_base_url: str = Field(default="http://127.0.0.1:8203", alias="COORDINATOR_BASE_URL")
    coordinator_api_key: str = Field(..., alias="COORDINATOR_API_KEY")

    # Blockchain RPC configuration for on-chain operations
    blockchain_rpc_url: str = Field(default=BLOCKCHAIN_RPC_URL, alias="BLOCKCHAIN_RPC_URL")

    # Database — uses shared DatabaseConfig with SQLite adapter
    database: DatabaseConfig = Field(default_factory=lambda: DatabaseConfig(adapter="sqlite", db_filename="wallet_ledger.db"))
    host: str = Field(default="127.0.0.1", alias="WALLET_HOST")
    port: int = Field(default=8108, alias="WALLET_PORT")

    # Authentication / authorization
    api_key: str | None = Field(default=None, alias="WALLET_API_KEY")
    auth_enabled: bool = Field(default=True, alias="WALLET_AUTH_ENABLED")

    # Receipt signature trust: comma-separated Ed25519 key_ids (e.g. the
    # coordinator's RECEIPT_SIGNING key). When set, a receipt signature whose
    # embedded key_id is not listed verifies as invalid — a self-made keypair
    # can no longer produce a "valid" receipt.
    trusted_receipt_key_ids: str = Field(default="", alias="TRUSTED_RECEIPT_KEY_IDS")

    @property
    def trusted_receipt_key_id_set(self) -> frozenset[str] | None:
        ids = {k.strip() for k in self.trusted_receipt_key_ids.split(",") if k.strip()}
        return frozenset(ids) if ids else None

    @property
    def ledger_db_path(self) -> Path:
        """Backward-compatible property: returns the ledger DB path as a Path."""
        url = self.database.effective_url
        # effective_url returns "sqlite:///path/to/db" — extract the path
        if url.startswith("sqlite:///"):
            return Path(url.removeprefix("sqlite:///"))
        return DATA_DIR / "data" / "wallet_ledger.db"

    @field_validator("coordinator_api_key")
    @classmethod
    def validate_api_key(cls, v: str) -> str:
        if v.startswith("$") or not v or v == "your_api_key_here":
            raise ValueError("COORDINATOR_API_KEY must be set to a valid value and cannot be a template placeholder")
        return v

    @field_validator("blockchain_rpc_url")
    @classmethod
    def validate_blockchain_rpc_url(cls, v: str) -> str:
        if "localhost" in v or "127.0.0.1" in v:
            if is_production() and os.getenv("ALLOW_LOCAL_BLOCKCHAIN_RPC", "").strip().lower() not in (
                "1",
                "true",
                "yes",
                "on",
            ):
                raise ValueError("BLOCKCHAIN_RPC_URL cannot be localhost in production")
        return v

    @model_validator(mode="after")
    def set_api_key_default(self) -> Settings:
        # #3305: WALLET_AUTH_ENABLED=false opens every admin route — it must
        # be a deliberate two-line decision (plus WALLET_ALLOW_AUTH_DISABLED),
        # never a single stray env var.
        if not self.auth_enabled and os.getenv("WALLET_ALLOW_AUTH_DISABLED", "").strip().lower() not in (
            "1",
            "true",
            "yes",
            "on",
        ):
            raise ValueError(
                "WALLET_AUTH_ENABLED=false requires WALLET_ALLOW_AUTH_DISABLED=1 — "
                "auth-off is refused by default so one env line cannot open every admin route (#3305)"
            )
        # Fallback to coordinator API key for admin endpoint authentication —
        # but only outside the fail-closed gate. #1857: the coordinator key is
        # the cluster-wide secret carried by many services, so letting it
        # double as the wallet admin key means one env leak admin's every
        # wallet (create/import with caller secrets, sign, broadcast). Same
        # migration pattern as TRUSTED_RECEIPT_KEY_IDS below: production or an
        # explicit REQUIRE_WALLET_API_KEY refuses the fallback; elsewhere the
        # legacy behaviour stays until env rollout lands WALLET_API_KEY.
        if self.auth_enabled and self.api_key is None:
            require_wallet_key = is_production() or os.getenv("REQUIRE_WALLET_API_KEY", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            if require_wallet_key:
                raise ValueError(
                    "WALLET_API_KEY must be set when auth is enabled in production "
                    "(or REQUIRE_WALLET_API_KEY=1) — falling back to COORDINATOR_API_KEY "
                    "makes the cluster-wide secret the wallet admin key (#1857)"
                )
            self.api_key = self.coordinator_api_key
        # F4: an unset trust set means every receipt verifies under the legacy
        # any-key behavior — the spoofing surface the pin exists to close.
        # Refuse to start in production, or wherever the operator sets the
        # dedicated gate (the wallet env does not carry ENVIRONMENT=production,
        # so REQUIRE_TRUSTED_RECEIPT_KEYS is the explicit fleet control).
        require_trust = is_production() or os.getenv("REQUIRE_TRUSTED_RECEIPT_KEYS", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if require_trust and self.trusted_receipt_key_id_set is None:
            raise ValueError(
                "TRUSTED_RECEIPT_KEY_IDS must be set when REQUIRE_TRUSTED_RECEIPT_KEYS is on or in production — "
                "without it, receipt verification accepts signatures from any self-made keypair"
            )
        return self

    # No env_file: ServiceSettings' ".env" would be read from the service's
    # CWD — /opt/aitbc, a directory the unit historically kept writable — so
    # a file the service itself can write could set WALLET_AUTH_ENABLED,
    # WALLET_API_KEY or WALLET_DEBUG (#3305). Configuration comes from the
    # process environment (systemd EnvironmentFile) only.
    model_config = SettingsConfigDict(env_file=None, case_sensitive=False, extra="ignore")


settings = Settings()
