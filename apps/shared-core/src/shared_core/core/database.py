"""Shared database utilities for AITBC services."""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import declarative_base, sessionmaker

from aitbc.database.pooling import create_async_pooled_engine, create_pooled_engine

from .config import DatabaseConfig

Base = declarative_base()


def get_engine(config: DatabaseConfig):
    """Create SQLAlchemy engine based on configuration.

    #3910: delegates to the canonical pooling factories — dialect detection,
    sqlite pragmas, pool kwargs and the postgres ssl arg live there now
    instead of being re-implemented (incompletely) per caller.
    """
    return create_pooled_engine(
        config.effective_url,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_pre_ping=config.pool_pre_ping,
        echo=config.db_echo if hasattr(config, "db_echo") else False,
    )


def get_sessionmaker(engine):
    """Create session factory.

    ``expire_on_commit=False`` is the fleet convention (#1585): the default
    ``True`` expires every attribute on commit, so any post-commit read of a
    committed object raises ``DetachedInstanceError``/``MissingGreenlet``.
    Callers that need fresh post-commit values must ``session.refresh()``
    explicitly.
    """
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


# Async support (for async services)
def get_async_engine(config: DatabaseConfig):
    """Create async SQLAlchemy engine via the canonical pooled factory."""
    return create_async_pooled_engine(
        config.effective_url,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_pre_ping=config.pool_pre_ping,
        echo=config.db_echo if hasattr(config, "db_echo") else False,
    )


async def get_async_session(engine) -> AsyncGenerator[AsyncSession]:
    """Dependency for FastAPI async endpoints."""
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
