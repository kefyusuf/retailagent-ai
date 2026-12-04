import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from retailagent.infrastructure.db import (
    DATABASE_URL_ENV,
    DatabaseConfigError,
    create_engine,
    parse_database_url,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
URL = "postgresql+psycopg://user:s3cret-pw@127.0.0.1:1/nodb"


def test_engine_has_bounded_pool_and_hides_password() -> None:
    engine: AsyncEngine = create_engine(parse_database_url(URL))
    pool = engine.sync_engine.pool
    assert pool.size() == 5  # type: ignore[attr-defined]
    assert pool._max_overflow == 5  # type: ignore[attr-defined]
    assert pool._timeout == 2  # type: ignore[attr-defined]
    assert pool._pre_ping is True
    assert "s3cret" not in repr(engine)
    assert engine.dialect.driver == "psycopg"


def test_encoded_password_is_decoded() -> None:
    url = parse_database_url("postgresql+psycopg://user:p%40ss%3Aw%2Fd@localhost/db")
    assert url.password == "p@ss:w/d"
    assert url.username == "user"
    assert url.host == "localhost"
    assert url.database == "db"


@pytest.mark.parametrize(
    "raw",
    [
        "not a url",
        "sqlite:///s3cret.db",
        "postgresql://user:s3cret@localhost/db",
        "postgresql+asyncpg://user:s3cret@localhost/db",
        "postgresql+psycopg://user@localhost/db",
        "postgresql+psycopg://user:@localhost/db",
        "postgresql+psycopg://:s3cret@localhost/db",
        "postgresql+psycopg://user:s3cret@/db",
        "postgresql+psycopg://user:s3cret@localhost",
        "postgresql+psycopg://user:REPLACE_ME@localhost/db",
    ],
)
def test_unsupported_or_incomplete_url_is_rejected_without_echo(raw: str) -> None:
    with pytest.raises(DatabaseConfigError) as info:
        parse_database_url(raw)
    assert "s3cret" not in str(info.value)
    assert "REPLACE_ME" not in str(info.value)


def test_migrations_reject_invalid_url_before_connecting() -> None:
    env = {**os.environ, DATABASE_URL_ENV: "sqlite:///s3cret.db"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "postgresql+psycopg" in result.stderr
    assert "s3cret" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert not (REPO_ROOT / "s3cret.db").exists()


@pytest.mark.parametrize("port", ["abc", "", "1e3", "0", "-1", "65536", "99999"])
def test_malformed_or_out_of_range_port_is_rejected_without_echo(port: str) -> None:
    with pytest.raises(DatabaseConfigError) as info:
        parse_database_url(f"postgresql+psycopg://user:s3cret@localhost:{port}/db")
    assert "s3cret" not in str(info.value)
    assert info.value.__cause__ is None


@pytest.mark.parametrize("port", ["1", "5432", "65535"])
def test_valid_port_is_accepted(port: str) -> None:
    url = parse_database_url(f"postgresql+psycopg://user:pw@localhost:{port}/db")
    assert url.port == int(port)


@pytest.mark.parametrize("port", ["abc", "99999"])
def test_migrations_reject_invalid_port_before_connecting(port: str) -> None:
    env = {
        **os.environ,
        DATABASE_URL_ENV: f"postgresql+psycopg://user:s3cret@127.0.0.1:{port}/db",
    }
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "port" in result.stderr
    assert "s3cret" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert "connection" not in result.stderr.lower()


def test_migrations_require_configured_url() -> None:
    env = {k: v for k, v in os.environ.items() if k != DATABASE_URL_ENV}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert DATABASE_URL_ENV in result.stderr
