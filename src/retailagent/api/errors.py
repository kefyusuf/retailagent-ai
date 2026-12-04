"""RFC 9457 problem details for HTTP errors."""

from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_JSON = "application/problem+json"


class ProblemDetails(BaseModel):
    """Problem details object (RFC 9457, section 3).

    ``detail`` is deliberately absent: exception text is never forwarded.
    ``title`` is the standard reason phrase and is omitted for status codes
    that have none.
    """

    type: str = "about:blank"
    title: str | None = None
    status: int


# OpenAPI entry for documented problem responses. A ``model`` key would also
# advertise ``application/json``, so the schema is attached to the problem media
# type only.
PROBLEM_RESPONSE: dict[str, Any] = {
    "description": "Problem details (RFC 9457)",
    "content": {PROBLEM_JSON: {"schema": ProblemDetails.model_json_schema()}},
}


def problem_response(
    status: int, *, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """Build an ``about:blank`` problem response for an error status (4xx/5xx)."""
    try:
        title: str | None = HTTPStatus(status).phrase
    except ValueError:
        title = None
    problem = ProblemDetails(title=title, status=status)
    return JSONResponse(
        problem.model_dump(exclude_none=True),
        status_code=status,
        headers=headers,
        media_type=PROBLEM_JSON,
    )


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    if not 400 <= exc.status_code <= 599:
        # A non-error status in an exception is a server bug, not a response.
        return problem_response(HTTPStatus.INTERNAL_SERVER_ERROR)
    return problem_response(exc.status_code, headers=exc.headers)


async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    return problem_response(HTTPStatus.INTERNAL_SERVER_ERROR)


def register_error_handlers(app: FastAPI) -> None:
    """Render HTTP and unexpected errors as problem details."""
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, _unhandled_exception_handler)
