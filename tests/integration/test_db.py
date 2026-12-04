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
from dataclasses import dataclass, field, replace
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
    container_id: str = ""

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


def _inspect(run: Runner, container_id: str, template: str) -> str:
    return run(["docker", "inspect", "--format", template, container_id], None).strip()


def _db_container_ids(run: Runner, target: OwnedTarget) -> list[str]:
    env = _compose_env(target.port, target.password)
    listed = run(_compose(target.project, "ps", "-a", "-q", "--no-trunc", "db"), env)
    return listed.split()


def provision(run: Runner, project: str, port: int, password: str) -> OwnedTarget:
    """Create and verify a fresh disposable database.

    Preflight failures raise before any mutation. Once ``up`` has been issued,
    a failure removes this run's Compose project (containers and network,
    never the volume) only if ownership is re-established; otherwise the
    resources are retained and reported. The original error is re-raised.
    """
    if not project.startswith(PROJECT_PREFIX) or len(project) <= len(PROJECT_PREFIX):
        raise UnsafeTargetError("project name is not a disposable test project")
    for kind in ("ps -a", "volume ls", "network ls"):
        listed = run(["docker", *kind.split(), "-q", *_label_filter(project)], None)
        if listed.strip():
            raise UnsafeTargetError(f"project already has resources ({kind})")
    # Holds the captured container ID once known; never rebound afterwards.
    target = OwnedTarget(project=project, port=port, password=password)
    try:
        run(_compose(project, "up", "-d", "--wait", "db"), _compose_env(port, password))
        ids = _db_container_ids(run, target)
        if len(ids) != 1:
            raise UnsafeTargetError("expected exactly one db container after creation")
        target = replace(target, container_id=ids[0])
        verify_running(run, target)
    except Exception as error:
        _cleanup_failed_provision(run, target, error)
        raise
    return target


def _cleanup_failed_provision(
    run: Runner, created: OwnedTarget, error: Exception
) -> None:
    """``compose down`` this project only if ownership is proven; never masks
    ``error``. Ambiguous ownership (missing, duplicated or foreign resources,
    or Docker unable to answer) retains everything."""
    project = created.project
    observed: list[str] = []
    try:
        observed = _db_container_ids(run, created)
        # A captured ID is authoritative: a different container is never adopted.
        expected = [created.container_id] if created.container_id else observed
        owned = len(observed) == 1 and observed == expected
        if owned:
            verify_identity(run, replace(created, container_id=observed[0]))
    except Exception:
        owned = False
    if not owned:
        captured = created.container_id[:12] or "none"
        seen = ", ".join(cid[:12] for cid in observed) or "none"
        error.add_note(
            f"ownership not established, no cleanup; resources retained for "
            f"project {project} (captured: {captured}; db containers: {seen})"
        )
    else:
        try:
            run(_compose(project, "down"), _compose_env(created.port, created.password))
        except Exception as cleanup_error:
            error.add_note(
                f"cleanup failed, resources retained for project {project}: "
                f"{type(cleanup_error).__name__}"
            )
    error.add_note(f"volume {created.volume} kept")


def verify_identity(run: Runner, target: OwnedTarget) -> None:
    """The project's only container is still the db container captured at
    creation, so project-wide Compose commands affect nothing else."""
    if not target.container_id:
        raise UnsafeTargetError("no captured container identity")
    if _db_container_ids(run, target) != [target.container_id]:
        raise UnsafeTargetError("db container is missing, replaced or duplicated")
    everything = run(
        ["docker", "ps", "-a", "-q", "--no-trunc", *_label_filter(target.project)],
        None,
    ).split()
    if everything != [target.container_id]:
        raise UnsafeTargetError("project contains containers other than the db")
    labels = {
        "com.docker.compose.project": target.project,
        "com.docker.compose.service": "db",
    }
    for label, expected in labels.items():
        template = f'{{{{index .Config.Labels "{label}"}}}}'
        if _inspect(run, target.container_id, template) != expected:
            raise UnsafeTargetError(f"container label {label} does not match")


def verify_running(run: Runner, target: OwnedTarget) -> None:
    """Identity check plus the expected loopback-only port mapping."""
    verify_identity(run, target)
    mapped = run(["docker", "port", target.container_id, "5432/tcp"], None).strip()
    if mapped != f"{LOOPBACK}:{target.port}":
        raise UnsafeTargetError("db port is not the expected loopback mapping")


def _wait_healthy(run: Runner, target: OwnedTarget, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while _inspect(run, target.container_id, "{{.State.Health.Status}}") != "healthy":
        if time.monotonic() > deadline:
            raise RuntimeError("restarted db container did not become healthy")
        time.sleep(1)


def stop_db(run: Runner, target: OwnedTarget) -> None:
    verify_running(run, target)
    run(["docker", "stop", target.container_id], None)


def start_db(run: Runner, target: OwnedTarget) -> None:
    """Restart the captured container itself; never recreate it."""
    verify_identity(run, target)
    run(["docker", "start", target.container_id], None)
    _wait_healthy(run, target)
    verify_running(run, target)


def teardown(run: Runner, target: OwnedTarget) -> None:
    """Remove the project's containers and network; keep the volume.

    If ownership can no longer be proven, nothing is removed and the error
    names the retained project.
    """
    try:
        verify_identity(run, target)
    except UnsafeTargetError as exc:
        raise UnsafeTargetError(
            f"teardown skipped, resources retained for project {target.project}: {exc}"
        ) from exc
    run(_compose(target.project, "down"), _compose_env(target.port, target.password))


def migrate(
    run: Runner, target: OwnedTarget, *args: str
) -> subprocess.CompletedProcess[str]:
    verify_running(run, target)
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


CID = "c" * 64
OTHER_CID = "d" * 64
PROJECT = f"{PROJECT_PREFIX}x1"
PORT = 55999


class RecordingRunner:
    """Fake ``docker``: answers by substring match and records every call."""

    def __init__(self, responses: Mapping[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.responses = dict(responses or {})

    def __call__(self, cmd: list[str], env: Mapping[str, str] | None) -> str:
        self.calls.append(cmd)
        joined = " ".join(cmd)
        for key, value in self.responses.items():
            if key in joined:
                return value
        return ""

    def mutated(self) -> bool:
        verbs = {"up", "stop", "start", "restart", "down", "rm", "create"}
        return any(verbs & set(cmd) for cmd in self.calls)


def _target() -> OwnedTarget:
    return OwnedTarget(project=PROJECT, port=PORT, password="pw", container_id=CID)


def _docker_state(
    *,
    listed: str = CID,
    project: str = PROJECT,
    service: str = "db",
    mapped: str = f"{LOOPBACK}:{PORT}",
    health: str = "healthy",
    project_ids: str | None = None,
) -> dict[str, str]:
    """Responses describing the current Docker state of the test project."""
    everything = listed if project_ids is None else project_ids
    return {
        f"-p {PROJECT} ps -a -q --no-trunc db": f"{listed}\n" if listed else "",
        # Project-wide listing with full IDs; distinct from the preflight query.
        f"ps -a -q --no-trunc --filter label=com.docker.compose.project={PROJECT}": (
            f"{everything}\n" if everything else ""
        ),
        '.Config.Labels "com.docker.compose.project"': f"{project}\n",
        '.Config.Labels "com.docker.compose.service"': f"{service}\n",
        "docker port": f"{mapped}\n" if mapped else "",
        ".State.Health.Status": f"{health}\n",
    }


@pytest.mark.parametrize("project", ["retailagent-dev", "other", PROJECT_PREFIX])
def test_provision_rejects_non_test_project_without_docker_calls(
    project: str,
) -> None:
    run = RecordingRunner()
    with pytest.raises(UnsafeTargetError):
        provision(run, project, PORT, "pw")
    assert run.calls == []


@pytest.mark.parametrize("existing", ["ps -a", "volume ls", "network ls"])
def test_provision_rejects_preexisting_resources_before_mutation(
    existing: str,
) -> None:
    run = RecordingRunner({f"docker {existing} -q --filter": "abc123\n"})
    with pytest.raises(UnsafeTargetError):
        provision(run, PROJECT, PORT, "pw")
    assert not run.mutated()


class FailingRunner(RecordingRunner):
    """RecordingRunner that raises for commands containing a given substring."""

    def __init__(
        self, responses: Mapping[str, str], failures: Mapping[str, Exception]
    ) -> None:
        super().__init__(responses)
        self.failures = dict(failures)

    def __call__(self, cmd: list[str], env: Mapping[str, str] | None) -> str:
        joined = " ".join(cmd)
        for key, error in self.failures.items():
            if key in joined:
                self.calls.append(cmd)
                raise error
        return super().__call__(cmd, env)


def _compose_down() -> list[str]:
    return _compose(PROJECT, "down")


def test_failed_up_cleans_up_only_this_run_and_keeps_volume() -> None:
    error = RuntimeError("compose up timed out")
    run = FailingRunner(_docker_state(), {" up -d --wait db": error})
    with pytest.raises(RuntimeError) as info:
        provision(run, PROJECT, PORT, "pw")
    assert info.value is error
    assert run.calls[-1] == _compose_down()
    assert not any("-v" in cmd or "--volumes" in cmd for cmd in run.calls)
    assert not any("prune" in cmd for cmd in run.calls)
    assert f"{PROJECT}_db_data" in "\n".join(getattr(error, "__notes__", []))


def test_failed_post_up_port_check_on_owned_container_cleans_up() -> None:
    run = RecordingRunner(_docker_state(mapped="0.0.0.0:1"))
    with pytest.raises(UnsafeTargetError):
        provision(run, PROJECT, PORT, "pw")
    assert run.calls[-1] == _compose_down()


def _assert_retained_without_cleanup(
    run: RecordingRunner, error: BaseException
) -> None:
    after_up = run.calls[
        [" ".join(c) for c in run.calls].index(
            " ".join(_compose(PROJECT, "up", "-d", "--wait", "db"))
        )
        + 1 :
    ]
    verbs = {"up", "stop", "start", "restart", "down", "rm", "create", "kill"}
    assert not any(verbs & set(cmd) for cmd in after_up)
    assert not any("prune" in cmd for cmd in run.calls)
    notes = "\n".join(getattr(error, "__notes__", []))
    assert "ownership not established" in notes
    assert f"resources retained for project {PROJECT}" in notes
    assert f"{PROJECT}_db_data" in notes


AMBIGUOUS = {
    "missing": {"listed": ""},
    "duplicated": {"listed": f"{CID}\n{OTHER_CID}"},
    "foreign-project-label": {"project": "retailagent-dev"},
    "foreign-service-label": {"service": "other"},
    "extra-container-in-project": {"project_ids": f"{CID}\n{OTHER_CID}"},
}


@pytest.mark.parametrize("state", AMBIGUOUS.values(), ids=AMBIGUOUS.keys())
def test_ambiguous_ownership_after_verification_failure_retains_resources(
    state: dict[str, str],
) -> None:
    run = RecordingRunner(_docker_state(**state))
    with pytest.raises(UnsafeTargetError) as info:
        provision(run, PROJECT, PORT, "pw")
    _assert_retained_without_cleanup(run, info.value)


@pytest.mark.parametrize("state", AMBIGUOUS.values(), ids=AMBIGUOUS.keys())
def test_ambiguous_ownership_after_failed_up_retains_resources(
    state: dict[str, str],
) -> None:
    error = RuntimeError("compose up timed out")
    run = FailingRunner(_docker_state(**state), {" up -d --wait db": error})
    with pytest.raises(RuntimeError) as info:
        provision(run, PROJECT, PORT, "pw")
    assert info.value is error
    _assert_retained_without_cleanup(run, error)


def test_docker_failure_during_ownership_check_retains_resources() -> None:
    error = RuntimeError("compose up timed out")
    run = FailingRunner(
        _docker_state(),
        {" up -d --wait db": error, "docker inspect": RuntimeError("daemon gone")},
    )
    with pytest.raises(RuntimeError) as info:
        provision(run, PROJECT, PORT, "pw")
    assert info.value is error
    _assert_retained_without_cleanup(run, error)


class SequenceRunner(RecordingRunner):
    """RecordingRunner whose answers for one key change on each call.

    The last answer repeats once the sequence is exhausted.
    """

    def __init__(
        self, responses: Mapping[str, str], sequences: Mapping[str, list[str]]
    ) -> None:
        super().__init__(responses)
        self.sequences = {key: list(values) for key, values in sequences.items()}

    def __call__(self, cmd: list[str], env: Mapping[str, str] | None) -> str:
        joined = " ".join(cmd)
        for key, values in self.sequences.items():
            if key in joined:
                self.calls.append(cmd)
                return values.pop(0) if len(values) > 1 else values[0]
        return super().__call__(cmd, env)


def test_captured_container_replaced_later_is_never_adopted_for_cleanup() -> None:
    # First observation captures CID; every later one sees OTHER_CID, also
    # correctly labelled. Cleanup must not rebind ownership to OTHER_CID.
    listing = f"-p {PROJECT} ps -a -q --no-trunc db"
    project_wide = (
        f"ps -a -q --no-trunc --filter label=com.docker.compose.project={PROJECT}"
    )
    run = SequenceRunner(
        _docker_state(),
        {listing: [f"{CID}\n", f"{OTHER_CID}\n"], project_wide: [f"{OTHER_CID}\n"]},
    )
    with pytest.raises(UnsafeTargetError) as info:
        provision(run, PROJECT, PORT, "pw")
    _assert_retained_without_cleanup(run, info.value)
    notes = "\n".join(getattr(info.value, "__notes__", []))
    assert CID[:12] in notes
    assert OTHER_CID[:12] in notes


def test_retained_resources_are_reported_by_container_identity() -> None:
    run = RecordingRunner(_docker_state(listed=f"{CID}\n{OTHER_CID}"))
    with pytest.raises(UnsafeTargetError) as info:
        provision(run, PROJECT, PORT, "pw")
    notes = "\n".join(getattr(info.value, "__notes__", []))
    assert CID[:12] in notes
    assert OTHER_CID[:12] in notes


def test_cleanup_failure_does_not_mask_provisioning_error() -> None:
    error = RuntimeError("compose up timed out")
    run = FailingRunner(
        _docker_state(),
        {" up -d --wait db": error, f"-p {PROJECT} down": RuntimeError("daemon gone")},
    )
    with pytest.raises(RuntimeError) as info:
        provision(run, PROJECT, PORT, "pw")
    assert info.value is error
    notes = "\n".join(getattr(error, "__notes__", []))
    assert "cleanup failed" in notes
    assert PROJECT in notes


def test_provision_captures_full_container_id() -> None:
    run = RecordingRunner(_docker_state())
    target = provision(run, PROJECT, PORT, "pw")
    assert target.container_id == CID


UNSAFE_STATES: dict[str, dict[str, str]] = {
    "replaced": {"listed": OTHER_CID},
    "missing": {"listed": ""},
    "duplicated": {"listed": f"{CID}\n{OTHER_CID}"},
    "foreign-project": {"project": "retailagent-dev"},
    "foreign-service": {"service": "api"},
}
UNSAFE_RUNNING_STATES: dict[str, dict[str, str]] = {
    **UNSAFE_STATES,
    "public-port": {"mapped": f"0.0.0.0:{PORT}"},
    "other-port": {"mapped": f"{LOOPBACK}:55432"},
}


@pytest.mark.parametrize(
    "state", UNSAFE_RUNNING_STATES.values(), ids=list(UNSAFE_RUNNING_STATES)
)
def test_stop_refuses_unverified_target(state: dict[str, str]) -> None:
    run = RecordingRunner(_docker_state(**state))
    with pytest.raises(UnsafeTargetError):
        stop_db(run, _target())
    assert not run.mutated()


@pytest.mark.parametrize("state", UNSAFE_STATES.values(), ids=list(UNSAFE_STATES))
def test_start_refuses_unverified_target(state: dict[str, str]) -> None:
    run = RecordingRunner(_docker_state(**{"mapped": "", **state}))
    with pytest.raises(UnsafeTargetError):
        start_db(run, _target())
    assert not run.mutated()


@pytest.mark.parametrize("state", UNSAFE_STATES.values(), ids=list(UNSAFE_STATES))
def test_teardown_refuses_unverified_target(state: dict[str, str]) -> None:
    run = RecordingRunner(_docker_state(**state))
    with pytest.raises(UnsafeTargetError):
        teardown(run, _target())
    assert not run.mutated()


@pytest.mark.parametrize(
    "state", UNSAFE_RUNNING_STATES.values(), ids=list(UNSAFE_RUNNING_STATES)
)
def test_migration_refuses_unverified_target(
    state: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic_calls: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: alembic_calls.append(a))
    run = RecordingRunner(_docker_state(**state))
    with pytest.raises(UnsafeTargetError):
        migrate(run, _target(), "upgrade", "head")
    assert alembic_calls == []


def test_verified_target_is_stopped_and_restarted_by_captured_id() -> None:
    target = _target()
    stop_run = RecordingRunner(_docker_state())
    stop_db(stop_run, target)
    assert stop_run.calls[-1] == ["docker", "stop", CID]

    start_run = RecordingRunner(_docker_state())
    start_db(start_run, target)
    assert ["docker", "start", CID] in start_run.calls
    assert not any("up" in cmd for cmd in start_run.calls)


def test_teardown_of_verified_target_keeps_orphans_and_volume() -> None:
    run = RecordingRunner(_docker_state())
    teardown(run, _target())
    assert run.calls[-1] == _compose(PROJECT, "down")


def test_target_repr_hides_password() -> None:
    target = OwnedTarget(project=PROJECT, port=1, password="s3cret", container_id=CID)
    assert "s3cret" not in repr(target)
    assert "s3cret" not in repr(target.url)


# --- Real PostgreSQL (integration marker) ------------------------------------


@pytest.fixture(scope="module")
def target() -> Iterator[OwnedTarget]:
    project = f"{PROJECT_PREFIX}{secrets.token_hex(4)}"
    owned = provision(
        _docker, project, _free_loopback_port(), secrets.token_urlsafe(24)
    )
    print(
        f"\n[it] project={owned.project} port={owned.port} "
        f"container={owned.container_id[:12]} volume={owned.volume}"
    )
    try:
        yield owned
    finally:
        teardown(_docker, owned)
        print(f"[it] removed containers/network; kept volume {owned.volume}")


@pytest.fixture(scope="module")
def migrated(target: OwnedTarget) -> OwnedTarget:
    first = migrate(_docker, target, "upgrade", "head")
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
    repeat = migrate(_docker, migrated, "upgrade", "head")
    assert repeat.returncode == 0, repeat.stderr
    current = migrate(_docker, migrated, "current")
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
