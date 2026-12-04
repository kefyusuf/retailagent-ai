import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import Body, Depends, FastAPI
from fastapi.testclient import TestClient

from retailagent.api.app import create_app
from retailagent.api.auth import (
    AUTH_RESPONSES,
    Principal,
    authenticated_identity,
    require_permission,
    require_stores,
)
from retailagent.security.authorization import Grant, Permission
from retailagent.security.identity import AccessTokenVerifier, Identity

ISSUER = "https://issuer.test.invalid/"  # matches tests/unit/conftest.py
AUDIENCE = "https://api.retailagent.test.invalid"
TokenFactory = Callable[..., str]
PROBLEM_JSON = "application/problem+json"
JWT_ENV = (
    "RETAILAGENT_JWT_ISSUER",
    "RETAILAGENT_JWT_AUDIENCE",
    "RETAILAGENT_JWT_PUBLIC_KEY_FILE",
)
READ = Permission.INVENTORY_READ


@dataclass(frozen=True)
class InMemoryPolicy:
    """Test-only trusted policy keyed by (issuer, subject)."""

    grants: Mapping[tuple[str, str], Grant]

    def grant_for(self, issuer: str, subject: str) -> Grant | None:
        return self.grants.get((issuer, subject))


POLICY = InMemoryPolicy(
    {
        (ISSUER, "user-123"): Grant(
            permissions=frozenset({READ}), store_ids=frozenset({"store-1", "store-2"})
        ),
        (ISSUER, "user-no-perm"): Grant(
            permissions=frozenset(), store_ids=frozenset({"store-1"})
        ),
    }
)


@pytest.fixture(autouse=True)
def _no_ambient_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*JWT_ENV, "RETAILAGENT_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def verifier(public_key_file: Path) -> AccessTokenVerifier:
    return AccessTokenVerifier.from_pem(
        public_key_file.read_bytes(), issuer=ISSUER, audience=AUDIENCE
    )


def _with_test_routes(app: FastAPI) -> FastAPI:
    """Protected routes that exist only in tests; nothing ships to runtime."""

    @app.get("/test-only/me", responses=AUTH_RESPONSES)
    def me(identity: Identity = Depends(authenticated_identity)) -> dict[str, str]:
        return {"subject": identity.subject}

    @app.get("/test-only/stores/{store_id}/inventory", responses=AUTH_RESPONSES)
    def read_store(
        store_id: str, principal: Principal = Depends(require_permission(READ))
    ) -> dict[str, str]:
        require_stores(principal, [store_id])
        return {"store_id": store_id}

    @app.post("/test-only/inventory/batch", responses=AUTH_RESPONSES)
    def read_batch(
        store_ids: list[str] = Body(...),
        principal: Principal = Depends(require_permission(READ)),
    ) -> dict[str, int]:
        require_stores(principal, store_ids)
        return {"count": len(store_ids)}

    return app


def _client(verifier: AccessTokenVerifier, policy: object = POLICY) -> TestClient:
    app = create_app(token_verifier=verifier, authorization_policy=policy)  # type: ignore[arg-type]
    return TestClient(_with_test_routes(app))


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _assert_problem(response: object, status: int) -> None:
    assert response.status_code == status  # type: ignore[attr-defined]
    assert response.headers["content-type"] == PROBLEM_JSON  # type: ignore[attr-defined]
    body = response.json()  # type: ignore[attr-defined]
    assert body["status"] == status
    assert body["type"] == "about:blank"


# --- authentication (RFC 6750) ------------------------------------------------


def test_valid_token_is_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    response = _client(verifier).get("/test-only/me", headers=_bearer(issue_token()))
    assert response.status_code == 200
    assert response.json() == {"subject": "user-123"}


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic dXNlcjpwYXNz"}, {"Authorization": "Token abc"}],
    ids=["absent", "basic", "other-scheme"],
)
def test_missing_bearer_credentials_get_challenge_without_error_code(
    verifier: AccessTokenVerifier, headers: dict[str, str]
) -> None:
    response = _client(verifier).get("/test-only/me", headers=headers)
    _assert_problem(response, 401)
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "value", ["Bearer", "Bearer ", "Bearer a b", "Bearer\ttoken"], ids=repr
)
def test_malformed_bearer_header_is_invalid_request(
    verifier: AccessTokenVerifier, value: str
) -> None:
    response = _client(verifier).get("/test-only/me", headers={"Authorization": value})
    _assert_problem(response, 400)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_request"'


def test_duplicate_authorization_headers_are_invalid_request(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    token = issue_token()
    client = _client(verifier)
    response = client.get(
        "/test-only/me",
        headers=[
            ("Authorization", f"Bearer {token}"),
            ("Authorization", f"Bearer {token}"),
        ],
    )
    _assert_problem(response, 400)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_request"'


def test_token_in_query_or_body_is_not_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    token = issue_token()
    client = _client(verifier)
    _assert_problem(client.get(f"/test-only/me?access_token={token}"), 401)
    response = client.post("/test-only/inventory/batch", data={"access_token": token})
    assert response.status_code in (401, 422)
    assert response.status_code != 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "https://other.invalid"},
        {"iss": "https://evil.invalid/"},
        {"exp": 1},
        {"headers": {"typ": "JWT"}},
    ],
    ids=["audience", "issuer", "expired", "id-token-type"],
)
def test_invalid_token_gets_invalid_token_challenge(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    overrides: dict[str, object],
) -> None:
    response = _client(verifier).get(
        "/test-only/me", headers=_bearer(issue_token(**overrides))
    )
    _assert_problem(response, 401)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'


def test_forged_token_gets_invalid_token(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, other_signing_key: object
) -> None:
    response = _client(verifier).get(
        "/test-only/me", headers=_bearer(issue_token(key=other_signing_key))
    )
    _assert_problem(response, 401)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'


# --- authorization --------------------------------------------------------------


def test_granted_store_is_readable(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    response = _client(verifier).get(
        "/test-only/stores/store-1/inventory", headers=_bearer(issue_token())
    )
    assert response.status_code == 200
    assert response.json() == {"store_id": "store-1"}


def test_token_without_required_scope_gets_insufficient_scope(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    response = _client(verifier).get(
        "/test-only/stores/store-1/inventory", headers=_bearer(issue_token(scope="x"))
    )
    _assert_problem(response, 403)
    assert response.headers["www-authenticate"] == (
        'Bearer error="insufficient_scope", scope="inventory:read"'
    )


@pytest.mark.parametrize(
    ("subject", "store"),
    [
        ("user-123", "store-3"),
        ("user-123", "store-10"),
        ("user-123", "does-not-exist"),
        ("user-no-perm", "store-1"),
        ("unknown-user", "store-1"),
    ],
)
def test_server_side_denials_are_indistinguishable(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, subject: str, store: str
) -> None:
    response = _client(verifier).get(
        f"/test-only/stores/{store}/inventory",
        headers=_bearer(issue_token(sub=subject)),
    )
    _assert_problem(response, 403)
    assert response.json() == {
        "type": "about:blank",
        "title": "Forbidden",
        "status": 403,
    }
    assert "www-authenticate" not in response.headers
    assert store not in response.text


def test_same_subject_from_other_issuer_has_no_grant(
    public_key_file: Path, issue_token: TokenFactory
) -> None:
    other_issuer = "https://other-issuer.test.invalid/"
    verifier = AccessTokenVerifier.from_pem(
        public_key_file.read_bytes(), issuer=other_issuer, audience=AUDIENCE
    )
    response = _client(verifier).get(
        "/test-only/stores/store-1/inventory",
        headers=_bearer(issue_token(iss=other_issuer)),
    )
    _assert_problem(response, 403)


@pytest.mark.parametrize(
    ("store_ids", "status"),
    [
        (["store-1", "store-2"], 200),
        (["store-1", "store-3"], 403),
        ([], 403),
    ],
)
def test_batch_requires_every_store(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    store_ids: list[str],
    status: int,
) -> None:
    response = _client(verifier).post(
        "/test-only/inventory/batch", json=store_ids, headers=_bearer(issue_token())
    )
    assert response.status_code == status


def test_role_claims_and_identity_headers_do_not_escalate(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    token = issue_token(
        sub="unknown-user",
        roles=["admin"],
        store_ids=["store-3"],
        scope="inventory:read admin",
    )
    headers = {
        **_bearer(token),
        "X-User": "user-123",
        "X-Role": "admin",
        "X-Store-Id": "store-3",
        "X-Forwarded-User": "user-123",
    }
    response = _client(verifier).get(
        "/test-only/stores/store-3/inventory?user=user-123&role=admin", headers=headers
    )
    _assert_problem(response, 403)


# --- defaults and configuration --------------------------------------------------


def test_default_factory_without_issuer_config_never_authenticates(
    issue_token: TokenFactory,
) -> None:
    client = TestClient(_with_test_routes(create_app()))
    for path in ("/test-only/me", "/test-only/stores/store-1/inventory"):
        response = client.get(path, headers=_bearer(issue_token()))
        _assert_problem(response, 503)
        assert "www-authenticate" not in response.headers


def test_default_policy_denies_valid_tokens(
    monkeypatch: pytest.MonkeyPatch, public_key_file: Path, issue_token: TokenFactory
) -> None:
    monkeypatch.setenv("RETAILAGENT_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("RETAILAGENT_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("RETAILAGENT_JWT_PUBLIC_KEY_FILE", str(public_key_file))
    client = TestClient(_with_test_routes(create_app()))
    token = issue_token()
    assert client.get("/test-only/me", headers=_bearer(token)).status_code == 200
    _assert_problem(
        client.get("/test-only/stores/store-1/inventory", headers=_bearer(token)), 403
    )


def test_invalid_issuer_config_fails_closed_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    issue_token: TokenFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_key = tmp_path / "bad.pem"
    bad_key.write_text("-----BEGIN PRIVATE KEY-----\nsecretmaterial\n")
    monkeypatch.setenv("RETAILAGENT_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("RETAILAGENT_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("RETAILAGENT_JWT_PUBLIC_KEY_FILE", str(bad_key))
    with caplog.at_level(logging.DEBUG):
        app = create_app()
        response = TestClient(_with_test_routes(app)).get(
            "/test-only/me", headers=_bearer(issue_token())
        )
    _assert_problem(response, 503)
    assert "secretmaterial" not in caplog.text + response.text


def test_errors_and_logs_never_contain_token_or_claims(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _client(verifier)
    tokens = [issue_token(aud="https://other.invalid"), issue_token(sub="unknown-user")]
    with caplog.at_level(logging.DEBUG):
        responses = [
            client.get("/test-only/stores/store-1/inventory", headers=_bearer(t))
            for t in tokens
        ]
    for token, response in zip(tokens, responses, strict=True):
        assert response.status_code in (401, 403)
        for leaked in (
            token,
            token.split(".")[1],
            "unknown-user",
            "retailagent-console",
        ):
            assert leaked not in response.text
            assert leaked not in caplog.text


def test_app_instances_are_independent(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    configured = _client(verifier)
    unconfigured = TestClient(_with_test_routes(create_app()))
    token = issue_token()
    assert configured.get("/test-only/me", headers=_bearer(token)).status_code == 200
    assert unconfigured.get("/test-only/me", headers=_bearer(token)).status_code == 503


def test_health_remains_public_and_runtime_has_no_protected_routes() -> None:
    client = TestClient(create_app())
    assert client.get("/health/live").status_code == 200
    schema = client.get("/openapi.json").json()
    assert set(schema["paths"]) == {"/health/live", "/health/ready"}
    assert "securitySchemes" not in schema.get("components", {})


def test_openapi_documents_bearer_scheme_on_protected_routes(
    verifier: AccessTokenVerifier,
) -> None:
    schema = _client(verifier).get("/openapi.json").json()
    scheme = schema["components"]["securitySchemes"]["BearerAuth"]
    assert scheme == {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    operation = schema["paths"]["/test-only/stores/{store_id}/inventory"]["get"]
    assert operation["security"] == [{"BearerAuth": []}]
    for status in ("401", "403"):
        assert set(operation["responses"][status]["content"]) == {PROBLEM_JSON}


# --- review findings F-M104-01..03 over HTTP ---------------------------------


@pytest.mark.parametrize(
    "overrides",
    [{"iat": -(10**400)}, {"exp": 10**400}, {"scope": "x\tinventory:read"}],
    ids=["huge-iat", "huge-exp", "tab-scope"],
)
def test_malformed_claims_get_invalid_token_without_leakage(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    overrides: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = issue_token(**overrides)
    with caplog.at_level(logging.DEBUG):
        response = _client(verifier).get(
            "/test-only/stores/store-1/inventory", headers=_bearer(token)
        )
    _assert_problem(response, 401)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    for text in (response.text, caplog.text):
        assert token not in text
        assert "user-123" not in text


def test_contradictory_window_gets_invalid_token(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    now = int(time.time())
    response = _client(verifier).get(
        "/test-only/me", headers=_bearer(issue_token(iat=now, exp=now - 5))
    )
    _assert_problem(response, 401)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'


@pytest.mark.parametrize("spaces", [" ", "  ", "    "])
def test_bearer_accepts_one_or_more_ascii_spaces(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, spaces: str
) -> None:
    response = _client(verifier).get(
        "/test-only/me", headers={"Authorization": f"Bearer{spaces}{issue_token()}"}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "suffix",
    [
        " \tTOKEN",
        "\t TOKEN",
        " TOKEN ",
        " TOKEN,TOKEN",
        " TOKEN, Bearer TOKEN",
        " TOKEN TOKEN",
        ' "TOKEN"',
        " =TOKEN",
        " TOKEN=x",
        " TOKEN;x",
    ],
    ids=repr,
)
def test_malformed_bearer_credentials_are_invalid_request(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, suffix: str
) -> None:
    value = "Bearer" + suffix.replace("TOKEN", issue_token())
    response = _client(verifier).get("/test-only/me", headers={"Authorization": value})
    _assert_problem(response, 400)
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_request"'
