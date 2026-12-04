import base64
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from retailagent.security.identity import (
    CLOCK_SKEW_SECONDS,
    MAX_TOKEN_LIFETIME_SECONDS,
    AccessTokenVerifier,
    Identity,
    InvalidTokenError,
    VerifierConfigError,
    verifier_from_env,
)

ISSUER = "https://issuer.test.invalid/"  # matches tests/unit/conftest.py
AUDIENCE = "https://api.retailagent.test.invalid"
TokenFactory = Callable[..., str]


@pytest.fixture
def verifier(public_key_file: Path) -> AccessTokenVerifier:
    return AccessTokenVerifier.from_pem(
        public_key_file.read_bytes(), issuer=ISSUER, audience=AUDIENCE
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned(header: dict[str, object], claims: dict[str, object]) -> str:
    return ".".join(
        [_b64(json.dumps(header).encode()), _b64(json.dumps(claims).encode()), ""]
    )


# --- positive -----------------------------------------------------------------


def test_valid_access_token_yields_immutable_identity(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    token = issue_token(scope="inventory:read other:scope")
    identity = verifier.verify(token)
    assert identity == Identity(
        issuer=ISSUER,
        subject="user-123",
        client_id="retailagent-console",
        scopes=frozenset({"inventory:read", "other:scope"}),
    )
    with pytest.raises(AttributeError):
        identity.subject = "someone-else"  # type: ignore[misc]
    assert token not in repr(identity)


@pytest.mark.parametrize("typ", ["at+jwt", "application/at+jwt", "AT+JWT"])
def test_access_token_type_values_are_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, typ: str
) -> None:
    assert verifier.verify(issue_token(headers={"typ": typ})).subject == "user-123"


def test_audience_array_with_membership_is_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    token = issue_token(aud=["https://other.invalid", AUDIENCE])
    assert verifier.verify(token).subject == "user-123"


def test_missing_scope_yields_empty_scopes(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    assert verifier.verify(issue_token(scope=...)).scopes == frozenset()


def test_clock_skew_tolerance_is_bounded(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    now = int(time.time())
    within = issue_token(exp=now - CLOCK_SKEW_SECONDS + 10, iat=now - 100)
    assert verifier.verify(within).subject == "user-123"


# --- negative: token structure and signature -----------------------------------


def _assert_rejected(verifier: AccessTokenVerifier, token: str) -> None:
    with pytest.raises(InvalidTokenError) as info:
        verifier.verify(token)
    message = str(info.value)
    if token:
        assert token not in message
    assert "user-123" not in message


@pytest.mark.parametrize(
    "token", ["", "not-a-jwt", "a.b", "a.b.c", "....", "€.€.€"], ids=repr
)
def test_malformed_tokens_are_rejected(
    verifier: AccessTokenVerifier, token: str
) -> None:
    _assert_rejected(verifier, token)


def test_oversized_token_is_rejected_before_parsing(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    _assert_rejected(verifier, issue_token(padding="x" * 10_000))


def test_tampered_payload_is_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    make_claims: Callable[..., dict[str, Any]],
) -> None:
    header, _, signature = issue_token().split(".")
    forged = _b64(json.dumps(make_claims(sub="admin")).encode())
    _assert_rejected(verifier, f"{header}.{forged}.{signature}")


def test_token_signed_by_untrusted_key_is_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    other_signing_key: rsa.RSAPrivateKey,
) -> None:
    _assert_rejected(verifier, issue_token(key=other_signing_key))


def test_alg_none_is_rejected(
    verifier: AccessTokenVerifier, make_claims: Callable[..., dict[str, Any]]
) -> None:
    _assert_rejected(
        verifier, _unsigned({"alg": "none", "typ": "at+jwt"}, make_claims())
    )


def test_hs256_signed_with_public_key_is_rejected(
    verifier: AccessTokenVerifier,
    signing_key: rsa.RSAPrivateKey,
    make_claims: Callable[..., dict[str, Any]],
    make_public_pem: Callable[[rsa.RSAPrivateKey], bytes],
) -> None:
    import hashlib
    import hmac

    header = _b64(json.dumps({"alg": "HS256", "typ": "at+jwt"}).encode())
    payload = _b64(json.dumps(make_claims()).encode())
    secret = make_public_pem(signing_key)
    mac = hmac.new(secret, f"{header}.{payload}".encode(), hashlib.sha256).digest()
    _assert_rejected(verifier, f"{header}.{payload}.{_b64(mac)}")


@pytest.mark.parametrize("algorithm", ["RS512", "PS256"])
def test_other_rsa_algorithms_are_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, algorithm: str
) -> None:
    _assert_rejected(verifier, issue_token(algorithm=algorithm))


def test_ec_signed_token_is_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    ec_key = ec.generate_private_key(ec.SECP256R1())
    _assert_rejected(verifier, issue_token(key=ec_key, algorithm="ES256"))


@pytest.mark.parametrize("typ", [None, "JWT", "jwt", "id+jwt", "at+jwt2", 1])
def test_wrong_or_missing_type_is_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, typ: object
) -> None:
    _assert_rejected(verifier, issue_token(headers={"typ": typ}))


def test_id_token_is_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    id_token = issue_token(
        headers={"typ": "JWT"}, nonce="n-1", auth_time=int(time.time())
    )
    _assert_rejected(verifier, id_token)


@pytest.mark.parametrize(
    "header",
    [
        {"jku": "https://attacker.invalid/jwks.json"},
        {"x5u": "https://attacker.invalid/cert.pem"},
        {"jwk": {"kty": "RSA", "n": "AQAB", "e": "AQAB"}},
        {"x5c": ["MIIB"]},
        {"crit": ["exp"]},
    ],
    ids=["jku", "x5u", "jwk", "x5c", "crit"],
)
def test_token_supplied_key_references_and_critical_headers_are_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    header: dict[str, object],
) -> None:
    _assert_rejected(verifier, issue_token(headers=header))


# --- negative: claims -----------------------------------------------------------


@pytest.mark.parametrize(
    "claim", ["iss", "aud", "sub", "client_id", "iat", "exp", "jti"]
)
def test_missing_required_claim_is_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, claim: str
) -> None:
    _assert_rejected(verifier, issue_token(**{claim: ...}))


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://issuer.test.invalid"},
        {"iss": "https://evil.invalid/"},
        {"iss": ["https://issuer.test.invalid/"]},
        {"aud": "https://other.invalid"},
        {"aud": ["https://other.invalid"]},
        {"aud": []},
        {"aud": [1]},
        {"aud": 1},
    ],
    ids=repr,
)
def test_wrong_issuer_or_audience_is_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    overrides: dict[str, object],
) -> None:
    _assert_rejected(verifier, issue_token(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"sub": ""},
        {"sub": 123},
        {"sub": None},
        {"client_id": ""},
        {"client_id": ["c"]},
        {"jti": ""},
        {"jti": 1},
        {"scope": ["inventory:read"]},
        {"scope": 1},
        {"exp": True},
        {"exp": "9999999999"},
        {"exp": 1e400},
        {"iat": False},
        {"iat": "0"},
        {"nbf": True},
        {"nbf": "0"},
    ],
    ids=repr,
)
def test_invalid_claim_types_are_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    overrides: dict[str, object],
) -> None:
    _assert_rejected(verifier, issue_token(**overrides))


def test_time_boundaries(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    now = int(time.time())
    skew = CLOCK_SKEW_SECONDS
    _assert_rejected(verifier, issue_token(exp=now - skew - 10, iat=now - 600))
    _assert_rejected(verifier, issue_token(nbf=now + skew + 60))
    _assert_rejected(verifier, issue_token(iat=now + skew + 60, exp=now + 600))
    _assert_rejected(
        verifier, issue_token(iat=now, exp=now + MAX_TOKEN_LIFETIME_SECONDS + 60)
    )
    assert verifier.verify(issue_token(nbf=now - 5)).subject == "user-123"


def test_role_claims_do_not_become_scopes(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    identity = verifier.verify(
        issue_token(scope=..., roles=["admin"], groups=["store-*"], store_ids=["s1"])
    )
    assert identity.scopes == frozenset()


# --- configuration --------------------------------------------------------------


def test_weak_rsa_key_is_rejected_at_configuration(
    make_rsa_key: Callable[[int], rsa.RSAPrivateKey],
    make_public_pem: Callable[[rsa.RSAPrivateKey], bytes],
) -> None:
    with pytest.raises(VerifierConfigError):
        AccessTokenVerifier.from_pem(
            make_public_pem(make_rsa_key(1024)), issuer=ISSUER, audience=AUDIENCE
        )


def test_non_rsa_key_is_rejected_at_configuration() -> None:
    pem = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    with pytest.raises(VerifierConfigError):
        AccessTokenVerifier.from_pem(pem, issuer=ISSUER, audience=AUDIENCE)


def test_private_key_or_garbage_is_rejected_at_configuration(
    signing_key: rsa.RSAPrivateKey,
) -> None:
    private_pem = signing_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    for pem in (private_pem, b"not a key", b""):
        with pytest.raises(VerifierConfigError) as info:
            AccessTokenVerifier.from_pem(pem, issuer=ISSUER, audience=AUDIENCE)
        assert "PRIVATE" not in str(info.value)


@pytest.mark.parametrize(("issuer", "audience"), [("", AUDIENCE), (ISSUER, "")])
def test_empty_issuer_or_audience_is_rejected_at_configuration(
    public_key_file: Path, issuer: str, audience: str
) -> None:
    with pytest.raises(VerifierConfigError):
        AccessTokenVerifier.from_pem(
            public_key_file.read_bytes(), issuer=issuer, audience=audience
        )


ENV_NAMES = (
    "RETAILAGENT_JWT_ISSUER",
    "RETAILAGENT_JWT_AUDIENCE",
    "RETAILAGENT_JWT_PUBLIC_KEY_FILE",
)


def test_verifier_from_env_is_none_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    assert verifier_from_env() is None


def test_partial_or_invalid_env_configuration_is_an_error(
    monkeypatch: pytest.MonkeyPatch, public_key_file: Path, tmp_path: Path
) -> None:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RETAILAGENT_JWT_ISSUER", ISSUER)
    with pytest.raises(VerifierConfigError):
        verifier_from_env()
    monkeypatch.setenv("RETAILAGENT_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("RETAILAGENT_JWT_PUBLIC_KEY_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(VerifierConfigError):
        verifier_from_env()
    monkeypatch.setenv("RETAILAGENT_JWT_PUBLIC_KEY_FILE", str(public_key_file))
    assert isinstance(verifier_from_env(), AccessTokenVerifier)


def test_valid_token_still_verifies_after_rejections(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    # Guards against state leaking between calls (e.g. a mutated options dict).
    _assert_rejected(verifier, issue_token(aud="https://other.invalid"))
    assert verifier.verify(issue_token()).subject == "user-123"


def test_jwt_library_version_is_patched() -> None:
    major, minor = (int(part) for part in jwt.__version__.split(".")[:2])
    assert (major, minor) >= (2, 15)


# --- F-M104-01: NumericDate robustness and coherent validity window ----------

HUGE = 10**400


@pytest.mark.parametrize(
    "overrides",
    [
        {"iat": -HUGE},
        {"nbf": -HUGE},
        {"exp": HUGE},
        {"iat": HUGE},
        {"nbf": None},
    ],
    ids=["huge-negative-iat", "huge-negative-nbf", "huge-exp", "huge-iat", "null-nbf"],
)
def test_out_of_range_numeric_dates_are_rejected(
    verifier: AccessTokenVerifier,
    issue_token: TokenFactory,
    overrides: dict[str, object],
) -> None:
    _assert_rejected(verifier, issue_token(**overrides))


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize("name", ["iat", "nbf", "exp"])
def test_nonfinite_numeric_dates_are_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, name: str, value: float
) -> None:
    _assert_rejected(verifier, issue_token(**{name: value}))


@pytest.mark.parametrize(
    "window",
    [
        {"iat": 0, "exp": 0},
        {"iat": 0, "exp": -10},
        {"nbf": 5, "exp": 5},
        {"nbf": 10, "exp": 5},
    ],
    ids=["exp-equals-iat", "exp-before-iat", "nbf-equals-exp", "nbf-after-exp"],
)
def test_contradictory_validity_windows_are_rejected_within_skew(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, window: dict[str, int]
) -> None:
    now = int(time.time())
    _assert_rejected(verifier, issue_token(**{k: now + v for k, v in window.items()}))


def test_coherent_window_with_nbf_and_float_dates_is_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    now = time.time()
    identity = verifier.verify(issue_token(iat=now, nbf=now, exp=now + 300))
    assert identity.subject == "user-123"


# --- F-M104-02: RFC 6749 section 3.3 scope syntax ----------------------------


def test_multiple_space_delimited_scopes_are_accepted(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    identity = verifier.verify(issue_token(scope="inventory:read other!#~"))
    assert identity.scopes == frozenset({"inventory:read", "other!#~"})


def test_explicit_empty_scope_yields_empty_scopes(
    verifier: AccessTokenVerifier, issue_token: TokenFactory
) -> None:
    assert verifier.verify(issue_token(scope="")).scopes == frozenset()


@pytest.mark.parametrize(
    "scope",
    [
        "other\tinventory:read",
        "other\ninventory:read",
        "other\rinventory:read",
        "other inventory:read",
        "other　inventory:read",
        "other inventory:read",
        "other  inventory:read",
        " inventory:read",
        "inventory:read ",
        " ",
        'inventory:read "x"',
        r"inventory:read a\b",
        "inventory:read café",
        "inventory:read\x00",
    ],
    ids=repr,
)
def test_malformed_scope_strings_are_rejected(
    verifier: AccessTokenVerifier, issue_token: TokenFactory, scope: str
) -> None:
    _assert_rejected(verifier, issue_token(scope=scope))
