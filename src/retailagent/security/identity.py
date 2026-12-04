"""Verified access-token identity (OAuth 2.0 resource server side).

Validates JWT access tokens per the RFC 9068 profile with PyJWT, against a
single explicitly configured issuer, audience and RSA public key. Tokens never
choose the algorithm or the key: RS256 is fixed and key references in the
token header (``jku``, ``x5u``, ``jwk``, ``x5c``) are rejected, never fetched.

Local policy choices (not RFC mandates): ``CLOCK_SKEW_SECONDS``,
``MAX_TOKEN_LIFETIME_SECONDS``, ``MAX_TOKEN_LENGTH`` and the 2048-bit RSA
minimum.
"""

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

ISSUER_ENV = "RETAILAGENT_JWT_ISSUER"
AUDIENCE_ENV = "RETAILAGENT_JWT_AUDIENCE"
PUBLIC_KEY_FILE_ENV = "RETAILAGENT_JWT_PUBLIC_KEY_FILE"

ALGORITHM = "RS256"
ACCESS_TOKEN_TYPES = frozenset({"at+jwt", "application/at+jwt"})
REQUIRED_CLAIMS = ("iss", "exp", "aud", "sub", "client_id", "iat", "jti")
FORBIDDEN_HEADERS = frozenset({"jku", "x5u", "jwk", "x5c", "crit"})
MIN_RSA_KEY_BITS = 2048
MAX_TOKEN_LENGTH = 8192
CLOCK_SKEW_SECONDS = 30
MAX_TOKEN_LIFETIME_SECONDS = 3600
# RFC 6749 section 3.3: scope = scope-token *( SP scope-token ),
# scope-token = 1*( %x21 / %x23-5B / %x5D-7E ). Applied via re.fullmatch.
_SCOPE_TOKEN = r"[\x21\x23-\x5B\x5D-\x7E]+"
SCOPE_SYNTAX = re.compile(rf"{_SCOPE_TOKEN}(?: {_SCOPE_TOKEN})*")


class InvalidTokenError(Exception):
    """The access token is not acceptable. Messages never contain token data."""


class VerifierConfigError(Exception):
    """Issuer, audience or key configuration is unusable."""


@dataclass(frozen=True, slots=True)
class Identity:
    """Authenticated caller. ``(issuer, subject)`` is the identity key.

    Holds no raw token. ``scopes`` are what the token was delegated; they are
    not authority on their own (see ``retailagent.security.authorization``).
    """

    issuer: str
    subject: str
    client_id: str
    scopes: frozenset[str]


def _nonempty_str(claims: dict[str, Any], name: str) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise InvalidTokenError(f"claim {name} must be a non-empty string")
    return value


def _numeric_date(claims: dict[str, Any], name: str) -> float | None:
    value = claims.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidTokenError(f"claim {name} must be a NumericDate")
    try:
        if not math.isfinite(value):
            raise InvalidTokenError(f"claim {name} must be finite")
        return float(value)
    except OverflowError:
        raise InvalidTokenError(f"claim {name} is out of range") from None


class AccessTokenVerifier:
    """Verifies RS256 JWT access tokens from one configured issuer."""

    def __init__(self, key: RSAPublicKey, *, issuer: str, audience: str) -> None:
        if not issuer or not audience:
            raise VerifierConfigError("issuer and audience must be non-empty")
        if key.key_size < MIN_RSA_KEY_BITS:
            raise VerifierConfigError(
                f"RSA key must be at least {MIN_RSA_KEY_BITS} bits"
            )
        self._key = key
        self._issuer = issuer
        self._audience = audience

    @classmethod
    def from_pem(
        cls, pem: bytes, *, issuer: str, audience: str
    ) -> "AccessTokenVerifier":
        try:
            key = load_pem_public_key(pem)
        except (ValueError, TypeError):
            raise VerifierConfigError(
                "public key is not a valid PEM public key"
            ) from None
        if not isinstance(key, RSAPublicKey):
            raise VerifierConfigError("public key must be an RSA key")
        return cls(key, issuer=issuer, audience=audience)

    def verify(self, token: str) -> Identity:
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise InvalidTokenError("token is empty or too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise InvalidTokenError("token header is malformed") from None
        typ = header.get("typ")
        if not isinstance(typ, str) or typ.lower() not in ACCESS_TOKEN_TYPES:
            raise InvalidTokenError("token is not a JWT access token")
        if FORBIDDEN_HEADERS & header.keys():
            raise InvalidTokenError("token header contains an unsupported parameter")
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                self._key,
                algorithms=[ALGORITHM],
                audience=self._audience,
                issuer=self._issuer,
                leeway=CLOCK_SKEW_SECONDS,
                options={
                    "require": list(REQUIRED_CLAIMS),
                    "enforce_minimum_key_length": True,
                },
            )
        except (jwt.PyJWTError, TypeError, ValueError, OverflowError) as exc:
            # PyJWT messages describe the failed check, not token contents.
            raise InvalidTokenError(f"token rejected: {type(exc).__name__}") from None
        return self._identity(claims)

    def _identity(self, claims: dict[str, Any]) -> Identity:
        if claims.get("iss") != self._issuer:  # exact string match, no list
            raise InvalidTokenError("issuer mismatch")
        exp = _numeric_date(claims, "exp")
        iat = _numeric_date(claims, "iat")
        nbf = _numeric_date(claims, "nbf")
        if exp is None or iat is None:
            raise InvalidTokenError("claims exp and iat are required")
        # Skew tolerance applies to the clock, never to the token's own window.
        if exp <= iat or (nbf is not None and nbf >= exp):
            raise InvalidTokenError("token validity window is contradictory")
        if exp - iat > MAX_TOKEN_LIFETIME_SECONDS:
            raise InvalidTokenError("token lifetime exceeds the accepted maximum")
        _nonempty_str(claims, "jti")
        scope = claims.get("scope", "")
        if not isinstance(scope, str):
            raise InvalidTokenError("claim scope must be a string")
        # Missing or explicitly empty scope delegates nothing. Anything else
        # must match RFC 6749 section 3.3 exactly; it is never normalized.
        if scope and not SCOPE_SYNTAX.fullmatch(scope):
            raise InvalidTokenError("claim scope is malformed")
        return Identity(
            issuer=self._issuer,
            subject=_nonempty_str(claims, "sub"),
            client_id=_nonempty_str(claims, "client_id"),
            scopes=frozenset(scope.split(" ")) if scope else frozenset(),
        )


def verifier_from_env() -> AccessTokenVerifier | None:
    """Build the verifier from environment configuration.

    Returns ``None`` when none of the variables is set (authentication not
    configured). Raises ``VerifierConfigError`` for partial or invalid
    configuration. Never falls back to an insecure mode.
    """
    values = {
        name: os.environ.get(name, "").strip()
        for name in (ISSUER_ENV, AUDIENCE_ENV, PUBLIC_KEY_FILE_ENV)
    }
    if not any(values.values()):
        return None
    if not all(values.values()):
        missing = ", ".join(name for name, value in values.items() if not value)
        raise VerifierConfigError(f"incomplete token configuration: {missing} unset")
    try:
        pem = Path(values[PUBLIC_KEY_FILE_ENV]).read_bytes()
    except OSError:
        raise VerifierConfigError("public key file cannot be read") from None
    return AccessTokenVerifier.from_pem(
        pem, issuer=values[ISSUER_ENV], audience=values[AUDIENCE_ENV]
    )
