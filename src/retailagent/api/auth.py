"""FastAPI bearer-token authentication and authorization dependencies.

Status codes and challenges follow RFC 6750 section 3; bodies are RFC 9457
problem details without token, claim or exception data:

* no bearer credentials: 401, ``WWW-Authenticate: Bearer`` (no error code)
* malformed or duplicated Authorization header: 400 ``invalid_request``
* token fails verification: 401 ``invalid_token``
* token lacks the required scope: 403 ``insufficient_scope``
* server-side policy denies principal, permission or store: plain 403, identical
  for unknown and unauthorized resources
* token verification not configured: 503 (never authenticates)

Only the ``Authorization`` header is read; tokens in query or body are ignored.
"""

import logging
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from retailagent.api.errors import PROBLEM_RESPONSE
from retailagent.security.authorization import (
    AuthorizationPolicy,
    Grant,
    Permission,
    is_authorized,
)
from retailagent.security.identity import (
    AccessTokenVerifier,
    Identity,
    InvalidTokenError,
)

logger = logging.getLogger(__name__)

# Declares the scheme in OpenAPI; header parsing below is done explicitly so
# duplicate and malformed headers are handled per RFC 6750.
bearer_scheme = HTTPBearer(
    auto_error=False, scheme_name="BearerAuth", bearerFormat="JWT"
)

AUTH_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: PROBLEM_RESPONSE for status in (400, 401, 403, 503)
}


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated identity, its server-side grant and the checked permission."""

    identity: Identity
    grant: Grant
    permission: Permission


def _challenge(
    status: HTTPStatus, error: str | None = None, **params: str
) -> HTTPException:
    value = "Bearer"
    attrs = ([f'error="{error}"'] if error else []) + [
        f'{name}="{param}"' for name, param in params.items()
    ]
    if attrs:
        value += " " + ", ".join(attrs)
    return HTTPException(status, headers={"WWW-Authenticate": value})


_BEARER_CREDENTIALS = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr] +([A-Za-z0-9\-._~+/]+=*)")


def _bearer_token(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if not values:
        raise _challenge(HTTPStatus.UNAUTHORIZED)
    if len(values) > 1:
        raise _challenge(HTTPStatus.BAD_REQUEST, "invalid_request")
    value = values[0]
    scheme = value.split(maxsplit=1)[0] if value.strip() else ""
    if scheme.lower() != "bearer":
        raise _challenge(HTTPStatus.UNAUTHORIZED)
    # RFC 6750 section 2.1: credentials = "Bearer" 1*SP b64token
    match = _BEARER_CREDENTIALS.fullmatch(value)
    if match is None:
        raise _challenge(HTTPStatus.BAD_REQUEST, "invalid_request")
    return match.group(1)


def authenticated_identity(
    request: Request,
    _: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> Identity:
    """Verify the bearer access token and return the caller's identity."""
    verifier: AccessTokenVerifier | None = request.app.state.token_verifier
    if verifier is None:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE)
    token = _bearer_token(request)
    try:
        return verifier.verify(token)
    except InvalidTokenError as exc:
        logger.info("Access token rejected (%s).", exc)
        raise _challenge(HTTPStatus.UNAUTHORIZED, "invalid_token") from None


def _forbidden() -> HTTPException:
    return HTTPException(HTTPStatus.FORBIDDEN)


def require_permission(permission: Permission) -> Callable[..., Principal]:
    """Dependency: the token delegates ``permission`` and policy grants it."""

    def dependency(
        request: Request, identity: Identity = Security(authenticated_identity)
    ) -> Principal:
        if permission.value not in identity.scopes:
            raise _challenge(
                HTTPStatus.FORBIDDEN, "insufficient_scope", scope=permission.value
            )
        policy: AuthorizationPolicy = request.app.state.authorization_policy
        grant = policy.grant_for(identity.issuer, identity.subject)
        if grant is None or permission not in grant.permissions:
            raise _forbidden()
        return Principal(identity=identity, grant=grant, permission=permission)

    return dependency


def require_stores(principal: Principal, store_ids: Collection[str]) -> None:
    """Raise 403 unless every store is granted for the principal's permission."""
    if not is_authorized(
        principal.identity, principal.grant, principal.permission, store_ids
    ):
        raise _forbidden()
