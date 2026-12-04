"""Test-only signing fixtures.

Keys are generated per test session with ``cryptography``; no private key is
committed or shipped. Tokens are signed with PyJWT, never hand-built, except
deliberately malformed tokens in negative tests.
"""

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "https://issuer.test.invalid/"
AUDIENCE = "https://api.retailagent.test.invalid"

TokenFactory = Callable[..., str]


def _rsa_key(bits: int = 2048) -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def public_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@pytest.fixture(scope="session")
def make_rsa_key() -> Callable[[int], rsa.RSAPrivateKey]:
    return _rsa_key


@pytest.fixture(scope="session")
def make_public_pem() -> Callable[[rsa.RSAPrivateKey], bytes]:
    return public_pem


@pytest.fixture(scope="session")
def make_claims() -> Callable[..., dict[str, Any]]:
    return base_claims


@pytest.fixture(scope="session")
def signing_key() -> rsa.RSAPrivateKey:
    return _rsa_key()


@pytest.fixture(scope="session")
def other_signing_key() -> rsa.RSAPrivateKey:
    return _rsa_key()


@pytest.fixture
def public_key_file(tmp_path: Path, signing_key: rsa.RSAPrivateKey) -> Path:
    path = tmp_path / "issuer-public.pem"
    path.write_bytes(public_pem(signing_key))
    return path


def base_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "user-123",
        "client_id": "retailagent-console",
        "iat": now,
        "exp": now + 300,
        "jti": "token-1",
        "scope": "inventory:read",
    }
    for name, value in overrides.items():
        if value is ...:
            claims.pop(name, None)
        else:
            claims[name] = value
    return claims


@pytest.fixture
def issue_token(signing_key: rsa.RSAPrivateKey) -> TokenFactory:
    """Sign an RFC 9068 style access token; ``claim=...`` removes a claim."""

    def factory(
        *,
        key: Any = None,
        algorithm: str = "RS256",
        headers: dict[str, Any] | None = None,
        **claims: Any,
    ) -> str:
        header = {"typ": "at+jwt", **(headers or {})}
        # Sign raw JSON with PyJWS so negative tests can carry claim types
        # that jwt.encode would refuse to produce (e.g. a list as "iss").
        payload = json.dumps(base_claims(**claims), separators=(",", ":")).encode()
        return jwt.api_jws.PyJWS().encode(
            payload,
            key if key is not None else signing_key,
            algorithm=algorithm,
            headers=header,
        )

    return factory
