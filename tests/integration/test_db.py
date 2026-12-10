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
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import URL, Connection, create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from retailagent.api.app import create_app
from retailagent.domain.transfer_execution import (
    ExecutionOutcomeUnknownError,
    ExecutionRequest,
    ExecutionRetryExhaustedError,
    ExecutionScopeError,
    ExecutionTimeoutError,
    IdempotencyConflictError,
    InvalidExecutionRequestError,
    StaleProposalError,
    StorageBoundError,
    TransferExecutionError,
    TransferReceipt,
    payload_digest,
)
from retailagent.domain.transfer_planner import PlanningOutcome, TransferProposal
from retailagent.fixtures.synthetic import SyntheticDataset, checksum, generate
from retailagent.infrastructure.db import DATABASE_URL_ENV
from retailagent.infrastructure.db import create_engine as create_async_engine_for
from retailagent.infrastructure.db.erp_simulator import (
    execute_transfer,
    get_receipt,
    plan_from_database,
)
from retailagent.infrastructure.db.read_tools import PostgresReadBackend
from retailagent.models.contract import ToolCall
from retailagent.security.authorization import Grant, Permission
from retailagent.security.identity import Identity
from retailagent.tools.catalog import build_registry
from retailagent.tools.dispatch import (
    ToolError,
    ToolErrorCode,
    ToolResult,
    dispatch_tool_call,
)
from retailagent.tools.schemas import (
    GetPositionsInput,
    GetVelocityInput,
    SimulateTransferInput,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "compose.yaml"
PROJECT_PREFIX = "retailagent-it-"
DB_USER = "retailagent_owner"
DB_NAME = "retailagent"
LOOPBACK = "127.0.0.1"
HEAD_REVISION = "0003_policy_documents"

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
    assert f"{HEAD_REVISION} (head)" in current.stdout
    assert _revision(migrated) == [HEAD_REVISION]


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
    assert _revision(migrated) == [HEAD_REVISION]


# --- M2-03 simulated ERP on real PostgreSQL (integration marker) -------------
#
# Every test reseeds the same disposable, verified-owned database in one
# SERIALIZABLE transaction. Concurrency tests use separate connections from a
# fresh async engine per task and asyncio events as barriers; committed state
# is always read back through a separate synchronous connection.

ERP_DEPENDENT_TABLES = (
    "erp_transfer_receipt_line, erp_transfer_receipt, erp_route, erp_current_policy, "
    "erp_policy_region_pair, erp_transfer_policy, erp_daily_sales, erp_inventory"
)
ERP_TABLES = f"{ERP_DEPENDENT_TABLES}, erp_location"
ERP_AS_OF = date(2026, 3, 15)
ERP_T0 = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
ERP_T1 = ERP_T0 + timedelta(hours=1)
ERP_SKU = "sku-001"
ISSUER = "https://issuer.test.invalid/"
FULL_SCOPE = frozenset({"store-r", "store-a", "store-b"})


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def _sync_engine(target: OwnedTarget) -> Any:
    return create_engine(target.url, isolation_level="SERIALIZABLE")


def _clear_erp(conn: Connection) -> None:
    conn.execute(text(f"TRUNCATE {ERP_DEPENDENT_TABLES} RESTART IDENTITY"))
    conn.execute(
        text(
            "DELETE FROM erp_location AS location WHERE NOT EXISTS"
            " (SELECT 1 FROM policy_version_scope AS scope"
            " WHERE scope.location_id = location.location_id)"
        )
    )


def _seed(target: OwnedTarget, **overrides: Any) -> None:
    """Golden fixture: receiver risk 30; donor A surplus 20 (cost 100), donor B
    surplus 30 (cost 150); policy v3 coverage 8 days; all TRY."""
    routes = overrides.get(
        "routes",
        [
            ("store-a", 1000, 100, 2),
            ("store-b", 1000, 150, 2),
            ("store-c", 1000, 50, 2),
        ],
    )
    inventory = overrides.get(
        "inventory",
        {
            "store-r": (40, 0, 1),
            "store-a": (100, 0, 11),
            "store-b": (90, 0, 12),
            "store-c": (500, 0, 13),
        },
    )
    totals = {"store-r": 140, "store-a": 140, "store-b": 105, "store-c": 0}
    window = [ERP_AS_OF - timedelta(days=d) for d in range(14, 0, -1)]
    engine = _sync_engine(target)
    try:
        with engine.begin() as conn:
            _clear_erp(conn)
            conn.execute(
                text("INSERT INTO erp_location VALUES (:l, :r)"),
                [
                    {"l": "store-r", "r": "marmara"},
                    {"l": "store-a", "r": "marmara"},
                    {"l": "store-b", "r": "marmara"},
                    {"l": "store-c", "r": "ege"},
                ],
            )
            conn.execute(
                text("INSERT INTO erp_inventory VALUES (:l, :s, :o, :r, :v, :t)"),
                [
                    {"l": loc, "s": ERP_SKU, "o": o, "r": r, "v": v, "t": ERP_T0}
                    for loc, (o, r, v) in inventory.items()
                ],
            )
            rows = []
            for loc, total in totals.items():
                base, extra = divmod(total, 14)
                for i, day in enumerate(window):
                    rows.append(
                        {
                            "l": loc,
                            "s": ERP_SKU,
                            "d": day,
                            "u": base + (1 if i < extra else 0),
                        }
                    )
            conn.execute(
                text("INSERT INTO erp_daily_sales VALUES (:l, :s, :d, :u)"), rows
            )
            conn.execute(
                text(
                    "INSERT INTO erp_transfer_policy VALUES ('synthetic-transfer', 3, 0, 8, 'TRY')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO erp_current_policy (policy_id, version) "
                    "VALUES ('synthetic-transfer', 3)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO erp_route VALUES (:d, 'store-r', :s, :c, :u, 'TRY', :lead)"
                ),
                [
                    {"d": d, "s": ERP_SKU, "c": c, "u": u, "lead": lead}
                    for d, c, u, lead in routes
                ],
            )
    finally:
        engine.dispose()


def _sql(target: OwnedTarget, statement: str, **params: Any) -> list[Any]:
    engine = _sync_engine(target)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(statement), params)
            return list(result) if result.returns_rows else []
    finally:
        engine.dispose()


def _state(target: OwnedTarget) -> dict[str, Any]:
    """Committed state through an independent connection."""
    inventory = {
        row[0]: (row[1], row[2], row[3])
        for row in _sql(
            target,
            "SELECT location_id, on_hand, reserved, version "
            "FROM erp_inventory ORDER BY location_id",
        )
    }
    capacity = {
        row[0]: row[1]
        for row in _sql(
            target,
            "SELECT donor_location_id, capacity_remaining_units "
            "FROM erp_route ORDER BY donor_location_id",
        )
    }
    receipts = _sql(target, "SELECT count(*) FROM erp_transfer_receipt")[0][0]
    in_transit = _sql(
        target, "SELECT coalesce(sum(quantity), 0) FROM erp_transfer_receipt_line"
    )[0][0]
    on_hand = sum(v[0] for v in inventory.values())
    return {
        "inventory": inventory,
        "capacity": capacity,
        "receipts": receipts,
        "in_transit": in_transit,
        "conserved": on_hand + in_transit,
    }


def _engine(target: OwnedTarget) -> Any:
    return create_async_engine_for(target.url)


async def _plan(
    target: OwnedTarget, scope: frozenset[str] = FULL_SCOPE
) -> TransferProposal:
    engine = _engine(target)
    try:
        return await plan_from_database(
            engine,
            receiver_location_id="store-r",
            sku_id=ERP_SKU,
            as_of_business_date=ERP_AS_OF,
            authorized_location_ids=scope,
        )
    finally:
        await engine.dispose()


def _request(
    proposal: TransferProposal,
    key: str = "transfer-0001",
    *,
    subject: str = "planner-service",
    scope: frozenset[str] = FULL_SCOPE,
) -> ExecutionRequest:
    return ExecutionRequest(
        actor_issuer=ISSUER,
        actor_subject=subject,
        action_key=key,
        authorized_location_ids=scope,
        proposal=proposal,
        observed_at=ERP_T1,
    )


async def _execute(
    target: OwnedTarget, request: ExecutionRequest, **kw: Any
) -> TransferReceipt:
    engine = _engine(target)
    try:
        return await execute_transfer(engine, request, **kw)
    finally:
        await engine.dispose()


async def _lookup(
    target: OwnedTarget,
    key: str,
    subject: str = "planner-service",
    scope: frozenset[str] = FULL_SCOPE,
) -> TransferReceipt | None:
    engine = _engine(target)
    try:
        return await get_receipt(
            engine,
            actor_issuer=ISSUER,
            actor_subject=subject,
            action_key=key,
            authorized_location_ids=scope,
        )
    finally:
        await engine.dispose()


@pytest.mark.integration
def test_erp_downgrade_and_upgrade_are_reversible(migrated: OwnedTarget) -> None:
    down = migrate(_docker, migrated, "downgrade", "0001_baseline")
    assert down.returncode == 0, down.stderr
    assert _revision(migrated) == ["0001_baseline"]
    tables = _sql(
        migrated, "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'erp_%'"
    )
    assert tables[0][0] == 0
    up = migrate(_docker, migrated, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    again = migrate(_docker, migrated, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    assert _revision(migrated) == [HEAD_REVISION]
    tables = _sql(
        migrated, "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'erp_%'"
    )
    assert tables[0][0] == 9


@pytest.mark.integration
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE erp_inventory SET reserved = on_hand + 1 WHERE location_id = 'store-a'",
        "UPDATE erp_inventory SET on_hand = -1 WHERE location_id = 'store-c'",
        "UPDATE erp_route SET capacity_remaining_units = -1 WHERE donor_location_id = 'store-a'",
        "INSERT INTO erp_route VALUES ('store-r', 'store-r', 'sku-001', 1, 1, 'TRY', 1)",
        "UPDATE erp_route SET currency = 'try'",
        "INSERT INTO erp_location VALUES ('', 'x')",
        "INSERT INTO erp_location VALUES (repeat('x', 65), 'x')",
        "INSERT INTO erp_daily_sales VALUES ('store-a', 'sku-001', '2026-03-01', 1)",
        "INSERT INTO erp_policy_region_pair VALUES ('synthetic-transfer', 3, 'ege', 'ege')",
        "INSERT INTO erp_current_policy (policy_id, version) VALUES ('synthetic-transfer', 3)",
        "INSERT INTO erp_inventory VALUES ('store-z', 'sku-001', 1, 0, 0, now())",
    ],
    ids=[
        "reserved>on_hand",
        "negative",
        "capacity",
        "self-route",
        "currency",
        "empty-id",
        "long-id",
        "duplicate-sales-day",
        "same-region-pair",
        "second-current-policy",
        "unknown-location",
    ],
)
def test_erp_constraints_reject_invalid_rows(
    migrated: OwnedTarget, statement: str
) -> None:
    _seed(migrated)
    with pytest.raises(IntegrityError):
        _sql(migrated, statement)


@pytest.mark.integration
def test_erp_receipt_constraints(migrated: OwnedTarget) -> None:
    _seed(migrated)
    receipt = _run(_execute(migrated, _request(_run(_plan(migrated)))))
    bad = [
        "INSERT INTO erp_transfer_receipt_line VALUES (:r, 'store-c', 0, 0, 1, 0, 0)",
        "INSERT INTO erp_transfer_receipt_line VALUES (:r, 'store-a', 0, 1, 1, 1, 0)",
        "UPDATE erp_transfer_receipt SET payload_digest = 'XYZ' WHERE receipt_id = :r",
        "UPDATE erp_transfer_receipt SET status = 'received' WHERE receipt_id = :r",
        "INSERT INTO erp_transfer_receipt (actor_issuer, actor_subject, operation, action_key,"
        " payload_version, payload_digest, receiver_location_id, sku_id, as_of_business_date,"
        " policy_id, policy_version, receiver_snapshot_version, currency, total_units,"
        " total_cost_minor, committed_at, status) SELECT actor_issuer, actor_subject,"
        " operation, action_key, payload_version, payload_digest, receiver_location_id,"
        " sku_id, as_of_business_date, policy_id, policy_version, receiver_snapshot_version,"
        " currency, total_units, total_cost_minor, committed_at, status"
        " FROM erp_transfer_receipt WHERE receipt_id = :r",
    ]
    for statement in bad:
        with pytest.raises(IntegrityError):
            _sql(migrated, statement, r=receipt.receipt_id)


@pytest.mark.integration
def test_erp_golden_execution_is_atomic_and_conserves_units(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    before = _state(migrated)
    proposal = _run(_plan(migrated))
    assert [(ln.donor_location_id, ln.quantity) for ln in proposal.lines] == [
        ("store-a", 20),
        ("store-b", 10),
    ]
    assert proposal.total_cost_minor == 3500
    receipt = _run(_execute(migrated, _request(proposal)))
    after = _state(migrated)
    print(f"\n[it] erp before={before}\n[it] erp after={after}")
    assert after["inventory"]["store-a"] == (80, 0, 12)
    assert after["inventory"]["store-b"] == (80, 0, 13)
    assert after["inventory"]["store-r"] == before["inventory"]["store-r"]
    assert after["inventory"]["store-c"] == before["inventory"]["store-c"]
    assert after["capacity"] == {"store-a": 980, "store-b": 990, "store-c": 1000}
    assert (after["receipts"], after["in_transit"]) == (1, 30)
    assert after["conserved"] == before["conserved"]
    observed = _sql(
        migrated,
        "SELECT DISTINCT observed_at FROM erp_inventory "
        "WHERE location_id IN ('store-a', 'store-b')",
    )
    assert [row[0] for row in observed] == [ERP_T1]
    assert receipt.total_units == 30 and receipt.total_cost_minor == 3500
    assert receipt.status == "in_transit" and receipt.committed_at == ERP_T1
    assert receipt.payload_digest == payload_digest(proposal)
    assert [
        (ln.donor_location_id, ln.quantity, ln.donor_snapshot_version)
        for ln in receipt.lines
    ] == [("store-a", 20, 11), ("store-b", 10, 12)]
    assert _run(_lookup(migrated, "transfer-0001")) == receipt


@pytest.mark.integration
def test_erp_partial_proposal_executes(migrated: OwnedTarget) -> None:
    _seed(migrated, routes=[("store-a", 1000, 100, 2), ("store-b", 5, 150, 2)])
    proposal = _run(_plan(migrated))
    assert proposal.outcome is PlanningOutcome.PARTIAL_ALLOCATION
    receipt = _run(_execute(migrated, _request(proposal)))
    assert receipt.total_units == 25
    assert _state(migrated)["capacity"]["store-b"] == 0


@pytest.mark.integration
def test_erp_non_actionable_plans_are_rejected(migrated: OwnedTarget) -> None:
    _seed(
        migrated,
        inventory={
            "store-r": (70, 0, 1),
            "store-a": (100, 0, 11),
            "store-b": (90, 0, 12),
            "store-c": (1, 0, 1),
        },
    )
    proposal = _run(_plan(migrated))
    assert proposal.outcome is PlanningOutcome.NO_NEED
    with pytest.raises(InvalidExecutionRequestError):
        _run(_execute(migrated, _request(proposal)))
    _sql(
        migrated,
        "DELETE FROM erp_daily_sales WHERE location_id = 'store-r' "
        "AND business_date = '2026-03-01'",
    )
    assert _run(_plan(migrated)).outcome is PlanningOutcome.INSUFFICIENT_HISTORY
    assert _state(migrated)["receipts"] == 0


def _tamper_line(
    proposal: TransferProposal, index: int, **changes: Any
) -> TransferProposal:
    lines = list(proposal.lines)
    lines[index] = replace(lines[index], **changes)
    return replace(proposal, lines=tuple(lines))


@pytest.mark.integration
@pytest.mark.parametrize(
    "tamper",
    [
        # Consistent arithmetic, but not the authoritative plan.
        lambda p: replace(
            _tamper_line(
                _tamper_line(p, 0, quantity=19, line_cost_minor=1900),
                1,
                quantity=11,
                line_cost_minor=1650,
            ),
            total_cost_minor=3550,
        ),
        lambda p: _tamper_line(p, 0, donor_snapshot_version=10),
        lambda p: replace(p, receiver_snapshot_version=0),
        lambda p: replace(p, policy_version=2),
        lambda p: _tamper_line(p, 0, lead_days=1),
        lambda p: _tamper_line(p, 0, donor_floor_units=79, donor_transferable_units=21),
        lambda p: _tamper_line(p, 0, route_capacity_units=999),
        lambda p: replace(
            _tamper_line(p, 0, unit_cost_minor=90, line_cost_minor=1800),
            total_cost_minor=3300,
        ),
    ],
    ids=[
        "quantities",
        "donor-version",
        "receiver-version",
        "policy-version",
        "lead",
        "floor",
        "capacity",
        "cost",
    ],
)
def test_erp_altered_proposal_is_rejected_without_mutation(
    migrated: OwnedTarget, tamper: Callable[[TransferProposal], TransferProposal]
) -> None:
    _seed(migrated)
    before = _state(migrated)
    with pytest.raises(StaleProposalError):
        _run(_execute(migrated, _request(tamper(_run(_plan(migrated))))))
    assert _state(migrated) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE erp_inventory SET version = version + 1 WHERE location_id = 'store-a'",
        "UPDATE erp_inventory SET on_hand = on_hand + 1, version = version + 1 "
        "WHERE location_id = 'store-r'",
        "UPDATE erp_daily_sales SET units = units + 1 WHERE location_id = 'store-b' "
        "AND business_date = '2026-03-10'",
        "UPDATE erp_route SET unit_cost_minor = 101 WHERE donor_location_id = 'store-a'",
        "UPDATE erp_route SET capacity_remaining_units = 999 WHERE donor_location_id = 'store-a'",
        "INSERT INTO erp_transfer_policy VALUES ('synthetic-transfer', 4, 0, 8, 'TRY'); "
        "UPDATE erp_current_policy SET version = 4",
        "UPDATE erp_location SET region = 'ege' WHERE location_id = 'store-b'",
    ],
    ids=[
        "donor-version",
        "receiver",
        "sales",
        "route-cost",
        "route-capacity",
        "policy",
        "region",
    ],
)
def test_erp_stale_proposal_is_rejected_without_mutation(
    migrated: OwnedTarget, change: str
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    _sql(migrated, change)
    before = _state(migrated)
    with pytest.raises(StaleProposalError):
        _run(_execute(migrated, _request(proposal)))
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_scope_is_enforced_before_reading(migrated: OwnedTarget) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    for scope in (frozenset({"store-a", "store-b"}), frozenset({"store-r", "store-a"})):
        with pytest.raises(ExecutionScopeError):
            _run(_execute(migrated, _request(proposal, scope=scope)))
    assert _state(migrated)["receipts"] == 0
    # A wider scope that does not change the authoritative plan is accepted.
    receipt = _run(
        _execute(migrated, _request(proposal, scope=FULL_SCOPE | {"store-c"}))
    )
    assert receipt.total_units == proposal.total_units


@pytest.mark.integration
def test_erp_cross_region_donor_needs_explicit_policy(migrated: OwnedTarget) -> None:
    _seed(migrated)
    wide = FULL_SCOPE | {"store-c"}
    denied = _run(_plan(migrated, wide))
    assert "store-c" not in [ln.donor_location_id for ln in denied.lines]
    _sql(
        migrated,
        "INSERT INTO erp_policy_region_pair VALUES "
        "('synthetic-transfer', 3, 'ege', 'marmara')",
    )
    allowed = _run(_plan(migrated, wide))
    assert [(ln.donor_location_id, ln.quantity) for ln in allowed.lines] == [
        ("store-c", 30)
    ]
    receipt = _run(_execute(migrated, _request(allowed, scope=wide)))
    assert receipt.lines[0].donor_location_id == "store-c"


@pytest.mark.integration
def test_erp_outstanding_inbound_limits_a_second_proposal(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    _run(_execute(migrated, _request(_run(_plan(migrated)))))
    replan = _run(_plan(migrated))  # gross planner: still risk 30, B has 20 left
    assert replan.initial_risk_units == 30 and replan.total_units == 20
    before = _state(migrated)
    with pytest.raises(StaleProposalError):
        _run(_execute(migrated, _request(replan, "transfer-0002")))
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_storage_bounds_reject_overflow_without_mutation(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated, routes=[("store-a", 1000, 2**62, 2)])
    proposal = _run(_plan(migrated, frozenset({"store-r", "store-a"})))
    assert proposal.total_cost_minor > 2**63 - 1  # exact in Python, too big to store
    with pytest.raises(InvalidExecutionRequestError):
        _run(
            _execute(
                migrated, _request(proposal, scope=frozenset({"store-r", "store-a"}))
            )
        )
    _seed(
        migrated,
        inventory={
            "store-r": (40, 0, 1),
            "store-a": (100, 0, 2**63 - 1),
            "store-b": (90, 0, 12),
            "store-c": (1, 0, 1),
        },
    )
    before = _state(migrated)
    with pytest.raises(StorageBoundError):
        _run(_execute(migrated, _request(_run(_plan(migrated)))))
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_idempotent_replay_and_conflicts(migrated: OwnedTarget) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    first = _run(_execute(migrated, _request(proposal)))
    after_first = _state(migrated)
    # Replay after commit succeeds even though donor versions moved on.
    assert _run(_execute(migrated, _request(proposal))) == first
    assert _state(migrated) == after_first
    changed = _tamper_line(proposal, 0, donor_snapshot_version=99)
    with pytest.raises(IdempotencyConflictError):
        _run(_execute(migrated, _request(changed)))
    # Same key, another actor: independent namespace; the stale plan cannot apply.
    with pytest.raises(StaleProposalError):
        _run(_execute(migrated, _request(proposal, subject="other-service")))
    assert _run(_lookup(migrated, "transfer-0001", subject="other-service")) is None
    # Lookup is scoped: a caller without every involved location sees nothing.
    assert (
        _run(
            _lookup(migrated, "transfer-0001", scope=frozenset({"store-r", "store-a"}))
        )
        is None
    )
    assert _state(migrated) == after_first


@pytest.mark.integration
def test_erp_failure_mid_transaction_rolls_everything_back(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def fail(stage: str, attempt: int, conn: Any) -> None:
        if stage == "after_first_donor_update":
            raise RuntimeError("injected failure")

    with pytest.raises(RuntimeError, match="injected"):
        _run(_execute(migrated, _request(proposal), hook=fail))
    assert _state(migrated) == before
    assert _run(_lookup(migrated, "transfer-0001")) is None
    assert _run(_execute(migrated, _request(proposal))).total_units == 30


@pytest.mark.integration
def test_erp_lost_response_is_recovered_by_lookup_and_replay(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    _run(_execute(migrated, _request(proposal)))  # response "lost"
    after = _state(migrated)
    found = _run(_lookup(migrated, "transfer-0001"))  # fresh engine
    assert found is not None
    assert _run(_execute(migrated, _request(proposal))) == found
    assert _state(migrated) == after


@pytest.mark.integration
def test_erp_connection_loss_during_commit_is_unknown_outcome(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def kill(stage: str, attempt: int, conn: Any) -> None:
        if stage == "before_commit":
            pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            _sql(migrated, "SELECT pg_terminate_backend(:pid)", pid=pid)

    with pytest.raises(ExecutionOutcomeUnknownError):
        _run(_execute(migrated, _request(proposal), hook=kill))
    # Here the server rolled back; lookup decides, then an explicit retry applies.
    assert _run(_lookup(migrated, "transfer-0001")) is None
    assert _state(migrated) == before
    assert _run(_execute(migrated, _request(proposal))).total_units == 30


def _serialization_error(sqlstate: str) -> DBAPIError:
    class FakeDriverError(Exception):
        pass

    orig = FakeDriverError("synthetic")
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return DBAPIError("synthetic", None, orig)


@pytest.mark.integration
@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
def test_erp_retries_serialization_failures_boundedly(
    migrated: OwnedTarget, sqlstate: str
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    stages: list[tuple[str, int]] = []

    async def once(stage: str, attempt: int, conn: Any) -> None:
        stages.append((stage, attempt))
        if stage == "after_first_donor_update" and attempt == 1:
            raise _serialization_error(sqlstate)

    receipt = _run(_execute(migrated, _request(proposal), hook=once))
    assert (f"retry:{sqlstate}", 1) in stages
    assert receipt.total_units == 30
    assert _state(migrated)["receipts"] == 1

    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)
    attempts: list[int] = []

    async def always(stage: str, attempt: int, conn: Any) -> None:
        if stage == "after_first_donor_update":
            attempts.append(attempt)
            raise _serialization_error(sqlstate)

    with pytest.raises(ExecutionRetryExhaustedError):
        _run(_execute(migrated, _request(proposal), hook=always, max_attempts=3))
    assert attempts == [1, 2, 3]
    assert _state(migrated) == before


async def _race(
    target: OwnedTarget, first: ExecutionRequest, second: ExecutionRequest
) -> tuple[list[object], list[tuple[str, str, int]]]:
    """Run two executions on separate engines with overlapping transactions:
    the first pauses before COMMIT until the second has finished its reads."""
    first_waiting, second_read = asyncio.Event(), asyncio.Event()
    trace: list[tuple[str, str, int]] = []

    def hook_for(name: str) -> Callable[[str, int, Any], Awaitable[None]]:
        async def hook(stage: str, attempt: int, conn: Any) -> None:
            trace.append((name, stage, attempt))
            if name == "first" and stage == "before_commit" and attempt == 1:
                first_waiting.set()
                await asyncio.wait_for(second_read.wait(), timeout=20)
            if name == "second" and stage == "after_validation" and attempt == 1:
                second_read.set()

        return hook

    async def run(name: str, request: ExecutionRequest) -> object:
        if name == "second":
            await asyncio.wait_for(first_waiting.wait(), timeout=20)
        engine = _engine(target)
        try:
            return await execute_transfer(engine, request, hook=hook_for(name))
        except TransferExecutionError as exc:
            return exc
        finally:
            await engine.dispose()

    results = await asyncio.wait_for(
        asyncio.gather(run("first", first), run("second", second)), timeout=60
    )
    return list(results), trace


def _overlapped(trace: list[tuple[str, str, int]]) -> bool:
    order = [(n, s, a) for n, s, a in trace]
    second_read = order.index(("second", "after_validation", 1))
    first_commit_wait = order.index(("first", "before_commit", 1))
    return first_commit_wait < second_read


@pytest.mark.integration
def test_erp_concurrent_same_key_same_payload_commits_once(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    results, trace = _run(_race(migrated, _request(proposal), _request(proposal)))
    print(f"\n[it] race same-key trace={trace}")
    assert _overlapped(trace)
    assert all(isinstance(r, TransferReceipt) for r in results)
    assert results[0] == results[1]
    assert any(s.startswith("retry:") for n, s, a in trace if n == "second")
    assert _state(migrated)["receipts"] == 1 and _state(migrated)["in_transit"] == 30


@pytest.mark.integration
def test_erp_concurrent_same_key_different_payload_conflicts(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    _sql(
        migrated,
        "INSERT INTO erp_policy_region_pair VALUES "
        "('synthetic-transfer', 3, 'ege', 'marmara')",
    )
    full = _run(_plan(migrated))
    # Since issue #22 (F-M203-03) a caller whose scope does not cover the
    # existing receipt gets a generic scope denial, not a conflict. The second
    # caller therefore has a wider scope that covers the first receipt, and a
    # different authoritative plan (cross-region donor store-c).
    wide = FULL_SCOPE | {"store-c"}
    other = _run(_plan(migrated, wide))
    assert payload_digest(other) != payload_digest(full)
    results, trace = _run(_race(migrated, _request(full), _request(other, scope=wide)))
    assert _overlapped(trace)
    assert isinstance(results[0], TransferReceipt)
    assert isinstance(results[1], IdempotencyConflictError)
    assert _state(migrated)["receipts"] == 1


@pytest.mark.integration
def test_erp_competing_keys_on_the_same_donor_and_route(migrated: OwnedTarget) -> None:
    _seed(migrated)
    full = _run(_plan(migrated))
    narrow_scope = frozenset({"store-r", "store-a"})
    partial = _run(_plan(migrated, narrow_scope))
    before = _state(migrated)
    results, trace = _run(
        _race(
            migrated,
            _request(full, "k-1"),
            _request(partial, "k-2", scope=narrow_scope),
        )
    )
    print(f"\n[it] race same-donor trace={trace}")
    assert _overlapped(trace)
    assert isinstance(results[0], TransferReceipt)
    assert isinstance(results[1], StaleProposalError)
    after = _state(migrated)
    assert (after["receipts"], after["in_transit"]) == (1, 30)
    assert after["conserved"] == before["conserved"]
    assert after["capacity"]["store-a"] == 980


@pytest.mark.integration
def test_erp_competing_keys_same_receiver_different_donors(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    scope_a, scope_b = (
        frozenset({"store-r", "store-a"}),
        frozenset({"store-r", "store-b"}),
    )
    only_a, only_b = _run(_plan(migrated, scope_a)), _run(_plan(migrated, scope_b))
    assert (only_a.total_units, only_b.total_units) == (20, 30)
    results, trace = _run(
        _race(
            migrated,
            _request(only_a, "k-a", scope=scope_a),
            _request(only_b, "k-b", scope=scope_b),
        )
    )
    print(f"\n[it] race same-receiver trace={trace}")
    assert _overlapped(trace)
    assert sum(isinstance(r, TransferReceipt) for r in results) == 1
    assert sum(isinstance(r, StaleProposalError) for r in results) == 1
    after = _state(migrated)
    assert after["receipts"] == 1
    assert after["in_transit"] in (20, 30)  # never 50: no overfill of the receiver


# --- M2-03 remediation (issue #22) -------------------------------------------
# Failures below are injected in-process (patched AsyncConnection.commit, engine
# events, hooks); they simulate interruption and are not real network faults,
# except where pg_terminate_backend is used.


async def _with_engine[T](
    target: OwnedTarget, body: Callable[[Any], Awaitable[T]]
) -> T:
    engine = _engine(target)
    try:
        return await body(engine)
    finally:
        await engine.dispose()


def _patch_commit(
    monkeypatch: pytest.MonkeyPatch, wrapper: Callable[[Any, Any], Awaitable[None]]
) -> None:
    """Replace AsyncConnection.commit; ``wrapper(real_commit, conn)``."""
    from sqlalchemy.ext.asyncio import AsyncConnection

    real = AsyncConnection.commit

    async def patched(self: Any) -> None:
        await wrapper(lambda: real(self), self)

    monkeypatch.setattr(AsyncConnection, "commit", patched)


@pytest.mark.integration
def test_erp_setup_failure_after_checkout_returns_the_connection(
    migrated: OwnedTarget,
) -> None:
    from sqlalchemy import event

    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def body(engine: Any) -> tuple[int, int]:
        def fail_begin(conn: Any) -> None:
            raise RuntimeError("injected setup failure")

        event.listen(engine.sync_engine, "begin", fail_begin)
        with pytest.raises(RuntimeError, match="injected setup failure"):
            await execute_transfer(engine, _request(proposal))
        leaked = engine.sync_engine.pool.checkedout()
        event.remove(engine.sync_engine, "begin", fail_begin)
        receipt = await execute_transfer(engine, _request(proposal))  # pool reuse
        return leaked, receipt.total_units

    leaked, units = _run(_with_engine(migrated, body))
    assert leaked == 0
    assert units == 30
    assert _state(migrated)["receipts"] == 1
    assert before["receipts"] == 0


@pytest.mark.integration
def test_erp_external_cancellation_before_commit_rolls_back(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def body(engine: Any) -> int:
        async def cancel(stage: str, attempt: int, conn: Any) -> None:
            if stage == "before_commit":
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
                await asyncio.sleep(0)

        with pytest.raises(asyncio.CancelledError):
            await execute_transfer(engine, _request(proposal), hook=cancel)
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()  # the test itself consumed the cancellation
        return int(engine.sync_engine.pool.checkedout())

    assert _run(_with_engine(migrated, body)) == 0
    assert _state(migrated) == before
    assert _run(_lookup(migrated, "transfer-0001")) is None


@pytest.mark.integration
def test_erp_external_cancellation_during_commit_is_propagated_and_reconciled(
    migrated: OwnedTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    """COMMIT completes on the server, then the caller's task is cancelled
    before the result is observed: cancellation propagates, the connection is
    not leaked, nothing is retried, and the caller reconciles by key."""
    _seed(migrated)
    proposal = _run(_plan(migrated))

    async def commit_then_cancel(real: Any, conn: Any) -> None:
        await real()
        raise asyncio.CancelledError

    async def body(engine: Any) -> int:
        _patch_commit(monkeypatch, commit_then_cancel)
        with pytest.raises(asyncio.CancelledError):
            await execute_transfer(engine, _request(proposal))
        monkeypatch.undo()
        return int(engine.sync_engine.pool.checkedout())

    assert _run(_with_engine(migrated, body)) == 0
    after = _state(migrated)
    assert after["receipts"] == 1 and after["in_transit"] == 30
    found = _run(_lookup(migrated, "transfer-0001"))
    assert found is not None
    assert _run(_execute(migrated, _request(proposal))) == found  # replay
    assert _state(migrated) == after


@pytest.mark.integration
def test_erp_non_dbapi_commit_interruption_is_unknown_outcome(
    migrated: OwnedTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def broken(real: Any, conn: Any) -> None:
        raise RuntimeError("injected interruption while awaiting COMMIT")

    async def body(engine: Any) -> tuple[int, int]:
        _patch_commit(monkeypatch, broken)
        with pytest.raises(ExecutionOutcomeUnknownError):
            await execute_transfer(engine, _request(proposal))
        leaked = engine.sync_engine.pool.checkedout()
        monkeypatch.undo()
        # Explicit reconciliation: lookup first, then a deliberate retry.
        assert (
            await get_receipt(
                engine,
                actor_issuer=ISSUER,
                actor_subject="planner-service",
                action_key="transfer-0001",
                authorized_location_ids=FULL_SCOPE,
            )
            is None
        )
        receipt = await execute_transfer(engine, _request(proposal))
        return leaked, receipt.total_units

    leaked, units = _run(_with_engine(migrated, body))
    assert leaked == 0
    assert units == 30
    assert before["receipts"] == 0 and _state(migrated)["receipts"] == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "overrides",
    [
        {"deadline_seconds": 0},
        {"deadline_seconds": -1.0},
        {"deadline_seconds": float("nan")},
        {"deadline_seconds": float("inf")},
        {"max_attempts": 0},
        {"max_attempts": True},
        {"max_attempts": 1000},
    ],
    ids=lambda o: f"{next(iter(o))}={next(iter(o.values()))}",
)
def test_erp_invalid_budget_is_rejected_before_any_work(
    migrated: OwnedTarget, overrides: dict[str, Any]
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)
    with pytest.raises(InvalidExecutionRequestError):
        _run(_execute(migrated, _request(proposal), **overrides))
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_deadline_bounds_a_single_long_attempt(migrated: OwnedTarget) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def slow(stage: str, attempt: int, conn: Any) -> None:
        if stage == "after_first_donor_update":
            await asyncio.sleep(3)

    async def body(engine: Any) -> tuple[float, int]:
        started = time.monotonic()
        with pytest.raises(ExecutionTimeoutError):
            await execute_transfer(
                engine, _request(proposal), hook=slow, deadline_seconds=0.5
            )
        return time.monotonic() - started, int(engine.sync_engine.pool.checkedout())

    elapsed, leaked = _run(_with_engine(migrated, body))
    print(f"[it] single long attempt: deadline 0.5s, elapsed {elapsed:.3f}s")
    assert elapsed < 2.0
    assert leaked == 0
    assert _state(migrated) == before
    assert _run(_lookup(migrated, "transfer-0001")) is None


@pytest.mark.integration
def test_erp_no_commit_after_the_budget_expired(migrated: OwnedTarget) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)

    async def overrun(stage: str, attempt: int, conn: Any) -> None:
        if stage == "before_commit":
            time.sleep(0.6)  # blocks the loop: the timer cannot fire first

    with pytest.raises(ExecutionTimeoutError):
        _run(_execute(migrated, _request(proposal), hook=overrun, deadline_seconds=0.5))
    assert _state(migrated) == before
    assert _run(_lookup(migrated, "transfer-0001")) is None


@pytest.mark.integration
def test_erp_deadline_stops_retries_before_attempts_run_out(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)
    attempts: list[int] = []

    async def conflict(stage: str, attempt: int, conn: Any) -> None:
        if stage == "after_first_donor_update":
            attempts.append(attempt)
            await asyncio.sleep(0.4)
            raise _serialization_error("40001")

    started = time.monotonic()
    with pytest.raises(ExecutionTimeoutError):
        _run(
            _execute(
                migrated,
                _request(proposal),
                hook=conflict,
                max_attempts=10,
                deadline_seconds=1.0,
            )
        )
    elapsed = time.monotonic() - started
    print(f"[it] retry budget: attempts {attempts}, elapsed {elapsed:.3f}s")
    assert 1 < len(attempts) < 10
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_deadline_during_commit_is_unknown_not_rollback(
    migrated: OwnedTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))

    async def hang(real: Any, conn: Any) -> None:
        await asyncio.sleep(5)  # COMMIT "in flight" when the budget expires
        await real()

    async def body(engine: Any) -> tuple[float, int]:
        _patch_commit(monkeypatch, hang)
        started = time.monotonic()
        with pytest.raises(ExecutionOutcomeUnknownError):
            await execute_transfer(engine, _request(proposal), deadline_seconds=1.0)
        elapsed = time.monotonic() - started
        monkeypatch.undo()
        return elapsed, int(engine.sync_engine.pool.checkedout())

    elapsed, leaked = _run(_with_engine(migrated, body))
    print(f"[it] deadline during commit: elapsed {elapsed:.3f}s")
    assert elapsed < 3.0
    assert leaked == 0
    # Here COMMIT was never sent, so lookup finds nothing; the caller decides.
    assert _run(_lookup(migrated, "transfer-0001")) is None


@pytest.mark.integration
def test_erp_reduced_scope_cannot_probe_an_existing_key(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    reduced = frozenset({"store-r", "store-a"})
    changed = _run(_plan(migrated, reduced))  # valid, inside the reduced scope
    first = _run(_execute(migrated, _request(proposal)))
    after = _state(migrated)
    assert {ln.donor_location_id for ln in changed.lines} <= reduced
    # Changed payload fully inside the reduced scope: generic scope denial, not
    # an idempotency conflict that would reveal the key is taken.
    with pytest.raises(ExecutionScopeError) as denied:
        _run(_execute(migrated, _request(changed, scope=reduced)))
    with pytest.raises(ExecutionScopeError) as replay:
        _run(_execute(migrated, _request(proposal, scope=reduced)))
    assert str(denied.value) == str(replay.value)
    assert _run(_lookup(migrated, "transfer-0001", scope=reduced)) is None
    # Full scope: conflict and replay unchanged; the key stays reserved.
    with pytest.raises(IdempotencyConflictError):
        _run(_execute(migrated, _request(changed)))
    assert _run(_execute(migrated, _request(proposal))) == first
    assert _state(migrated) == after


@pytest.mark.integration
def test_erp_receipt_line_order_is_canonical_not_collation(
    migrated: OwnedTarget,
) -> None:
    # Equal cost; Python code-point order puts "Store-z" before "store-a",
    # linguistic collations usually put it after.
    _seed(migrated, routes=[("store-a", 1000, 100, 2), ("store-b", 1000, 150, 2)])
    _sql(migrated, "INSERT INTO erp_location VALUES ('Store-z', 'marmara')")
    _sql(
        migrated,
        "INSERT INTO erp_inventory SELECT 'Store-z', sku_id, on_hand, reserved,"
        " version, observed_at FROM erp_inventory WHERE location_id = 'store-b'",
    )
    _sql(
        migrated,
        "INSERT INTO erp_daily_sales SELECT 'Store-z', sku_id, business_date, units"
        " FROM erp_daily_sales WHERE location_id = 'store-b'",
    )
    _sql(
        migrated,
        "INSERT INTO erp_route VALUES ('Store-z', 'store-r', :s, 10, 100, 'TRY', 2)",
        s=ERP_SKU,
    )
    scope = FULL_SCOPE | {"Store-z"}
    proposal = _run(_plan(migrated, scope))
    assert [ln.donor_location_id for ln in proposal.lines] == ["Store-z", "store-a"]
    db_order = [
        r[0]
        for r in _sql(
            migrated,
            "SELECT unnest(ARRAY['Store-z', 'store-a']) AS d ORDER BY d",
        )
    ]
    print(f"[it] database text order: {db_order}")
    first = _run(_execute(migrated, _request(proposal, scope=scope)))
    found = _run(_lookup(migrated, "transfer-0001", scope=scope))
    replay = _run(_execute(migrated, _request(proposal, scope=scope)))
    assert [ln.donor_location_id for ln in first.lines] == ["Store-z", "store-a"]
    assert first == found == replay


# --- M2-03 remediation, review 6190415660 ------------------------------------


def _patch_close_after_commit(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, calls: list[str]
) -> None:
    """After the first successful COMMIT, the next AsyncConnection.close()
    really closes, then raises ``error`` (in-process injection)."""
    from sqlalchemy.ext.asyncio import AsyncConnection

    real_commit, real_close = AsyncConnection.commit, AsyncConnection.close
    state = {"committed": False, "raised": False}

    async def commit(self: Any) -> None:
        await real_commit(self)
        state["committed"] = True
        calls.append("commit")

    async def close(self: Any) -> None:
        await real_close(self)
        if state["committed"] and not state["raised"]:
            state["raised"] = True
            calls.append("close-failed")
            raise error

    monkeypatch.setattr(AsyncConnection, "commit", commit)
    monkeypatch.setattr(AsyncConnection, "close", close)


@pytest.mark.integration
@pytest.mark.parametrize("sqlstate", ["40001", "57014"])
def test_erp_cleanup_failure_after_confirmed_commit_is_not_a_rollback(
    migrated: OwnedTarget, monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    calls: list[str] = []
    stages: list[tuple[str, int]] = []

    async def trace(stage: str, attempt: int, conn: Any) -> None:
        stages.append((stage, attempt))

    async def body(engine: Any) -> tuple[TransferReceipt, int, TransferReceipt]:
        _patch_close_after_commit(monkeypatch, _serialization_error(sqlstate), calls)
        receipt = await execute_transfer(engine, _request(proposal), hook=trace)
        monkeypatch.undo()
        leaked = engine.sync_engine.pool.checkedout()
        again = await execute_transfer(engine, _request(proposal))  # pool reuse
        return receipt, int(leaked), again

    receipt, leaked, again = _run(_with_engine(migrated, body))
    print(f"[it] post-commit cleanup {sqlstate}: calls={calls} stages={stages}")
    assert calls == ["commit", "close-failed"]
    assert all(attempt == 1 for _, attempt in stages)  # no second attempt
    assert not any(stage.startswith("retry:") for stage, _ in stages)
    assert leaked == 0
    found = _run(_lookup(migrated, "transfer-0001"))  # fresh engine
    assert found == receipt == again
    after = _state(migrated)
    assert after["receipts"] == 1 and after["in_transit"] == 30
    assert after["conserved"] == 730


@pytest.mark.integration
def test_erp_expired_budget_stops_before_the_next_attempt(
    migrated: OwnedTarget,
) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)
    stages: list[tuple[str, int]] = []

    async def conflict_then_block(stage: str, attempt: int, conn: Any) -> None:
        stages.append((stage, attempt))
        if stage == "after_first_donor_update":
            raise _serialization_error("40001")
        if stage.startswith("retry:"):
            time.sleep(0.6)  # blocks the loop past the budget; no timer fires

    async def body(engine: Any) -> int:
        from sqlalchemy import event

        checkouts: list[int] = []
        event.listen(
            engine.sync_engine, "engine_connect", lambda c: checkouts.append(1)
        )
        with pytest.raises(ExecutionTimeoutError):
            await execute_transfer(
                engine,
                _request(proposal),
                hook=conflict_then_block,
                max_attempts=3,
                deadline_seconds=0.5,
            )
        assert engine.sync_engine.pool.checkedout() == 0
        return len(checkouts)

    connects = _run(_with_engine(migrated, body))
    print(f"[it] expired before retry: stages={stages} connects={connects}")
    assert all(attempt == 1 for _, attempt in stages)
    assert connects == 1  # no connection acquired for attempt 2
    assert _state(migrated) == before


@pytest.mark.integration
def test_erp_huge_integer_deadline_is_rejected(migrated: OwnedTarget) -> None:
    _seed(migrated)
    proposal = _run(_plan(migrated))
    before = _state(migrated)
    with pytest.raises(InvalidExecutionRequestError):
        _run(_execute(migrated, _request(proposal), deadline_seconds=10**400))
    assert _state(migrated) == before


# --- M2-04 synthetic dataset (issue #24) ---------------------------------------
# Test-only loader: writes only into this module's owned, identity-verified
# disposable target. No reset/upsert: any non-empty ERP table is refused.

SYNTHETIC_SCOPE = frozenset({"store-01", "store-02", "store-03", "wh-01"})
ERP_TABLE_LIST = [table.strip() for table in ERP_TABLES.split(",")]


def _load_synthetic(
    target: OwnedTarget, data: SyntheticDataset, *, fail_before_commit: bool = False
) -> None:
    """Insert ``data`` in one SERIALIZABLE transaction or change nothing."""
    verify_running(_docker, target)  # captured container, labels, loopback port
    engine = _sync_engine(target)
    policy = data.policy
    try:
        with engine.begin() as conn:
            heads = conn.execute(text("SELECT version_num FROM alembic_version"))
            if [row[0] for row in heads] != [HEAD_REVISION]:
                raise UnsafeTargetError("unexpected migration state")
            for table in ERP_TABLE_LIST:
                if conn.execute(
                    text(f"SELECT EXISTS (SELECT 1 FROM {table})")
                ).scalar():
                    raise UnsafeTargetError("ERP tables are not empty")
            conn.execute(
                text("INSERT INTO erp_location VALUES (:l, :r)"),
                [{"l": r.location_id, "r": r.region} for r in data.locations],
            )
            conn.execute(
                text("INSERT INTO erp_inventory VALUES (:l, :s, :o, :r, :v, :t)"),
                [
                    {
                        "l": p.location_id,
                        "s": p.sku_id,
                        "o": p.on_hand,
                        "r": p.reserved,
                        "v": p.version,
                        "t": p.observed_at,
                    }
                    for p in data.inventory
                ],
            )
            conn.execute(
                text("INSERT INTO erp_daily_sales VALUES (:l, :s, :d, :u)"),
                [
                    {
                        "l": s.location_id,
                        "s": s.sku_id,
                        "d": s.business_date,
                        "u": s.units,
                    }
                    for s in data.daily_sales
                ],
            )
            conn.execute(
                text("INSERT INTO erp_transfer_policy VALUES (:p, :v, :m, :c, :cur)"),
                {
                    "p": policy.policy_id,
                    "v": policy.version,
                    "m": policy.minimum_stock_units,
                    "c": policy.coverage_days,
                    "cur": policy.currency,
                },
            )
            for donor_region, receiver_region in sorted(
                policy.allowed_cross_region_pairs
            ):
                conn.execute(
                    text("INSERT INTO erp_policy_region_pair VALUES (:p, :v, :d, :r)"),
                    {
                        "p": policy.policy_id,
                        "v": policy.version,
                        "d": donor_region,
                        "r": receiver_region,
                    },
                )
            conn.execute(
                text(
                    "INSERT INTO erp_current_policy (policy_id, version) VALUES (:p, :v)"
                ),
                {"p": policy.policy_id, "v": policy.version},
            )
            conn.execute(
                text("INSERT INTO erp_route VALUES (:d, :r, :s, :c, :u, :cur, :lead)"),
                [
                    {
                        "d": r.donor_location_id,
                        "r": r.receiver_location_id,
                        "s": r.sku_id,
                        "c": r.capacity_units,
                        "u": r.unit_cost_minor,
                        "cur": r.currency,
                        "lead": r.lead_days,
                    }
                    for r in data.routes
                ],
            )
            if fail_before_commit:
                raise RuntimeError("injected failure before COMMIT")
    finally:
        engine.dispose()


def _reset_owned_erp(target: OwnedTarget) -> None:
    """Existing test-only reset, limited to the verified owned fixture."""
    verify_running(_docker, target)
    engine = _sync_engine(target)
    try:
        with engine.begin() as conn:
            _clear_erp(conn)
    finally:
        engine.dispose()


def _table_counts(target: OwnedTarget) -> dict[str, int]:
    return {
        table: _sql(target, f"SELECT count(*) FROM {table}")[0][0]
        for table in ERP_TABLE_LIST
    }


def _synthetic_state(target: OwnedTarget) -> dict[str, Any]:
    inventory = {
        (r[0], r[1]): (r[2], r[3], r[4])
        for r in _sql(
            target,
            "SELECT location_id, sku_id, on_hand, reserved, version FROM erp_inventory",
        )
    }
    capacity = {
        (r[0], r[1]): r[2]
        for r in _sql(
            target,
            "SELECT donor_location_id, sku_id, capacity_remaining_units FROM erp_route",
        )
    }
    in_transit = {
        r[0]: r[1]
        for r in _sql(
            target,
            "SELECT t.sku_id, sum(l.quantity) FROM erp_transfer_receipt_line l"
            " JOIN erp_transfer_receipt t USING (receipt_id) GROUP BY t.sku_id",
        )
    }
    return {
        "inventory": inventory,
        "capacity": capacity,
        "receipts": _sql(target, "SELECT count(*) FROM erp_transfer_receipt")[0][0],
        "in_transit": in_transit,
    }


def _conserved(state: dict[str, Any], sku: str) -> int:
    on_hand = sum(v[0] for (_, s), v in state["inventory"].items() if s == sku)
    return int(on_hand + state["in_transit"].get(sku, 0))


async def _plan_synthetic(
    target: OwnedTarget, sku: str, scope: frozenset[str] = SYNTHETIC_SCOPE
) -> TransferProposal:
    engine = _engine(target)
    try:
        return await plan_from_database(
            engine,
            receiver_location_id="store-01",
            sku_id=sku,
            as_of_business_date=SYNTHETIC_AS_OF,
            authorized_location_ids=scope,
        )
    finally:
        await engine.dispose()


SYNTHETIC_AS_OF = date(2026, 3, 15)
SYNTHETIC_COUNTS = {
    "erp_transfer_receipt_line": 0,
    "erp_transfer_receipt": 0,
    "erp_route": 24,
    "erp_current_policy": 1,
    "erp_policy_region_pair": 0,
    "erp_transfer_policy": 1,
    "erp_daily_sales": 446,
    "erp_inventory": 32,
    "erp_location": 4,
}
SYNTHETIC_OUTCOMES = {
    "sku-01": (PlanningOutcome.FULL_ALLOCATION, [("store-02", 20), ("store-03", 10)]),
    "sku-02": (PlanningOutcome.NO_NEED, []),
    "sku-03": (PlanningOutcome.PARTIAL_ALLOCATION, [("store-02", 15)]),
    "sku-04": (PlanningOutcome.INSUFFICIENT_HISTORY, []),
    "sku-05": (PlanningOutcome.FULL_ALLOCATION, [("store-03", 18)]),
    "sku-06": (
        PlanningOutcome.PARTIAL_ALLOCATION,
        [("store-02", 15), ("store-03", 10)],
    ),
    "sku-07": (PlanningOutcome.PARTIAL_ALLOCATION, [("store-02", 10)]),
    "sku-08": (PlanningOutcome.NO_FEASIBLE_ALLOCATION, []),
}


@pytest.mark.integration
def test_synthetic_dataset_loads_and_reads_back_exactly(migrated: OwnedTarget) -> None:
    data = generate()
    _reset_owned_erp(migrated)
    started = time.monotonic()
    _load_synthetic(migrated, data)
    elapsed = time.monotonic() - started
    counts = _table_counts(migrated)
    print(f"[it] synthetic sha256={checksum(data)} load {elapsed:.3f}s counts={counts}")
    assert counts == SYNTHETIC_COUNTS
    assert {
        tuple(r) for r in _sql(migrated, "SELECT location_id, region FROM erp_location")
    } == {(r.location_id, r.region) for r in data.locations}
    assert {
        (r[0], r[1], r[2], r[3], r[4], r[5])
        for r in _sql(
            migrated,
            "SELECT location_id, sku_id, on_hand, reserved, version, observed_at"
            " FROM erp_inventory",
        )
    } == {
        (p.location_id, p.sku_id, p.on_hand, p.reserved, p.version, p.observed_at)
        for p in data.inventory
    }
    assert {
        tuple(r)
        for r in _sql(
            migrated,
            "SELECT location_id, sku_id, business_date, units FROM erp_daily_sales",
        )
    } == {(s.location_id, s.sku_id, s.business_date, s.units) for s in data.daily_sales}
    assert {
        tuple(r)
        for r in _sql(
            migrated,
            "SELECT donor_location_id, receiver_location_id, sku_id,"
            " capacity_remaining_units, unit_cost_minor, currency, lead_days"
            " FROM erp_route",
        )
    } == {
        (
            r.donor_location_id,
            r.receiver_location_id,
            r.sku_id,
            r.capacity_units,
            r.unit_cost_minor,
            r.currency,
            r.lead_days,
        )
        for r in data.routes
    }
    assert [tuple(r) for r in _sql(migrated, "SELECT * FROM erp_transfer_policy")] == [
        ("synthetic-transfer", 1, 0, 8, "TRY")
    ]
    assert [
        tuple(r)
        for r in _sql(migrated, "SELECT policy_id, version FROM erp_current_policy")
    ] == [("synthetic-transfer", 1)]


@pytest.mark.integration
def test_synthetic_load_refuses_non_empty_tables_without_changes(
    migrated: OwnedTarget,
) -> None:
    # Existing data with a committed receipt must be preserved untouched.
    _seed(migrated)
    _run(_execute(migrated, _request(_run(_plan(migrated)))))
    before = (_table_counts(migrated), _state(migrated))
    with pytest.raises(UnsafeTargetError, match="not empty"):
        _load_synthetic(migrated, generate())
    assert (_table_counts(migrated), _state(migrated)) == before
    # Reloading the exact fixture is refused too (documented choice).
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    loaded = _synthetic_state(migrated)
    with pytest.raises(UnsafeTargetError, match="not empty"):
        _load_synthetic(migrated, generate())
    assert _synthetic_state(migrated) == loaded
    assert _table_counts(migrated) == SYNTHETIC_COUNTS


@pytest.mark.integration
def test_synthetic_load_failure_rolls_back_everything(migrated: OwnedTarget) -> None:
    _reset_owned_erp(migrated)
    empty = dict.fromkeys(ERP_TABLE_LIST, 0)
    with pytest.raises(RuntimeError, match="injected"):
        _load_synthetic(migrated, generate(), fail_before_commit=True)
    assert _table_counts(migrated) == empty
    data = generate()
    bad = replace(
        data, routes=(*data.routes[:-1], replace(data.routes[-1], currency="try"))
    )
    with pytest.raises(IntegrityError):
        _load_synthetic(migrated, bad)  # violates the currency CHECK on the last table
    assert _table_counts(migrated) == empty


@pytest.mark.integration
def test_synthetic_load_rejects_unverified_targets_and_wrong_migration(
    migrated: OwnedTarget,
) -> None:
    _reset_owned_erp(migrated)
    impostor = replace(migrated, container_id="0" * 64)
    with pytest.raises(UnsafeTargetError):
        _load_synthetic(impostor, generate())
    assert migrate(_docker, migrated, "downgrade", "0001_baseline").returncode == 0
    try:
        with pytest.raises(UnsafeTargetError, match="migration state"):
            _load_synthetic(migrated, generate())
    finally:
        assert migrate(_docker, migrated, "upgrade", "head").returncode == 0
    assert _table_counts(migrated) == dict.fromkeys(ERP_TABLE_LIST, 0)


@pytest.mark.integration
def test_synthetic_workflow_plans_executes_and_reconciles(
    migrated: OwnedTarget,
) -> None:
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    for sku, (outcome, lines) in SYNTHETIC_OUTCOMES.items():
        plan = _run(_plan_synthetic(migrated, sku))
        assert plan.outcome is outcome, sku
        assert [(ln.donor_location_id, ln.quantity) for ln in plan.lines] == lines, sku
    golden = _run(_plan_synthetic(migrated, "sku-01"))
    assert (golden.initial_risk_units, golden.total_cost_minor) == (30, 3500)
    # Scope: a reader without store-03 sees a plan without it; no disclosure.
    narrow = frozenset({"store-01", "store-02"})
    assert [
        ln.donor_location_id
        for ln in _run(_plan_synthetic(migrated, "sku-01", narrow)).lines
    ] == ["store-02"]
    before = _synthetic_state(migrated)
    with pytest.raises(ExecutionScopeError):
        _run(_execute(migrated, _request(golden, "syn-golden", scope=narrow)))
    assert _synthetic_state(migrated) == before

    receipt = _run(
        _execute(migrated, _request(golden, "syn-golden", scope=SYNTHETIC_SCOPE))
    )
    after = _synthetic_state(migrated)
    print(
        f"[it] synthetic golden receipt={receipt.receipt_id} units={receipt.total_units} cost={receipt.total_cost_minor}"
    )
    assert receipt.total_units == 30 and receipt.total_cost_minor == 3500
    assert after["inventory"][("store-02", "sku-01")] == (80, 0, 2)
    assert after["inventory"][("store-03", "sku-01")] == (80, 0, 2)
    assert after["in_transit"] == {"sku-01": 30}
    assert _conserved(after, "sku-01") == _conserved(before, "sku-01") == 730
    found = _run(_lookup(migrated, "syn-golden", scope=SYNTHETIC_SCOPE))
    assert found == receipt
    assert _run(_lookup(migrated, "syn-golden", scope=narrow)) is None
    replay = _run(
        _execute(migrated, _request(golden, "syn-golden", scope=SYNTHETIC_SCOPE))
    )
    assert replay == receipt and _synthetic_state(migrated) == after

    # Two proposals from one snapshot: the second is stale after the first.
    first = _run(_plan_synthetic(migrated, "sku-06"))
    second = _run(_plan_synthetic(migrated, "sku-06"))
    assert first == second
    _run(_execute(migrated, _request(first, "syn-capacity-a", scope=SYNTHETIC_SCOPE)))
    settled = _synthetic_state(migrated)
    with pytest.raises(StaleProposalError):
        _run(
            _execute(
                migrated, _request(second, "syn-capacity-b", scope=SYNTHETIC_SCOPE)
            )
        )
    assert _synthetic_state(migrated) == settled
    assert settled["receipts"] == 2
    assert settled["capacity"][("store-02", "sku-06")] == 0
    assert settled["capacity"][("store-03", "sku-06")] == 0


# --- M3-02 typed read-only tools (issue #28) ------------------------------------
# Real PostgreSQL through the owned fixture. The tools may only read: every
# tool's own transaction is checked for READ ONLY and a refused write, and the
# complete contents of every ERP table are compared before and after.

TOOL_SCOPES = frozenset({"inventory:read", "sales:read", "inventory:simulate"})
TOOL_WIRES = frozenset(
    {"inventory__get_positions", "sales__get_velocity", "inventory__simulate_transfer"}
)


class _ToolPolicy:
    def __init__(self, stores: frozenset[str]) -> None:
        self._grant = Grant(frozenset(Permission), stores)

    def grant_for(self, issuer: str, subject: str) -> Grant | None:
        return self._grant if (issuer, subject) == (ISSUER, "planner") else None


def _full_dump(target: OwnedTarget) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every ERP table, through an independent connection."""
    return {
        table: sorted(
            (tuple(r) for r in _sql(target, f"SELECT * FROM {table}")), key=repr
        )
        for table in ERP_TABLE_LIST
    }


def _tool_call(wire: str, **arguments: str) -> ToolCall:
    schema = {
        "inventory__get_positions": GetPositionsInput,
        "sales__get_velocity": GetVelocityInput,
        "inventory__simulate_transfer": SimulateTransferInput,
    }[wire]
    return ToolCall(call_id="call-1", name=wire, arguments=schema(**arguments))


async def _dispatch_tools(
    target: OwnedTarget,
    calls: list[ToolCall],
    *,
    stores: frozenset[str] = SYNTHETIC_SCOPE,
    hook: Any = None,
    deadline_seconds: float = 8.0,
) -> list[ToolResult | ToolError]:
    engine = _engine(target)
    backend = (
        PostgresReadBackend(engine)
        if hook is None
        else PostgresReadBackend(engine, hook)
    )
    results: list[ToolResult | ToolError] = []
    try:
        for index, call in enumerate(calls):
            try:
                results.append(
                    await dispatch_tool_call(
                        build_registry(),
                        call,
                        identity=Identity(ISSUER, "planner", "console", TOOL_SCOPES),
                        policy=_ToolPolicy(stores),
                        backend=backend,
                        offered=TOOL_WIRES,
                        step_id=f"step-{index:04d}",
                        deadline_seconds=deadline_seconds,
                    )
                )
            except ToolError as error:
                results.append(error)
        return results
    finally:
        await engine.dispose()


@pytest.mark.integration
def test_tools_golden_workflow_reads_only_in_read_only_transactions(
    migrated: OwnedTarget,
) -> None:
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    before = _full_dump(migrated)
    observed: list[tuple[str, str, str, str | None]] = []

    async def probe(tool: str, conn: Any) -> None:
        read_only = (await conn.execute(text("SHOW transaction_read_only"))).scalar()
        isolation = (await conn.execute(text("SHOW transaction_isolation"))).scalar()
        refused: str | None = None
        try:
            async with conn.begin_nested():
                await conn.execute(
                    text("INSERT INTO erp_location VALUES ('probe-loc', 'probe')")
                )
        except DBAPIError as exc:
            refused = getattr(exc.orig, "sqlstate", None)
        observed.append((tool, read_only, isolation, refused))

    positions, velocity, zero, gap, plan = _run(
        _dispatch_tools(
            migrated,
            [
                _tool_call(
                    "inventory__get_positions", location_id="store-01", sku_id="sku-01"
                ),
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-01",
                    sku_id="sku-01",
                    as_of_business_date="2026-03-15",
                ),
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-02",
                    sku_id="sku-03",
                    as_of_business_date="2026-03-15",
                ),
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-01",
                    sku_id="sku-04",
                    as_of_business_date="2026-03-15",
                ),
                _tool_call(
                    "inventory__simulate_transfer",
                    receiver_location_id="store-01",
                    sku_id="sku-01",
                    as_of_business_date="2026-03-15",
                ),
            ],
            hook=probe,
        )
    )
    assert isinstance(positions, ToolResult)
    assert positions.output.model_dump() == {
        "location_id": "store-01",
        "sku_id": "sku-01",
        "on_hand": 40,
        "reserved": 0,
        "available": 40,
        "version": 1,
        "observed_at": "2026-03-15T06:00:00Z",
    }
    assert isinstance(velocity, ToolResult)
    v = velocity.output
    assert (v.status, v.total_units, v.velocity_numerator, v.velocity_denominator) == (
        "complete",
        140,
        10,
        1,
    )
    assert isinstance(zero, ToolResult)
    assert (zero.output.status, zero.output.total_units) == ("complete", 0)
    assert isinstance(gap, ToolResult)
    assert gap.output.status == "insufficient_history"
    assert gap.output.missing_dates == ["2026-03-08"]
    assert gap.output.total_units is None
    assert isinstance(plan, ToolResult)
    p = plan.output
    assert (p.outcome, p.initial_risk_units, p.total_units, p.total_cost_minor) == (
        "full_allocation",
        30,
        30,
        3500,
    )
    assert [(ln.donor_location_id, ln.quantity) for ln in p.lines] == [
        ("store-02", 20),
        ("store-03", 10),
    ]
    assert (
        plan.evidence.source_versions[0] == "erp_transfer_policy:synthetic-transfer@1"
    )
    print(f"[it] tools read-only probes={observed}")
    assert [o[0] for o in observed] == [
        "inventory.get_positions",
        "sales.get_velocity",
        "sales.get_velocity",
        "sales.get_velocity",
        "inventory.simulate_transfer",
    ]
    assert all(o[1:] == ("on", "serializable", "25006") for o in observed)
    assert _full_dump(migrated) == before  # no persistent business state change


@pytest.mark.integration
def test_tools_enforce_scope_before_reading_on_postgres(migrated: OwnedTarget) -> None:
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    before = _full_dump(migrated)
    reads: list[str] = []

    async def count(tool: str, conn: Any) -> None:
        reads.append(tool)

    narrow = frozenset({"store-01", "store-02"})
    denied, narrow_plan = _run(
        _dispatch_tools(
            migrated,
            [
                _tool_call(
                    "inventory__get_positions", location_id="store-03", sku_id="sku-01"
                ),
                _tool_call(
                    "inventory__simulate_transfer",
                    receiver_location_id="store-01",
                    sku_id="sku-01",
                    as_of_business_date="2026-03-15",
                ),
            ],
            stores=narrow,
            hook=count,
        )
    )
    assert isinstance(denied, ToolError) and denied.code is ToolErrorCode.DENIED
    assert reads == ["inventory.simulate_transfer"]  # the denied call read nothing
    assert isinstance(narrow_plan, ToolResult)
    assert [ln.donor_location_id for ln in narrow_plan.output.lines] == ["store-02"]

    cross, missing_sku, missing_location = _run(
        _dispatch_tools(
            migrated,
            [
                _tool_call(
                    "inventory__simulate_transfer",
                    receiver_location_id="store-01",
                    sku_id="sku-08",
                    as_of_business_date="2026-03-15",
                ),
                _tool_call(
                    "inventory__get_positions", location_id="store-01", sku_id="sku-99"
                ),
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-99",
                    sku_id="sku-01",
                    as_of_business_date="2026-03-15",
                ),
            ],
            stores=SYNTHETIC_SCOPE | {"store-99"},
        )
    )
    assert isinstance(cross, ToolResult)
    assert cross.output.outcome == "no_feasible_allocation"
    assert cross.output.lines == []
    for error in (missing_sku, missing_location):
        assert isinstance(error, ToolError) and error.code is ToolErrorCode.NOT_FOUND
    assert _full_dump(migrated) == before


@pytest.mark.integration
def test_tool_timeout_releases_the_connection_and_the_pool_recovers(
    migrated: OwnedTarget,
) -> None:
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    before = _full_dump(migrated)

    async def scenario() -> tuple[list[Any], list[Any], int]:
        engine = _engine(migrated)
        calls = 0

        async def slow_first(tool: str, conn: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                await conn.execute(text("SELECT pg_sleep(5)"))

        backend = PostgresReadBackend(engine, slow_first)
        outcomes: list[Any] = []
        try:
            for deadline in (0.5, 5.0):
                try:
                    outcomes.append(
                        await dispatch_tool_call(
                            build_registry(),
                            _tool_call(
                                "inventory__get_positions",
                                location_id="store-01",
                                sku_id="sku-01",
                            ),
                            identity=Identity(
                                ISSUER, "planner", "console", TOOL_SCOPES
                            ),
                            policy=_ToolPolicy(SYNTHETIC_SCOPE),
                            backend=backend,
                            offered=TOOL_WIRES,
                            step_id="step-timeout",
                            deadline_seconds=deadline,
                        )
                    )
                except ToolError as error:
                    outcomes.append(error)
            async with engine.connect() as conn:
                sleeping = (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE query = 'SELECT pg_sleep(5)' AND state = 'active'"
                        )
                    )
                ).scalar()
            return outcomes, [sleeping], len(asyncio.all_tasks())
        finally:
            await engine.dispose()

    started = time.monotonic()
    (timed_out, recovered), sleeping, tasks = _run(scenario())
    elapsed = time.monotonic() - started
    print(
        f"[it] tool timeout then recovery in {elapsed:.2f}s, active sleeps={sleeping}"
    )
    assert isinstance(timed_out, ToolError) and timed_out.code is ToolErrorCode.TIMEOUT
    assert timed_out.evidence is not None and timed_out.evidence.dispatched is True
    assert isinstance(recovered, ToolResult)
    # What this proves: the client task finished at the deadline, nothing
    # leaked, and the pool served the next call. It does not prove that the
    # server stopped the cancelled pg_sleep at once: PostgreSQL may run it
    # until it notices the closed connection, so `sleeping` is reported only.
    assert tasks == 1
    assert elapsed < 5  # the 5 s sleep was not awaited to completion
    assert _full_dump(migrated) == before


@pytest.mark.integration
def test_sales_tool_distinguishes_unknown_sku_from_missing_history(
    migrated: OwnedTarget,
) -> None:
    # Review 6197113063 F-M302-04. A SKU is known at a location when that
    # location has at least one sales row for it (the schema has no SKU table);
    # the sales tool never reads inventory.
    _reset_owned_erp(migrated)
    _load_synthetic(migrated, generate())
    before = _full_dump(migrated)
    unknown, no_window_rows = _run(
        _dispatch_tools(
            migrated,
            [
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-01",
                    sku_id="sku-99",
                    as_of_business_date="2026-03-15",
                ),
                _tool_call(
                    "sales__get_velocity",
                    location_id="store-01",
                    sku_id="sku-01",
                    as_of_business_date="2027-01-15",
                ),
            ],
        )
    )
    assert isinstance(unknown, ToolError) and unknown.code is ToolErrorCode.NOT_FOUND
    assert isinstance(no_window_rows, ToolResult)
    out = no_window_rows.output
    assert (out.status, out.observed_days, out.total_units) == (
        "insufficient_history",
        0,
        None,
    )
    assert len(out.missing_dates) == 14
    assert _full_dump(migrated) == before


# --- M4-01 versioned policy ingestion and reads -------------------------------


@pytest.mark.integration
def test_policy_migration_requires_public_schema(migrated: OwnedTarget) -> None:
    config = Config()
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    revisions = ScriptDirectory.from_config(config)
    erp = revisions.get_revision("0002_erp_simulator").module
    policy = revisions.get_revision(HEAD_REVISION).module
    engine = create_engine(migrated.url)
    try:
        with engine.connect() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                policy.downgrade()
                conn.execute(text("CREATE SCHEMA policy_test_alternate"))
                conn.execute(text("SET LOCAL search_path = policy_test_alternate"))
                erp.upgrade()
                with pytest.raises(DBAPIError, match="requires.*public schema"):
                    policy.upgrade()
            conn.rollback()
    finally:
        engine.dispose()


@pytest.fixture
def policy_locations(migrated: OwnedTarget) -> tuple[str, str]:
    prefix = secrets.token_hex(8)
    locations = (f"policy-north-{prefix}", f"policy-south-{prefix}")
    engine = _sync_engine(migrated)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO erp_location (location_id, region) VALUES (:id, :region)"
                ),
                [
                    {"id": locations[0], "region": "north"},
                    {"id": locations[1], "region": "south"},
                ],
            )
    finally:
        engine.dispose()
    return locations


def _policy_reader(location: str) -> tuple[Identity, Grant]:
    return (
        Identity(
            "https://issuer.test.invalid/",
            "policy-reader",
            "test",
            frozenset({"policy:read"}),
        ),
        Grant(frozenset({Permission("policy:read")}), frozenset({location})),
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    "insert_child",
    [
        "INSERT INTO policy_version_scope VALUES (:doc, 1, :south)",
        "INSERT INTO policy_chunk VALUES (:doc, 1, 1, 4, 5, 'x', repeat('0', 64))",
    ],
    ids=["scope", "chunk"],
)
def test_policy_child_insert_requires_visible_draft_during_publish(
    migrated: OwnedTarget,
    policy_locations: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    insert_child: str,
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db import policy_store

    async def exercise(engine: Any) -> None:
        north, south = policy_locations
        day = date(2026, 1, 1)
        store = policy_store.PolicyStore(engine)
        async with engine.begin() as publisher:
            # Create and publish in one uncommitted transaction so the other
            # session cannot see the parent when its child trigger runs.
            @asynccontextmanager
            async def publication_transaction(_engine: Any) -> Any:
                yield publisher

            with monkeypatch.context() as patch:
                patch.setattr(
                    policy_store, "_write_transaction", publication_transaction
                )
                await store.create_draft(
                    PolicyVersion(north, "en", 1, "Policy", day), b"Text", [north]
                )
                await store.publish(north, 1)

            with pytest.raises(DBAPIError) as caught:
                async with engine.begin() as writer:
                    await writer.execute(text("SET LOCAL statement_timeout = '2s'"))
                    await writer.execute(
                        text(insert_child), {"doc": north, "south": south}
                    )
            assert caught.value.orig.sqlstate == "55000"

        identity, grant = _policy_reader(north)
        chunks = await store.current_policy_chunks(identity, grant, north, day, "en")
        assert [chunk.text for chunk in chunks] == ["Text"]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO policy_document_version "
        "(document_id, version, title, effective_from, source_sha256, status, published_at) "
        "VALUES (:doc, 2, 'Policy', '2026-01-01', repeat('0', 64), "
        "'published', statement_timestamp())",
        "UPDATE policy_document_version SET status = 'published', "
        "published_at = statement_timestamp() WHERE document_id = :doc AND version = 1",
    ],
    ids=["published-insert", "corrupt-draft-update"],
)
def test_policy_direct_dml_cannot_publish(
    migrated: OwnedTarget, policy_locations: tuple[str, str], statement: str
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        await PolicyStore(engine).create_draft(
            PolicyVersion(north, "en", 1, "Policy", date(2026, 1, 1)), b"Text", []
        )
        with pytest.raises(DBAPIError) as caught:
            async with engine.begin() as conn:
                await conn.execute(text(statement), {"doc": north})
        assert caught.value.orig.sqlstate == "55000"

    _run(_with_engine(migrated, exercise))
    assert _sql(
        migrated,
        "SELECT version, status FROM policy_document_version WHERE document_id = :doc",
        doc=policy_locations[0],
    ) == [(1, "draft")]


@pytest.mark.integration
def test_policy_draft_writer_cannot_publish_with_legacy_setting(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        await PolicyStore(engine).create_draft(
            PolicyVersion(north, "en", 1, "Policy", date(2026, 1, 1)), b"Text", []
        )
        async with engine.begin() as conn:
            await conn.execute(text("CREATE ROLE policy_test_draft_writer"))
            await conn.execute(
                text(
                    "GRANT SELECT, UPDATE ON public.policy_document_version "
                    "TO policy_test_draft_writer"
                )
            )
            await conn.execute(text("SET LOCAL ROLE policy_test_draft_writer"))
            params = {"doc": north}
            assert (
                await conn.scalar(
                    text(
                        "UPDATE public.policy_document_version SET title = 'Edited draft' "
                        "WHERE document_id = :doc RETURNING status"
                    ),
                    params,
                )
                == "draft"
            )
            await conn.execute(
                text("SET LOCAL retailagent.policy_publish = 'validated'")
            )
            with pytest.raises(DBAPIError) as caught:
                async with conn.begin_nested():
                    await conn.execute(
                        text(
                            "UPDATE public.policy_document_version SET status = 'published', "
                            "published_at = statement_timestamp() WHERE document_id = :doc"
                        ),
                        params,
                    )
            assert caught.value.orig.sqlstate == "55000"

            with pytest.raises(DBAPIError) as caught:
                async with conn.begin_nested():
                    await conn.execute(
                        text("SELECT public.policy_publish_version(:doc, 1)"), params
                    )
            assert caught.value.orig.sqlstate == "42501"
            await conn.rollback()

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM public.policy_version_scope WHERE document_id = :doc",
        "DELETE FROM public.policy_chunk WHERE document_id = :doc",
        "TRUNCATE public.policy_version_scope",
        "TRUNCATE public.policy_chunk",
    ],
    ids=["scope-delete", "chunk-delete", "scope-truncate", "chunk-truncate"],
)
def test_policy_child_guards_ignore_temp_shadow(
    migrated: OwnedTarget, policy_locations: tuple[str, str], statement: str
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        day = date(2026, 1, 1)
        store = PolicyStore(engine)
        await store.create_draft(
            PolicyVersion(north, "en", 1, "Policy", day), b"Text", [north]
        )
        await store.publish(north, 1)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TEMP TABLE policy_document_version "
                    "(document_id text, version bigint, status text) ON COMMIT DROP"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO pg_temp.policy_document_version VALUES (:doc, 1, 'draft')"
                ),
                {"doc": north},
            )
            await conn.execute(text("SET LOCAL search_path = pg_temp, public"))
            with pytest.raises(DBAPIError) as caught:
                async with conn.begin_nested():
                    await conn.execute(text(statement), {"doc": north})
            assert caught.value.orig.sqlstate == "55000"

        identity, grant = _policy_reader(north)
        chunks = await store.current_policy_chunks(identity, grant, north, day, "en")
        assert [chunk.text for chunk in chunks] == ["Text"]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
@pytest.mark.parametrize(
    "table",
    [
        "policy_document CASCADE",
        "policy_document_version CASCADE",
        "policy_version_scope",
        "policy_chunk",
        "policy_version_closure",
    ],
)
def test_policy_truncate_rejects_published_data(
    migrated: OwnedTarget, policy_locations: tuple[str, str], table: str
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        day = date(2026, 1, 1)
        identity, grant = _policy_reader(north)
        store = PolicyStore(engine)
        await store.create_draft(
            PolicyVersion(north, "en", 1, "Policy", day), b"Text", [north]
        )
        await store.publish(north, 1)
        with pytest.raises(DBAPIError) as caught:
            async with engine.begin() as conn:
                await conn.execute(text(f"TRUNCATE {table}"))
                await conn.rollback()
        assert caught.value.orig.sqlstate == "55000"
        chunks = await store.current_policy_chunks(identity, grant, north, day, "en")
        assert [chunk.text for chunk in chunks] == ["Text"]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_truncate_rejects_stale_snapshot(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        day = date(2026, 1, 1)
        store = PolicyStore(engine)
        await store.create_draft(
            PolicyVersion(north, "en", 1, "Policy", day), b"Text", [north]
        )
        with pytest.raises(DBAPIError) as caught:
            async with engine.connect() as stale:
                await stale.execution_options(isolation_level="REPEATABLE READ")
                await stale.execute(text("SELECT 1"))
                await store.publish(north, 1)
                await stale.execute(text("TRUNCATE policy_version_scope"))
        assert caught.value.orig.sqlstate == "55000"

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
@pytest.mark.parametrize("reset", [_reset_owned_erp, _seed], ids=["reset", "seed"])
def test_erp_reset_preserves_published_scope(
    migrated: OwnedTarget,
    policy_locations: tuple[str, str],
    reset: Callable[[OwnedTarget], None],
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        day = date(2026, 1, 1)
        identity, grant = _policy_reader(north)
        store = PolicyStore(engine)
        await store.create_draft(
            PolicyVersion(north, "en", 1, "Policy", day), b"Text", [north]
        )
        await store.publish(north, 1)
        reset(migrated)
        chunks = await store.current_policy_chunks(identity, grant, north, day, "en")
        assert [chunk.text for chunk in chunks] == ["Text"]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_dates_draft_and_transition(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise() -> None:
        engine = _engine(migrated)
        store = PolicyStore(engine)
        north, _ = policy_locations
        identity, grant = _policy_reader(north)
        document = north
        start, boundary = date(2026, 1, 1), date(2026, 2, 1)
        try:
            await store.create_draft(
                PolicyVersion(document, "en", 1, "Original", start),
                b"Original",
                [north],
            )
            assert (
                await store.current_policy_chunks(identity, grant, north, start, "en")
                == ()
            )
            await store.publish(document, 1)
            await store.create_draft(
                PolicyVersion(document, "en", 2, "Revision", boundary),
                b"Revision",
                [north],
            )
            assert [
                chunk.version
                for chunk in await store.current_policy_chunks(
                    identity, grant, north, boundary, "en"
                )
            ] == [1]
            await store.publish(document, 2)
            async with engine.connect() as conn:
                assert (
                    await conn.scalar(
                        text(
                            "SELECT effective_to FROM policy_document_version "
                            "WHERE document_id = :doc AND version = 1"
                        ),
                        {"doc": document},
                    )
                    is None
                )
                closures = await conn.execute(
                    text(
                        "SELECT version, closed_from FROM policy_version_closure "
                        "WHERE document_id = :doc"
                    ),
                    {"doc": document},
                )
                assert closures.all() == [(1, boundary)]
            assert [
                (chunk.version, chunk.text)
                for chunk in await store.current_policy_chunks(
                    identity, grant, north, boundary - timedelta(days=1), "en"
                )
            ] == [(1, "Original")]
            assert [
                (chunk.version, chunk.text)
                for chunk in await store.current_policy_chunks(
                    identity, grant, north, boundary, "en"
                )
            ] == [(2, "Revision")]
        finally:
            await engine.dispose()

    _run(exercise())


@pytest.mark.integration
@pytest.mark.parametrize(
    ("old_end", "new_start", "new_end"),
    [
        (None, date(2026, 1, 1), None),
        (None, date(2025, 12, 31), date(2026, 1, 1)),
        (date(2026, 3, 1), date(2026, 2, 1), None),
        (date(2026, 3, 1), date(2026, 1, 1), date(2026, 3, 1)),
    ],
    ids=["equal-open", "backdated", "closed-overlap", "equal-closed"],
)
def test_policy_publish_rejects_invalid_transition(
    migrated: OwnedTarget,
    policy_locations: tuple[str, str],
    old_end: date | None,
    new_start: date,
    new_end: date | None,
) -> None:
    from retailagent.domain.policy_documents import PolicyValidationError, PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, south = policy_locations
        store = PolicyStore(engine)
        await store.create_draft(
            PolicyVersion(north, "en", 1, "Original", date(2026, 1, 1), old_end),
            b"Original",
            [north],
        )
        await store.publish(north, 1)
        await store.create_draft(
            PolicyVersion(north, "en", 2, "Revision", new_start, new_end),
            b"Revision",
            [south],
        )
        with pytest.raises(PolicyValidationError, match="effective"):
            await store.publish(north, 2)
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT status, effective_to FROM policy_document_version "
                    "WHERE document_id = :doc ORDER BY version"
                ),
                {"doc": north},
            )
            assert rows.all() == [("published", old_end), ("draft", new_end)]
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM policy_version_closure "
                        "WHERE document_id = :doc"
                    ),
                    {"doc": north},
                )
                == 0
            )

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_concurrent_publications_serialize(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        store = PolicyStore(engine)
        for version in (1, 2, 3):
            await store.create_draft(
                PolicyVersion(north, "en", version, "Policy", date(2026, version, 1)),
                b"Policy",
                [north],
            )
        await store.publish(north, 1)
        publish = text("SELECT public.policy_publish_version(:doc, :version)")
        async with engine.connect() as third:
            async with engine.begin() as second:
                second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
                third_pid = await third.scalar(text("SELECT pg_backend_pid()"))
                await third.execute(text("SET LOCAL statement_timeout = '5s'"))
                await second.execute(publish, {"doc": north, "version": 2})
                pending = asyncio.ensure_future(
                    third.execute(publish, {"doc": north, "version": 3})
                )
                try:
                    async with asyncio.timeout(4):
                        while not pending.done():
                            blockers = await second.scalar(
                                text("SELECT pg_blocking_pids(:pid)"),
                                {"pid": third_pid},
                            )
                            if second_pid in blockers:
                                break
                            await asyncio.sleep(0.01)
                    assert not pending.done(), "v3 published before v2 committed"
                    await second.commit()
                finally:
                    await pending
            await third.commit()
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT version, closed_from FROM policy_version_closure "
                    "WHERE document_id = :doc ORDER BY version"
                ),
                {"doc": north},
            )
            assert rows.all() == [(1, date(2026, 2, 1)), (2, date(2026, 3, 1))]
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM policy_document_version "
                        "WHERE document_id = :doc AND status = 'published' "
                        "AND effective_to IS NULL"
                    ),
                    {"doc": north},
                )
                == 3
            )

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_publication_freezes_version_scope_chunks_and_locale(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise() -> None:
        engine = _engine(migrated)
        store = PolicyStore(engine)
        north, south = policy_locations
        try:
            await store.create_draft(
                PolicyVersion(north, "en", 1, "Policy", date(2026, 1, 1)),
                b"Text",
                [north],
            )
            await store.create_draft(
                PolicyVersion(north, "en", 2, "Draft", date(2026, 2, 1)),
                b"Draft",
                [south],
            )
            await store.publish(north, 1)
            statements = (
                "UPDATE policy_document_version SET title = 'mutated' WHERE document_id = :doc AND version = 1",
                "UPDATE policy_document_version SET effective_to = DATE '2026-02-01' WHERE document_id = :doc AND version = 1",
                "DELETE FROM policy_document_version WHERE document_id = :doc AND version = 1",
                "UPDATE policy_document SET locale = 'tr' WHERE document_id = :doc",
                "UPDATE policy_chunk SET text = 'edit' WHERE document_id = :doc AND version = 1",
                "DELETE FROM policy_chunk WHERE document_id = :doc AND version = 1",
                "UPDATE policy_chunk SET version = 1, ordinal = 5 WHERE document_id = :doc AND version = 2",
                "INSERT INTO policy_chunk (document_id, version, ordinal, start_offset, end_offset, text, text_sha256) "
                "SELECT document_id, version, 5, start_offset, end_offset, text, text_sha256 "
                "FROM policy_chunk WHERE document_id = :doc AND version = 1",
                "UPDATE policy_version_scope SET location_id = :south WHERE document_id = :doc AND version = 1",
                "DELETE FROM policy_version_scope WHERE document_id = :doc AND version = 1",
                "UPDATE policy_version_scope SET version = 1 WHERE document_id = :doc AND version = 2",
                "INSERT INTO policy_version_scope (document_id, version, location_id) VALUES (:doc, 1, :south)",
                "INSERT INTO policy_version_closure VALUES (:doc, 1, DATE '2026-02-01')",
            )
            for statement in statements:
                with pytest.raises(DBAPIError) as caught:
                    async with engine.begin() as conn:
                        await conn.execute(
                            text(statement), {"doc": north, "south": south}
                        )
                assert caught.value.orig.sqlstate == "55000", statement
        finally:
            await engine.dispose()

    _run(exercise())


@pytest.mark.integration
@pytest.mark.parametrize(
    "invalid", ["empty", "chunk-hash", "source-hash", "no-scope", "unknown", "locale"]
)
def test_policy_invalid_drafts_cannot_publish(
    migrated: OwnedTarget, policy_locations: tuple[str, str], invalid: str
) -> None:
    from retailagent.domain.policy_documents import PolicyValidationError, PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise() -> None:
        engine = _engine(migrated)
        store = PolicyStore(engine)
        north, _ = policy_locations
        start = date(2026, 1, 1)
        identity, grant = _policy_reader(north)
        try:
            with pytest.raises(PolicyValidationError):
                await store.create_draft(
                    PolicyVersion(
                        north, "de" if invalid == "locale" else "en", 1, "Policy", start
                    ),
                    b" \n" if invalid == "empty" else b"Valid text",
                    []
                    if invalid == "no-scope"
                    else ["unknown-location"]
                    if invalid == "unknown"
                    else [north],
                )
                if invalid in {"chunk-hash", "source-hash"}:
                    table, column = (
                        ("policy_chunk", "text_sha256")
                        if invalid == "chunk-hash"
                        else ("policy_document_version", "source_sha256")
                    )
                    async with engine.begin() as conn:
                        await conn.execute(
                            text(
                                f"UPDATE {table} SET {column} = :hash WHERE document_id = :doc"
                            ),
                            {"doc": north, "hash": "0" * 64},
                        )
                await store.publish(north, 1)
            assert (
                await store.current_policy_chunks(identity, grant, north, start, "en")
                == ()
            )
            async with engine.connect() as conn:
                statuses = await conn.scalars(
                    text(
                        "SELECT status FROM policy_document_version WHERE document_id = :doc"
                    ),
                    {"doc": north},
                )
                assert statuses.all() == (
                    [] if invalid in {"unknown", "locale"} else ["draft"]
                )
        finally:
            await engine.dispose()

    _run(exercise())


@pytest.mark.integration
@pytest.mark.parametrize("locale", ["en", "tr"])
def test_fixture_ingestion_returns_scoped_citations(
    migrated: OwnedTarget, policy_locations: tuple[str, str], locale: str
) -> None:
    from hashlib import sha256

    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise() -> None:
        engine = _engine(migrated)
        store = PolicyStore(engine)
        north, south = policy_locations
        identity, grant = _policy_reader(north)
        day = date(2026, 1, 1)
        fixture = (
            REPO_ROOT / "docs" / "fixtures" / f"synthetic-transfer-policy.{locale}.md"
        )
        normalized = fixture.read_text(encoding="utf-8")
        other_locale = "en" if locale == "tr" else "tr"
        try:
            for document, language, location, source in (
                (north, locale, north, fixture.read_bytes()),
                (south, locale, south, b"Other region"),
                (f"{north}-other", other_locale, north, b"Other language"),
            ):
                await store.create_draft(
                    PolicyVersion(
                        document, language, 1, "Synthetic transfer policy", day
                    ),
                    source,
                    [location],
                )
                await store.publish(document, 1)
            chunks = await store.current_policy_chunks(
                identity, grant, north, day, locale
            )
            assert "".join(chunk.text for chunk in chunks) == normalized
            for ordinal, chunk in enumerate(chunks):
                assert (chunk.document_id, chunk.version, chunk.ordinal) == (
                    north,
                    1,
                    ordinal,
                )
                assert normalized[chunk.start_offset : chunk.end_offset] == chunk.text
                assert chunk.sha256 == sha256(chunk.text.encode()).hexdigest()
        finally:
            await engine.dispose()

    _run(exercise())


@pytest.mark.integration
def test_policy_closure_is_append_only(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        store = PolicyStore(engine)
        boundary = date(2026, 2, 1)
        for version, start in ((1, date(2026, 1, 1)), (2, boundary)):
            await store.create_draft(
                PolicyVersion(north, "en", version, "Policy", start),
                b"Policy",
                [north],
            )
        await store.publish(north, 1)
        await store.publish(north, 2)
        before = (
            "SELECT document_id, version, closed_from FROM policy_version_closure "
            "WHERE document_id = :doc"
        )
        for statement in (
            "UPDATE policy_version_closure SET closed_from = DATE '2026-03-01' "
            "WHERE document_id = :doc",
            "DELETE FROM policy_version_closure WHERE document_id = :doc",
            "TRUNCATE policy_version_closure",
            "INSERT INTO policy_version_closure VALUES (:doc, 2, DATE '2026-03-01')",
            "UPDATE policy_document_version SET effective_to = DATE '2026-02-01' "
            "WHERE document_id = :doc AND version = 1",
        ):
            with pytest.raises(DBAPIError) as caught:
                async with engine.begin() as conn:
                    await conn.execute(text(statement), {"doc": north})
            assert caught.value.orig.sqlstate == "55000", statement
        async with engine.connect() as conn:
            rows = (await conn.execute(text(before), {"doc": north})).all()
        assert rows == [(north, 1, boundary)]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_publish_rejects_reversed_start_order(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyValidationError, PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        store = PolicyStore(engine)
        for version, start, end in (
            (1, date(2026, 1, 1), None),
            (3, date(2026, 3, 1), date(2026, 4, 1)),
            (2, date(2026, 5, 1), None),
        ):
            await store.create_draft(
                PolicyVersion(north, "en", version, "Policy", start, end),
                b"Policy",
                [north],
            )
        await store.publish(north, 1)
        await store.publish(north, 3)
        with pytest.raises(PolicyValidationError, match="effective"):
            await store.publish(north, 2)
        async with engine.connect() as conn:
            statuses = await conn.execute(
                text(
                    "SELECT version, status FROM policy_document_version "
                    "WHERE document_id = :doc ORDER BY version"
                ),
                {"doc": north},
            )
            assert statuses.all() == [
                (1, "published"),
                (2, "draft"),
                (3, "published"),
            ]

    _run(_with_engine(migrated, exercise))


@pytest.mark.integration
def test_policy_store_ignores_search_path_shadow_schema(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from sqlalchemy import event

    from retailagent.domain.policy_documents import PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    shadow = f"shadow_{secrets.token_hex(4)}"
    names = (
        "policy_document",
        "policy_document_version",
        "policy_version_scope",
        "policy_chunk",
        "policy_version_closure",
    )
    sync = _sync_engine(migrated)
    with sync.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {shadow}"))
        for name in names:
            conn.execute(text(f"CREATE TABLE {shadow}.{name} (LIKE public.{name})"))

    async def exercise() -> None:
        engine = _engine(migrated)

        @event.listens_for(engine.sync_engine, "connect")
        def _shadow(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute(f"SET search_path = {shadow}, public")
            cursor.close()
            dbapi_connection.commit()

        north, _ = policy_locations
        store = PolicyStore(engine)
        identity, grant = _policy_reader(north)
        boundary = date(2026, 2, 1)
        try:
            for version, start in ((1, date(2026, 1, 1)), (2, boundary)):
                await store.create_draft(
                    PolicyVersion(north, "en", version, f"v{version}", start),
                    f"Text {version}".encode(),
                    [north],
                )
                await store.publish(north, version)
            chunks = await store.current_policy_chunks(
                identity, grant, north, boundary, "en"
            )
            assert [(c.version, c.text) for c in chunks] == [(2, "Text 2")]
            before = await store.current_policy_chunks(
                identity, grant, north, boundary - timedelta(days=1), "en"
            )
            assert [(c.version, c.text) for c in before] == [(1, "Text 1")]
        finally:
            await engine.dispose()

    try:
        _run(exercise())
        with sync.connect() as conn:
            for name in names:
                assert conn.scalar(text(f"SELECT count(*) FROM {shadow}.{name}")) == 0
    finally:
        with sync.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {shadow} CASCADE"))


@pytest.mark.integration
def test_policy_publish_retry_is_idempotent(
    migrated: OwnedTarget, policy_locations: tuple[str, str]
) -> None:
    from retailagent.domain.policy_documents import PolicyValidationError, PolicyVersion
    from retailagent.infrastructure.db.policy_store import PolicyStore

    async def exercise(engine: Any) -> None:
        north, _ = policy_locations
        store = PolicyStore(engine)
        boundary = date(2026, 2, 1)
        for version, start in ((1, date(2026, 1, 1)), (2, boundary)):
            await store.create_draft(
                PolicyVersion(north, "en", version, "Policy", start),
                b"Policy",
                [north],
            )
        await store.publish(north, 1)
        await store.publish(north, 2)
        snapshot = (
            "SELECT v.version, v.status, v.published_at, c.closed_from "
            "FROM policy_document_version AS v "
            "LEFT JOIN policy_version_closure AS c USING (document_id, version) "
            "WHERE v.document_id = :doc ORDER BY v.version"
        )
        async with engine.connect() as conn:
            before = (await conn.execute(text(snapshot), {"doc": north})).all()
        await store.publish(north, 2)
        await store.publish(north, 1)
        async with engine.connect() as conn:
            after = (await conn.execute(text(snapshot), {"doc": north})).all()
        assert after == before
        with pytest.raises(PolicyValidationError):
            await store.publish(north, 9)

    _run(_with_engine(migrated, exercise))
