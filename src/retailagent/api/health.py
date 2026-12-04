"""Liveness and readiness probes."""

from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from retailagent.api.errors import PROBLEM_RESPONSE, problem_response

router = APIRouter(prefix="/health", tags=["health"])


class LiveStatus(BaseModel):
    status: Literal["ok"] = "ok"


class ReadyStatus(BaseModel):
    status: Literal["ready"] = "ready"


@router.get("/live")
def live() -> LiveStatus:
    """Report that the process is serving requests."""
    return LiveStatus()


@router.get(
    "/ready",
    response_model=ReadyStatus,
    responses={HTTPStatus.SERVICE_UNAVAILABLE.value: PROBLEM_RESPONSE},
)
def ready(request: Request) -> ReadyStatus | JSONResponse:
    """Report whether application startup has completed."""
    if not request.app.state.ready:
        return problem_response(HTTPStatus.SERVICE_UNAVAILABLE)
    return ReadyStatus()
