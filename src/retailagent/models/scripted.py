"""Deterministic offline scripted model adapter (M3-01).

Test and demo use only: it must be injected explicitly and is never a default
or authenticated runtime provider. Each instance owns its script: steps run in
order, one at a time; exhaustion, an unexpected request or concurrent use
fails closed with a typed error. It improvises nothing, uses no clock, network
or randomness, and never executes tools. An optional ``release`` event lets a
test hold a step open to exercise deadlines and cancellation.
"""

import asyncio
from dataclasses import dataclass

from retailagent.models.contract import (
    ErrorCode,
    ModelAdapterError,
    ModelCapabilities,
    ModelError,
    ModelRequest,
    RawModelResponse,
    RequestMode,
)


@dataclass(frozen=True, slots=True)
class ScriptStep:
    """One scripted result (or exception to raise) with optional expectations.
    ``response`` is deliberately untyped so tests can inject malformed output."""

    response: object
    expect_mode: RequestMode | None = None
    expect_request_id: str | None = None
    release: asyncio.Event | None = None


class ScriptedModel:
    def __init__(
        self, capabilities: ModelCapabilities, steps: tuple[ScriptStep, ...]
    ) -> None:
        if not isinstance(capabilities, ModelCapabilities):
            raise ModelError(ErrorCode.INVALID_REQUEST)
        if not isinstance(steps, tuple) or not all(
            isinstance(step, ScriptStep) for step in steps
        ):
            raise ModelError(ErrorCode.INVALID_REQUEST)
        self._capabilities = capabilities
        self._steps = steps
        self._next = 0
        self._busy = False
        self.calls = 0

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._capabilities

    @property
    def remaining(self) -> int:
        return len(self._steps) - self._next

    async def generate(self, request: ModelRequest) -> RawModelResponse:
        self.calls += 1
        if self._busy:
            raise ModelAdapterError(ErrorCode.SCRIPT_MISMATCH)
        if self._next >= len(self._steps):
            raise ModelAdapterError(ErrorCode.SCRIPT_EXHAUSTED)
        step = self._steps[self._next]
        self._next += 1
        if step.expect_mode is not None and step.expect_mode is not request.mode:
            raise ModelAdapterError(ErrorCode.SCRIPT_MISMATCH)
        if (
            step.expect_request_id is not None
            and step.expect_request_id != request.request_id
        ):
            raise ModelAdapterError(ErrorCode.SCRIPT_MISMATCH)
        if step.release is not None:
            self._busy = True
            try:
                await step.release.wait()
            finally:
                self._busy = False
        if isinstance(step.response, BaseException):
            raise step.response
        return step.response  # type: ignore[return-value]
