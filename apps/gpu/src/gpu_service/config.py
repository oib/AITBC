"""Configuration for AITBC GPU Service (v0.6.6, v0.10.7 §B5).

Subclasses ``aitbc_shared.core.config.ServiceSettings`` to inherit common
service fields (service_name, app_env, debug, log_level, database, api_prefix,
enable_metrics, enable_health_check) while adding blockchain integration fields.
"""

from __future__ import annotations
from aitbc.constants import BLOCKCHAIN_RPC_URL

from aitbc_shared.core.config import ServiceSettings

from pydantic import Field
from pydantic_settings import SettingsConfigDict


class Settings(ServiceSettings):
    """GPU service settings (v0.6.6)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="allow")

    # API key for state-changing GPU market endpoints (shared with the CLI)
    auth_enabled: bool = True
    api_key: str | None = Field(default=None, alias="GPU_API_KEY")

    # Blockchain integration
    blockchain_rpc_url: str = BLOCKCHAIN_RPC_URL
    blockchain_rpc_api_key: str | None = Field(default=None, alias="BLOCKCHAIN_RPC_API_KEY")
    default_chain_id: str = "ait-hub"

    # Service binding (kept for backward compat with GPU_BIND_HOST/PORT env vars;
    # ServiceSettings also provides app_host/app_port)
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    gpu_bind_host: str = "0.0.0.0"
    gpu_bind_port: int = 8101

    # #3726: a RUNNING queue job older than this is presumed dead-worker and
    # failed by the next dequeue sweep.
    gpu_job_timeout_seconds: int = 3600


settings = Settings()
