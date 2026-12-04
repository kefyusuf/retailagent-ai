"""PostgreSQL access via SQLAlchemy's asyncio engine and psycopg 3."""

import asyncio
import os

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

DATABASE_URL_ENV = "RETAILAGENT_DATABASE_URL"

# Local project choices, not external standards.
POOL_SIZE = 5
MAX_OVERFLOW = 5
POOL_TIMEOUT_SECONDS = 2
CONNECT_TIMEOUT_SECONDS = 2
PING_TIMEOUT_SECONDS = 3.0


def database_url_from_env() -> str | None:
    """Return the configured database URL, or ``None`` when unset or blank."""
    return os.environ.get(DATABASE_URL_ENV, "").strip() or None


def create_engine(url: str) -> AsyncEngine:
    """Create a bounded async engine. No connection is opened here.

    Raises ``sqlalchemy.exc.ArgumentError`` (or ``NoSuchModuleError``) for an
    invalid URL.
    """
    return create_async_engine(
        url,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_pre_ping=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )


async def ping(engine: AsyncEngine, timeout: float = PING_TIMEOUT_SECONDS) -> bool:
    """Run an authenticated ``SELECT 1`` within ``timeout`` seconds."""
    try:
        async with asyncio.timeout(timeout):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError, TimeoutError):
        return False
    return True
