"""Shared configuration base for all AITBC services."""

import logging
import os

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aitbc.constants import DATA_DIR, LOG_DIR

logger = logging.getLogger(__name__)


def _database_adapter_from_scheme(scheme: str) -> str:
    """Base dialect for a URL scheme or adapter name.

    Driver qualifiers are dropped (``postgresql+asyncpg`` -> ``postgresql``)
    and the ``postgres`` alias maps to ``postgresql``.
    """
    scheme = scheme.lower().split("+", 1)[0]
    if scheme == "postgres":
        return "postgresql"
    return scheme


def _redact_url(url: str) -> str:
    """Strip any password from a URL for logging."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable-url>"
    if not parts.password:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    user = f"{parts.username}:***@" if parts.username else ""
    return urlunsplit((parts.scheme, f"{user}{host}", parts.path, parts.query, parts.fragment))


class DatabaseConfig(BaseSettings):
    """Database configuration with adapter selection.

    Subclasses can override ``db_filename`` to set a per-service default
    database file (SQLite) or database name (PostgreSQL) without
    reimplementing ``effective_url``.

    Environment variables are namespaced ``DATABASE_`` (``DATABASE_ADAPTER``,
    ``DATABASE_URL``, ``DATABASE_DB_FILENAME``, ``DATABASE_POOL_SIZE``, ...).
    The bare names this class used to read (``URL``, ``ADAPTER``,
    ``DB_FILENAME``, ``POOL_SIZE``) and any ``.env`` file in the process CWD
    no longer apply — a generic ``URL`` variable must not be able to repoint
    a service's database.

    ``DATABASE_URL`` is honored only as a pair with ``DATABASE_ADAPTER`` whose
    base scheme matches the URL's (driver qualifiers such as ``+asyncpg`` are
    ignored for the match but kept in the URL). This avoids silently
    switching a running deployment to PostgreSQL just because
    ``DATABASE_URL`` happens to be present in the environment.
    """

    adapter: str = "sqlite"  # sqlite, postgresql
    url: str | None = None
    db_filename: str = "service.db"
    pool_size: int = 10
    max_overflow: int = 20
    pool_pre_ping: bool = True

    @model_validator(mode="before")
    @classmethod
    def _reconcile_database_env(cls, data):
        """Gate the ``DATABASE_URL``/``DATABASE_ADAPTER`` pair; explicit args win.

        With ``env_prefix="DATABASE_"`` both variables bind to fields directly,
        so the merged ``data`` cannot distinguish an explicit constructor
        argument from an env-sourced one — except by value: an env-sourced
        value equals the variable it came from.

        * ``DATABASE_URL`` applies only when ``DATABASE_ADAPTER`` is also set
          and the base schemes match; the pair is atomic, so a lone
          ``DATABASE_ADAPTER`` cannot flip the service to
          ``postgresql://localhost`` either.
        * An explicit ``adapter`` that conflicts with the env URL's scheme
          wins: the env URL is dropped instead of overriding the caller.
        * ``postgres://`` (and ``postgres+driver://``) URLs are rewritten to
          the ``postgresql`` dialect SQLAlchemy registers.
        """
        if not isinstance(data, dict):
            return data

        env_url = os.environ.get("DATABASE_URL")
        env_adapter = os.environ.get("DATABASE_ADAPTER")

        url = data.get("url")
        adapter = data.get("adapter")
        url_from_env = url is not None and env_url is not None and url == env_url
        adapter_from_env = adapter is not None and env_adapter is not None and adapter == env_adapter

        env_scheme = _database_adapter_from_scheme(env_url.split("://", 1)[0]) if env_url else None
        pair_ok = env_scheme is not None and env_scheme == _database_adapter_from_scheme(env_adapter or "")

        explicit_adapter_conflicts = (
            url_from_env
            and adapter is not None
            and not adapter_from_env
            and _database_adapter_from_scheme(str(adapter)) != env_scheme
        )

        honor_env_url = url_from_env and pair_ok and not explicit_adapter_conflicts
        if url_from_env and not honor_env_url:
            data.pop("url", None)
        if adapter_from_env and not honor_env_url:
            data.pop("adapter", None)

        url = data.get("url")
        if isinstance(url, str):
            scheme, sep, rest = url.partition("://")
            if sep:
                base, _, driver = scheme.partition("+")
                if base.lower() == "postgres":
                    data["url"] = f"postgresql{'+' + driver if driver else ''}://{rest}"
        return data

    @model_validator(mode="after")
    def _log_resolved_target(self):
        logger.debug(
            "DatabaseConfig resolved: adapter=%s effective_url=%s",
            self.adapter,
            _redact_url(self.effective_url),
        )
        return self

    @property
    def effective_url(self) -> str:
        """Get the effective database URL."""
        if self.url:
            return self.url

        if self.adapter == "sqlite":
            return f"sqlite:///{DATA_DIR}/data/{self.db_filename}"

        return f"{self.adapter}://localhost:5432/{self.db_filename.removesuffix('.db')}"

    model_config = SettingsConfigDict(
        env_prefix="DATABASE_",
        case_sensitive=False,
        extra="allow",
    )


class ServiceSettings(BaseSettings):
    """Base settings for all AITBC microservices."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="allow")

    # Environment
    service_name: str = "aitbc-service"
    app_env: str = "dev"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    debug: bool = False

    # Logging
    log_level: str = "INFO"
    log_dir: str = str(LOG_DIR / "services")

    # Database — built per-instance so env vars are read at settings
    # construction, not at class-definition (import) time.
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)

    # API
    api_prefix: str = "/api/v1"

    # Feature flags
    enable_metrics: bool = True
    enable_health_check: bool = True
