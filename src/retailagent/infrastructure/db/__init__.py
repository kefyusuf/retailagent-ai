"""PostgreSQL access via SQLAlchemy's asyncio engine and psycopg 3."""

import asyncio
import os

from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

DATABASE_URL_ENV = "RETAILAGENT_DATABASE_URL"

# Local project choices, not external standards.
POOL_SIZE = 5
MAX_OVERFLOW = 5
POOL_TIMEOUT_SECONDS = 2
CONNECT_TIMEOUT_SECONDS = 2
PING_TIMEOUT_SECONDS = 3.0


SUPPORTED_DRIVERNAME = "postgresql+psycopg"
PASSWORD_PLACEHOLDER = "REPLACE_ME"
MAX_PORT = 65535


class DatabaseConfigError(ValueError):
    """Database configuration is unusable. Messages never contain the URL."""


def parse_database_url(raw: str) -> URL:
    """Parse and validate a database URL with SQLAlchemy's ``make_url``.

    Only ``postgresql+psycopg`` URLs with username, non-placeholder password,
    host and database are accepted. Percent-encoded credentials are decoded by
    SQLAlchemy.
    """
    try:
        url = make_url(raw)
    except ArgumentError:
        raise DatabaseConfigError("database URL could not be parsed") from None
    except ValueError:
        # SQLAlchemy 2.1.9 converts the port with int(); a non-numeric or
        # empty port raises a bare ValueError.
        raise DatabaseConfigError("database URL port must be a number") from None
    if url.port is not None and not 1 <= url.port <= MAX_PORT:
        raise DatabaseConfigError(f"database URL port must be between 1 and {MAX_PORT}")
    if url.drivername != SUPPORTED_DRIVERNAME:
        raise DatabaseConfigError(
            f"database URL must use the {SUPPORTED_DRIVERNAME} driver"
        )
    if not url.username or not url.password or not url.host or not url.database:
        raise DatabaseConfigError(
            "database URL must include username, password, host and database"
        )
    if url.password == PASSWORD_PLACEHOLDER:
        raise DatabaseConfigError(
            "database URL still contains the placeholder password"
        )
    return url


def database_url_from_env() -> str | None:
    """Return the configured database URL, or ``None`` when unset or blank."""
    return os.environ.get(DATABASE_URL_ENV, "").strip() or None


def create_engine(url: URL) -> AsyncEngine:
    """Create a bounded async engine from a validated URL. Does not connect."""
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
