import asyncio
import sys
import time
from collections.abc import Iterator
from importlib.metadata import version
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from retailagent.api.app import create_app
from retailagent.infrastructure.db import DATABASE_URL_ENV

PROBLEM_JSON = "application/problem+json"
UNREACHABLE_URL = "postgresql+psycopg://user:s3cret-pw@127.0.0.1:1/nodb"


@pytest.fixture(autouse=True)
def _no_ambient_database_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(DATABASE_URL_ENV, raising=False)
    yield


def _assert_unavailable(response_text: str, status: int) -> None:
    assert status == 503
    assert "s3cret" not in response_text
    assert "psycopg" not in response_text
    assert "127.0.0.1" not in response_text


def test_liveness_returns_ok() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_liveness_does_not_depend_on_readiness() -> None:
    client = TestClient(create_app())  # lifespan not started
    assert client.get("/health/live").status_code == 200


def test_readiness_is_unavailable_before_startup() -> None:
    before = TestClient(create_app()).get("/health/ready")
    assert before.status_code == 503
    assert before.headers["content-type"] == PROBLEM_JSON
    assert before.json() == {
        "type": "about:blank",
        "title": "Service Unavailable",
        "status": 503,
    }


def test_readiness_is_unavailable_without_database_configuration() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.headers["content-type"] == PROBLEM_JSON
        assert client.get("/health/live").status_code == 200


def test_readiness_is_unavailable_with_invalid_database_configuration() -> None:
    with TestClient(create_app(database_url="not a url")) as client:
        response = client.get("/health/ready")
    _assert_unavailable(response.text, response.status_code)


@pytest.mark.parametrize(
    "raw",
    [
        "sqlite:///s3cret.db",
        "postgresql+asyncpg://user:s3cret@127.0.0.1/db",
        "postgresql+psycopg://user:REPLACE_ME@127.0.0.1/db",
        "postgresql+psycopg://user@127.0.0.1/db",
        "postgresql+psycopg://user:s3cret@127.0.0.1:abc/db",
        "postgresql+psycopg://user:s3cret@127.0.0.1:99999/db",
    ],
)
def test_unsupported_database_configuration_stays_live_but_unready(
    raw: str, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(database_url=raw)
    with TestClient(app) as client:
        assert app.state.engine is None
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
    _assert_unavailable(response.text, response.status_code)
    assert "s3cret" not in caplog.text
    assert "REPLACE_ME" not in caplog.text


def test_readiness_fails_fast_and_safely_when_database_unreachable() -> None:
    # psycopg's async mode cannot use the Windows Proactor loop; use a selector
    # loop so this exercises a real refused connection on every platform.
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["loop_factory"] = asyncio.SelectorEventLoop
    app = create_app(database_url=UNREACHABLE_URL)
    with TestClient(app, backend_options=options) as client:
        started = time.monotonic()
        response = client.get("/health/ready")
        elapsed = time.monotonic() - started
        assert client.get("/health/live").status_code == 200
    _assert_unavailable(response.text, response.status_code)
    assert elapsed < 5


def test_database_url_is_read_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DATABASE_URL_ENV, UNREACHABLE_URL)
    app = create_app()
    with TestClient(app) as client:
        assert app.state.engine is not None
        assert client.get("/health/ready").status_code == 503
    assert app.state.engine is None


def test_app_instances_have_independent_state() -> None:
    configured, unconfigured = create_app(database_url=UNREACHABLE_URL), create_app()
    with TestClient(configured), TestClient(unconfigured):
        assert configured.state.engine is not None
        assert unconfigured.state.engine is None


def test_unknown_route_returns_problem_details() -> None:
    response = TestClient(create_app()).get("/does-not-exist?q=<script>")
    assert response.status_code == 404
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
    }
    assert "script" not in response.text


def test_unsupported_method_returns_problem_details_with_allow_header() -> None:
    response = TestClient(create_app()).post("/health/live")
    assert response.status_code == 405
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.headers["allow"] == "GET"
    assert response.json() == {
        "type": "about:blank",
        "title": "Method Not Allowed",
        "status": 405,
    }


def _app_raising(exc: Exception) -> TestClient:
    app = create_app()

    @app.get("/test-only-raise")
    def raise_it() -> None:
        raise exc

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "detail",
    ["secret-token postgresql://u:pw@db/x", {"password": "pw"}, ["pw", "x"]],
)
def test_http_exception_detail_is_never_forwarded(detail: object) -> None:
    client = _app_raising(
        HTTPException(status_code=409, detail=detail, headers={"X-Retry": "1"})
    )
    response = client.get("/test-only-raise")
    assert response.status_code == 409
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.headers["x-retry"] == "1"
    assert response.json() == {
        "type": "about:blank",
        "title": "Conflict",
        "status": 409,
    }
    assert "pw" not in response.text


def test_nonstandard_error_status_omits_title() -> None:
    response = _app_raising(HTTPException(status_code=499)).get("/test-only-raise")
    assert response.status_code == 499
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.json() == {"type": "about:blank", "status": 499}


def test_non_error_status_in_http_exception_becomes_internal_error() -> None:
    response = _app_raising(HTTPException(status_code=302)).get("/test-only-raise")
    assert response.status_code == 500
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
    }


def test_unexpected_error_returns_safe_problem_details() -> None:
    client = _app_raising(RuntimeError(r"secret-token C:\internal\path"))
    response = client.get("/test-only-raise")
    assert response.status_code == 500
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
    }
    assert "secret" not in response.text
    assert "internal" not in response.text


def test_debug_is_disabled() -> None:
    assert create_app().debug is False


def test_openapi_reflects_health_contract() -> None:
    app: FastAPI = create_app()
    schema = TestClient(app).get("/openapi.json").json()

    assert schema["info"]["title"] == "RetailAgent AI"
    assert schema["info"]["version"] == version("retailagent-ai")
    assert set(schema["paths"]) == {"/health/live", "/health/ready"}

    ready = schema["paths"]["/health/ready"]["get"]["responses"]
    assert set(ready["503"]["content"]) == {PROBLEM_JSON}
    problem_schema = ready["503"]["content"][PROBLEM_JSON]["schema"]
    assert problem_schema["title"] == "ProblemDetails"
    assert set(problem_schema["required"]) == {"status"}
    assert "detail" not in problem_schema["properties"]
    live_schema = schema["paths"]["/health/live"]["get"]["responses"]["200"]
    assert "application/json" in live_schema["content"]
