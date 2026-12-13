from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool


# Importing the models is what registers them on governance_metadata.
from governance_service.domain import governance as _models  # noqa: F401
from governance_service.domain.base import governance_metadata

# this is the Alembic Config object
config = context.config


def _sync_database_url() -> str:
    """Build a sync DB URL from the same env vars as storage.py.

    storage.py uses async drivers (asyncpg/aiosqlite); Alembic uses sync
    drivers (psycopg2/sqlite). Convert the async URL to its sync equivalent.
    """
    from aitbc.constants import DATA_DIR
    from aitbc.database.target import resolve_service_database_url

    return resolve_service_database_url(
        default_url=f"sqlite+aiosqlite:///{DATA_DIR}/data/governance_service.db",
        default_db_name="aitbc_governance",
        async_=False,
    )


# Override the hardcoded URL in alembic.ini with the env-var-derived one
config.set_main_option("sqlalchemy.url", _sync_database_url())

# Interpret the config file for Python logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# add your model's MetaData object here.
# This service's tables are on their own MetaData, not the global SQLModel one, because
# apps/coordinator-api defines five of the same table names -- see
# governance_service/domain/base.py (V23-72). Autogenerate must read the same registry
# create_all writes, or it would compare this database against an empty model set and emit a
# migration dropping every table.
target_metadata = governance_metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


# #3922: honor the test-suite sqlite durability bypass — the env flag is
# inherited by `python -m alembic` subprocesses, which do not see the
# in-process sqlite3.connect patch the root conftest installs. Production
# alembic runs never set it.
import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

if os.environ.get("AITBC_TEST_SQLITE_NOSYNC"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from aitbc.testing.sqlite_nosync import install_connect_wrapper

    install_connect_wrapper()


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.
    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    # #4615: postgresql@<cluster> reports active before accepting connections —
    # wait for readiness instead of failing the start on the first connect.
    from aitbc.database.readiness import wait_for_database_ready

    wait_for_database_ready(connectable, service="governance")

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
