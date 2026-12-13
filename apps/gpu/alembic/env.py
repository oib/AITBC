"""Alembic environment for the GPU service.

V23-47: this app had no migration infrastructure at all. Its models declare money as
``Decimal`` with ``max_digits=20, decimal_places=8``, but ``init_db`` only calls
``SQLModel.metadata.create_all``, which adds *missing tables* and never alters existing
ones — so the deployed ``gpu_registry.price_per_hour`` was still ``FLOAT`` with live rows in
it while the model said ``Numeric(20, 8)``.

The service runs on an async driver (``sqlite+aiosqlite``). Migrations deliberately use the
**sync** driver against the same database: batch-mode ALTER, which SQLite requires for a type
change, is a synchronous operation, and there is nothing to be gained from driving DDL
through an event loop.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool
# (registers the tables)


from gpu_service.domain import gpu_market  # noqa: E402,F401
from gpu_service.domain.base import gpu_metadata  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# This service's tables are on their own MetaData, not the global SQLModel one, because
# apps/coordinator-api defines the same six table names -- see gpu_service/domain/base.py
# (V23-72). Autogenerate must read the same registry create_all writes, or it would compare
# this database against an empty model set and emit a migration dropping every table.
target_metadata = gpu_metadata


def _sync_database_url() -> str:
    """The service's own database URL, on a synchronous driver.

    Read through the same resolver ``gpu_service.storage`` uses, so migrations
    and the running service cannot end up pointed at different files
    (PG-TARGET-1, #3910). Importing ``storage`` directly would construct an
    async engine as a side effect, which is not wanted here.
    """
    from aitbc.constants import DATA_DIR
    from aitbc.database.target import resolve_service_database_url

    return resolve_service_database_url(
        default_url=f"sqlite+aiosqlite:///{DATA_DIR}/data/gpu_service.db",
        default_db_name="aitbc_gpu",
        async_=False,
    )


def _resolved_target() -> str:
    """The URL, echoed to stderr before anything runs.

    Edge requires a matching DATABASE_ADAPTER and DATABASE_URL pair; GPU
    reads DATABASE_URL directly. Both print their resolved target.
    """
    url = _sync_database_url()
    print(f"alembic: target database -> {url}", file=sys.stderr)
    return url


# #3922: honor the test-suite sqlite durability bypass — the env flag is
# inherited by `python -m alembic` subprocesses, which do not see the
# in-process sqlite3.connect patch the root conftest installs. Production
# alembic runs never set it.
import os  # noqa: E402
from pathlib import Path  # noqa: E402

if os.environ.get("AITBC_TEST_SQLITE_NOSYNC"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from aitbc.testing.sqlite_nosync import install_connect_wrapper

    install_connect_wrapper()


def run_migrations_offline() -> None:
    context.configure(
        url=_resolved_target(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _resolved_target()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    # #4615: postgresql@<cluster> reports active before accepting connections —
    # wait for readiness instead of failing the start on the first connect.
    from aitbc.database.readiness import wait_for_database_ready

    wait_for_database_ready(connectable, service="gpu")
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
