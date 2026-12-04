"""Real PostgreSQL integration tests on a disposable, verified-owned target.

    uv run --locked pytest -m integration

The suite never accepts a target from the environment. It creates a fresh
Compose project with a unique name, generated credentials, a free loopback port
and its own volume, verifies ownership (no pre-existing resources, Compose
labels, loopback port mapping) and only then migrates, stops or starts it.
Teardown stops and removes the containers and network; the test volume is kept
and its name reported (remove it with ``docker volume rm <name>``).

The ownership checks themselves run in the default (unit) test run, with a
recording fake for ``docker``, to prove that nothing is mutated for an unsafe
target.
"""

import asyncio
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, text

from retailagent.api.app import create_app
from retailagent.infrastructure.db import DATABASE_URL_ENV

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "compose.yaml"
PROJECT_PREFIX = "retailagent-it-"
DB_USER = "retailagent_owner"
DB_NAME = "retailagent"
LOOPBACK = "127.0.0.1"

Runner = Callable[[list[str], Mapping[str, str] | None], str]


class UnsafeTargetError(RuntimeError):
    """The target is not a verified disposable test resource."""


@dataclass(frozen=True)
class OwnedTarget:
    project: str
    port: int
    password: str = field(repr=False)

    @property
    def url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=DB_USER,
            password=self.password,
            host=LOOPBACK,
            port=self.port,
            database=DB_NAME,
        )

    @property
    def volume(self) -> str:
        return f"{self.project}_db_data"


def _compose(project: str, *args: str) -> list[str]:
    return ["docker", "compose", "-f", str(COMPOSE_FILE), "-p", project, *args]


def _compose_env(port: int, password: str) -> dict[str, str]:
    # Explicit values win over any developer .env next to compose.yaml.
    return {
        **os.environ,
        "RETAILAGENT_DB_PORT": str(port),
        "RETAILAGENT_DB_PASSWORD": password,
    }


def _label_filter(project: str) -> list[str]:
    return ["--filter", f"label=com.docker.compose.project={project}"]


def provision(run: Runner, project: str, port: int, password: str) -> OwnedTarget:
    """Create and verify a fresh disposable database. Raises before mutating."""
    if not project.startswith(PROJECT_PREFIX) or len(project) <= len(PROJECT_PREFIX):
        raise UnsafeTargetError("project name is not a disposable test project")
    for kind in ("ps -a", "volume ls", "network ls"):
        listed = run(["docker", *kind.split(), "-q", *_label_filter(project)], None)
        if listed.strip():
            raise UnsafeTargetError(f"project already has resources ({kind})")
    target = OwnedTarget(project=project, port=port, password=password)
    run(_compose(project, "up", "-d", "--wait", "db"), _compose_env(port, password))
    verify_owned(run, target)
    return target


def verify_owned(run: Runner, target: OwnedTarget) -> None:
    """Confirm the running service belongs to the target and is loopback-only."""
    env = _compose_env(target.port, target.password)
    container = run(_compose(target.project, "ps", "-q", "db"), env).strip()
    if not container or "\n" in container:
        raise UnsafeTargetError("expected exactly one db container")
    label = run(
        [
            "docker",
            "inspect",
            "--format",
            '{{index .Config.Labels "com.docker.compose.project"}}',
            container,
        ],
        None,
    ).strip()
    if label != target.project:
        raise UnsafeTargetError("container does not belong to the test project")
    mapped = run(_compose(target.project, "port", "db", "5432"), env).strip()
    if mapped != f"{LOOPBACK}:{target.port}":
        raise UnsafeTargetError("db port is not the expected loopback mapping")


def stop_db(run: Runner, target: OwnedTarget) -> None:
    verify_owned(run, target)
    env = _compose_env(target.port, target.password)
    run(_compose(target.project, "stop", "db"), env)


def start_db(run: Runner, target: OwnedTarget) -> None:
    env = _compose_env(target.port, target.password)
    run(_compose(target.project, "up", "-d", "--wait", "db"), env)
    verify_owned(run, target)


def teardown(run: Runner, target: OwnedTarget) -> None:
    env = _compose_env(target.port, target.password)
    run(_compose(target.project, "down", "--remove-orphans"), env)


def migrate(target: OwnedTarget, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        DATABASE_URL_ENV: target.url.render_as_string(hide_password=False),
    }
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _docker(cmd: list[str], env: Mapping[str, str] | None) -> str:
    result = subprocess.run(
        cmd,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    if result.returncode != 0:
        # Docker output does not contain the password (passed as a secret).
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {result.stderr.strip()}")
    return result.stdout


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port: int = sock.getsockname()[1]
        return port


# --- Ownership checks (default run, no Docker) ------------------------------


class RecordingRunner:
    def __init__(self, responses: Mapping[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.responses = dict(responses or {})

    def __call__(self, cmd: list[str], env: Mapping[str, str] | None) -> str:
        self.calls.append(cmd)
        for key, value in self.responses.items():
            if key in " ".join(cmd):
                return value
        return ""

    def mutated(self) -> bool:
        verbs = {"up", "stop", "start", "down", "rm"}
        return any(verbs & set(cmd) for cmd in self.calls)


@pytest.mark.parametrize("project", ["retailagent-dev", "other", PROJECT_PREFIX])
def test_provision_rejects_non_test_project_without_docker_calls(
    project: str,
) -> None:
    run = RecordingRunner()
    with pytest.raises(UnsafeTargetError):
        provision(run, project, 55999, "pw")
    assert run.calls == []


@pytest.mark.parametrize("existing", ["ps -a", "volume ls", "network ls"])
def test_provision_rejects_preexisting_resources_before_mutation(
    existing: str,
) -> None:
    run = RecordingRunner({f"docker {existing}": "abc123\n"})
    with pytest.raises(UnsafeTargetError):
        provision(run, f"{PROJECT_PREFIX}x1", 55999, "pw")
    assert not run.mutated()


def _owned_responses(project: str, label: str, mapped: str) -> dict[str, str]:
    return {
        f"-p {project} ps -q db": "c0ffee\n",
        "docker inspect": f"{label}\n",
        f"-p {project} port db 5432": f"{mapped}\n",
    }


@pytest.mark.parametrize(
    ("label", "mapped"),
    [
        ("retailagent-dev", f"{LOOPBACK}:55999"),
        (f"{PROJECT_PREFIX}x1", "0.0.0.0:55999"),
        (f"{PROJECT_PREFIX}x1", f"{LOOPBACK}:55432"),
    ],
)
def test_stop_refuses_unverified_target(label: str, mapped: str) -> None:
    target = OwnedTarget(project=f"{PROJECT_PREFIX}x1", port=55999, password="pw")
    run = RecordingRunner(_owned_responses(target.project, label, mapped))
    with pytest.raises(UnsafeTargetError):
        stop_db(run, target)
    assert not run.mutated()


def test_stop_runs_only_for_verified_target() -> None:
    target = OwnedTarget(project=f"{PROJECT_PREFIX}x1", port=55999, password="pw")
    run = RecordingRunner(
        _owned_responses(target.project, target.project, f"{LOOPBACK}:55999")
    )
    stop_db(run, target)
    assert run.calls[-1] == _compose(target.project, "stop", "db")


def test_target_repr_hides_password() -> None:
    target = OwnedTarget(project=f"{PROJECT_PREFIX}x1", port=1, password="s3cret")
    assert "s3cret" not in repr(target)
    assert "s3cret" not in repr(target.url)


# --- Real PostgreSQL (integration marker) ------------------------------------


@pytest.fixture(scope="module")
def target() -> Iterator[OwnedTarget]:
    project = f"{PROJECT_PREFIX}{secrets.token_hex(4)}"
    owned = provision(
        _docker, project, _free_loopback_port(), secrets.token_urlsafe(24)
    )
    print(f"\n[it] project={owned.project} port={owned.port} volume={owned.volume}")
    try:
        yield owned
    finally:
        teardown(_docker, owned)
        print(f"[it] removed containers/network; kept volume {owned.volume}")


@pytest.fixture(scope="module")
def migrated(target: OwnedTarget) -> OwnedTarget:
    first = migrate(target, "upgrade", "head")
    assert first.returncode == 0, first.stderr
    return target


def _client(target: OwnedTarget) -> TestClient:
    # psycopg's async mode cannot use the Windows Proactor loop.
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["loop_factory"] = asyncio.SelectorEventLoop
    url = target.url.render_as_string(hide_password=False)
    return TestClient(create_app(database_url=url), backend_options=options)


def _revision(target: OwnedTarget) -> list[str]:
    engine = create_engine(target.url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT version_num FROM alembic_version"))
            return [row[0] for row in rows]
    finally:
        engine.dispose()


@pytest.mark.integration
def test_compose_rejects_missing_or_empty_password_before_creating_resources() -> None:
    project = f"{PROJECT_PREFIX}pw{secrets.token_hex(3)}"
    for password in (None, ""):
        env = {k: v for k, v in os.environ.items() if k != "RETAILAGENT_DB_PASSWORD"}
        if password is not None:
            env["RETAILAGENT_DB_PASSWORD"] = password
        result = subprocess.run(
            [*_compose(project, "--env-file", os.devnull, "up", "-d", "db")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode != 0
        assert "db_password" in result.stderr
    for kind in ("ps -a", "volume ls", "network ls"):
        assert not _docker(
            ["docker", *kind.split(), "-q", *_label_filter(project)], None
        )


@pytest.mark.integration
def test_fresh_migration_is_repeatable_and_tracked(migrated: OwnedTarget) -> None:
    repeat = migrate(migrated, "upgrade", "head")
    assert repeat.returncode == 0, repeat.stderr
    current = migrate(migrated, "current")
    assert current.returncode == 0
    assert "0001_baseline (head)" in current.stdout
    assert _revision(migrated) == ["0001_baseline"]


@pytest.mark.integration
def test_ready_with_reachable_database(migrated: OwnedTarget) -> None:
    with _client(migrated) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ready"}


@pytest.mark.integration
def test_engine_is_disposed_on_shutdown(migrated: OwnedTarget) -> None:
    client = _client(migrated)
    app = client.app
    with client:
        assert client.get("/health/ready").status_code == 200
        assert app.state.engine.pool.checkedout() == 0  # type: ignore[attr-defined]
    assert app.state.engine is None  # type: ignore[attr-defined]


@pytest.mark.integration
def test_outage_and_recovery_without_restart(migrated: OwnedTarget) -> None:
    with _client(migrated) as client:
        assert client.get("/health/ready").status_code == 200

        stop_db(_docker, migrated)
        try:
            started = time.monotonic()
            down = client.get("/health/ready")
            elapsed = time.monotonic() - started
            assert down.status_code == 503
            assert down.headers["content-type"] == "application/problem+json"
            assert migrated.password not in down.text
            assert "psycopg" not in down.text
            assert elapsed < 5
            print(f"\n[it] ready while db stopped: 503 in {elapsed:.2f}s")
            assert client.get("/health/live").status_code == 200
        finally:
            start_db(_docker, migrated)

        deadline = time.monotonic() + 30
        while client.get("/health/ready").status_code != 200:
            assert time.monotonic() < deadline, "readiness did not recover"
            time.sleep(0.5)

    # Data in the test volume survives the stop/start.
    assert _revision(migrated) == ["0001_baseline"]
