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
    """Problem details object (RFC 9457, section 3)."""

    type: str = "about:blank"
    title: str
    status: int
    detail: str | None = None


# OpenAPI entry for documented problem responses. A ``model`` key would also
# advertise ``application/json``, so the schema is attached to the problem media
# type only.
PROBLEM_RESPONSE: dict[str, Any] = {
    "description": "Problem details (RFC 9457)",
    "content": {PROBLEM_JSON: {"schema": ProblemDetails.model_json_schema()}},
}


def problem_response(
    status: HTTPStatus,
    *,
    detail: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build a problem details response with a standard ``about:blank`` type."""
    problem = ProblemDetails(title=status.phrase, status=status.value, detail=detail)
    return JSONResponse(
        problem.model_dump(exclude_none=True),
        status_code=status.value,
        headers=headers,
        media_type=PROBLEM_JSON,
    )


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    status = HTTPStatus(exc.status_code)
    # Framework-generated details only repeat the reason phrase; omit them.
    detail: str | None = exc.detail
    if detail == status.phrase:
        detail = None
    return problem_response(status, detail=detail, headers=exc.headers)


async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    return problem_response(HTTPStatus.INTERNAL_SERVER_ERROR)


def register_error_handlers(app: FastAPI) -> None:
    """Render HTTP and unexpected errors as problem details."""
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, _unhandled_exception_handler)
