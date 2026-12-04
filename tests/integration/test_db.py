"""Real PostgreSQL integration tests.

Run explicitly against a disposable Compose project, never a shared database:

    uv run --locked pytest -m integration

Requires ``RETAILAGENT_IT_DATABASE_URL`` and ``RETAILAGENT_IT_COMPOSE_PROJECT``.
The outage test stops and restarts that project's ``db`` service.
"""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from retailagent.api.app import create_app
from retailagent.infrastructure.db import DATABASE_URL_ENV

pytestmark = pytest.mark.integration


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.fail(f"{name} must be set for integration tests")
    return value


@pytest.fixture(scope="module")
def database_url() -> str:
    return _required_env("RETAILAGENT_IT_DATABASE_URL")


@pytest.fixture(scope="module")
def compose_project() -> str:
    return _required_env("RETAILAGENT_IT_COMPOSE_PROJECT")


def _client(url: str) -> TestClient:
    # psycopg's async mode cannot use the Windows Proactor loop.
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["loop_factory"] = asyncio.SelectorEventLoop
    return TestClient(create_app(database_url=url), backend_options=options)


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, DATABASE_URL_ENV: url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _compose(project: str, *args: str) -> None:
    subprocess.run(
        ["docker", "compose", "-p", project, *args],
        check=True,
        capture_output=True,
        timeout=120,
    )


def _revision(url: str) -> list[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT version_num FROM alembic_version"))
            return [row[0] for row in rows]
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def migrated(database_url: str) -> Iterator[str]:
    first = _alembic(database_url, "upgrade", "head")
    assert first.returncode == 0, first.stderr
    yield database_url


def test_migration_is_repeatable_and_tracked(migrated: str) -> None:
    repeat = _alembic(migrated, "upgrade", "head")
    assert repeat.returncode == 0, repeat.stderr
    current = _alembic(migrated, "current")
    assert current.returncode == 0
    assert "0001_baseline (head)" in current.stdout
    assert _revision(migrated) == ["0001_baseline"]


def test_ready_with_reachable_database(migrated: str) -> None:
    with _client(migrated) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ready"}


def test_engine_is_disposed_on_shutdown(migrated: str) -> None:
    client = _client(migrated)
    app = client.app
    with client:
        assert client.get("/health/ready").status_code == 200
        assert app.state.engine.pool.checkedout() == 0  # type: ignore[attr-defined]
    assert app.state.engine is None  # type: ignore[attr-defined]


def test_outage_and_recovery_without_restart(
    migrated: str, compose_project: str
) -> None:
    password = migrated.split(":")[2].split("@")[0]
    with _client(migrated) as client:
        assert client.get("/health/ready").status_code == 200

        _compose(compose_project, "stop", "db")
        try:
            started = time.monotonic()
            down = client.get("/health/ready")
            elapsed = time.monotonic() - started
            assert down.status_code == 503
            assert down.headers["content-type"] == "application/problem+json"
            assert password not in down.text
            assert "psycopg" not in down.text
            assert elapsed < 5
            assert client.get("/health/live").status_code == 200
        finally:
            _compose(compose_project, "start", "db")
            _compose(compose_project, "up", "--wait", "db")

        deadline = time.monotonic() + 30
        while client.get("/health/ready").status_code != 200:
            assert time.monotonic() < deadline, "readiness did not recover"
            time.sleep(0.5)

    # Data in the named volume survives the stop/start.
    assert _revision(migrated) == ["0001_baseline"]
