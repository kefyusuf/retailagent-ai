from importlib.metadata import version

from fastapi import FastAPI
from fastapi.testclient import TestClient

from retailagent.api.app import create_app

PROBLEM_JSON = "application/problem+json"


def test_liveness_returns_ok() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_liveness_does_not_depend_on_readiness() -> None:
    client = TestClient(create_app())  # lifespan not started
    assert client.get("/health/live").status_code == 200


def test_readiness_is_ready_only_while_lifespan_is_running() -> None:
    app = create_app()
    client = TestClient(app)

    before = client.get("/health/ready")
    assert before.status_code == 503
    assert before.headers["content-type"] == PROBLEM_JSON
    assert before.json() == {
        "type": "about:blank",
        "title": "Service Unavailable",
        "status": 503,
    }

    with client:
        during = client.get("/health/ready")
        assert during.status_code == 200
        assert during.headers["content-type"] == "application/json"
        assert during.json() == {"status": "ready"}

    assert client.get("/health/ready").status_code == 503


def test_app_instances_have_independent_readiness() -> None:
    started, idle = create_app(), create_app()
    with TestClient(started) as started_client:
        assert started_client.get("/health/ready").status_code == 200
        assert TestClient(idle).get("/health/ready").status_code == 503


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


def test_unexpected_error_returns_safe_problem_details() -> None:
    app = create_app()

    @app.get("/test-only-boom")
    def boom() -> None:
        raise RuntimeError(r"secret-token C:\internal\path")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/test-only-boom")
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
    assert set(problem_schema["required"]) == {"title", "status"}
    live_schema = schema["paths"]["/health/live"]["get"]["responses"]["200"]
    assert "application/json" in live_schema["content"]
