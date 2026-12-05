"""Provider-neutral validation, accounting, and deadline for one model call.

Offline adapters use the local reservation estimate. Counted adapters prepare
one provider payload, count its input, and generate only after the token,
context, and monetary checks pass. Both I/O phases share the same absolute
deadline. Cancellation propagates and neither phase is retried.

The gateway validates reported usage before interpreting model output and
checks the deadline again before returning. Metadata distinguishes count and
inference attempts; an attempted request may end with unknown usage or cost.
The deadline is cooperative and a local cost estimate cannot cap provider bills.
"""

import asyncio
import json
import math
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from retailagent.models.contract import (
    CONTRACT_VERSION,
    MAX_LABEL_LENGTH,
    MAX_TOKENS,
    Capability,
    CostStatus,
    CountedModelAdapter,
    ErrorCode,
    FinishReason,
    ModelAdapter,
    ModelAdapterError,
    ModelCapabilities,
    ModelError,
    ModelRequest,
    ModelResult,
    PreparedModelCall,
    RawModelResponse,
    RawToolCall,
    RequestMode,
    ResponseMetadata,
    StructuredResult,
    TextResult,
    ToolCall,
    ToolCallsResult,
    Usage,
    is_utf8,
    transmitted_parts,
)

MAX_TOOL_CALLS = 8
MAX_JSON_BYTES = 16_384
MAX_JSON_DEPTH = 16
MAX_TEXT_CHARS = 64_000
MAX_CALL_ID_LENGTH = 64
MESSAGE_OVERHEAD_TOKENS = 4
REQUEST_OVERHEAD_TOKENS = 8
BYTES_PER_TOKEN = 4
ADAPTER_CODES = frozenset(
    {
        ErrorCode.RATE_LIMITED,
        ErrorCode.TRANSIENT,
        ErrorCode.PROVIDER_TIMEOUT,
        ErrorCode.SCRIPT_EXHAUSTED,
        ErrorCode.SCRIPT_MISMATCH,
        ErrorCode.INVALID_RESPONSE,
        ErrorCode.UNSUPPORTED_CAPABILITY,
        ErrorCode.BUDGET_DENIED,
        ErrorCode.DATA_TRANSFER_NOT_APPROVED,
    }
)


def _tokens(text: str) -> int:
    return -(-len(text.encode("utf-8")) // BYTES_PER_TOKEN)


def estimate_reservation(request: ModelRequest) -> int:
    """Synthetic token reservation: every transmitted field (roles, content,
    tool-call IDs, tool names, descriptions and schemas, output name and
    schema) as UTF-8 bytes / 4, plus fixed overheads, plus max output."""
    total = REQUEST_OVERHEAD_TOKENS + request.max_output_tokens
    for part in transmitted_parts(request):
        total += MESSAGE_OVERHEAD_TOKENS + _tokens(part)
    return total


def _check_capabilities(caps: object, request: ModelRequest) -> ModelCapabilities:
    if not isinstance(caps, ModelCapabilities):
        raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)
    required = {
        RequestMode.TEXT: Capability.TEXT,
        RequestMode.STRUCTURED: Capability.STRUCTURED_OUTPUT,
        RequestMode.TOOLS: Capability.TOOL_CALLING,
    }[request.mode]
    if (
        required not in caps.capabilities
        or request.model_id != caps.model_id
        or request.max_output_tokens > caps.max_output_tokens
    ):
        raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)
    if caps.external_data_transfer and not request.external_transfer_approved:
        raise ModelError(ErrorCode.DATA_TRANSFER_NOT_APPROVED)
    return caps


def _optional_label(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_LABEL_LENGTH
        or value != value.strip()
        or not value.isprintable()
        or not is_utf8(value)
    ):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    return value


def _usage(raw: RawModelResponse) -> Usage | None:
    values = (raw.input_tokens, raw.output_tokens)
    if values == (None, None):
        return None
    if not all(type(v) is int and 0 <= v <= MAX_TOKENS for v in values):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    return Usage(input_tokens=values[0], output_tokens=values[1])  # type: ignore[arg-type]


def _finish(value: object) -> FinishReason | None:
    try:
        return FinishReason(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None


def _parse_json(text: str) -> object:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(name: str) -> None:
        raise ValueError("non-finite number")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def _strict_json(text: object) -> object:
    """Standard-library parse with invalid UTF-8, unpaired surrogates,
    duplicate keys, nonfinite numbers, size and depth rejected. Raises
    ``ModelError(INVALID_RESPONSE)``."""
    if (
        not isinstance(text, str)
        or len(text) > MAX_JSON_BYTES  # cheap character bound first
        or not is_utf8(text)
        or len(text.encode("utf-8")) > MAX_JSON_BYTES
    ):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    parsed = True
    try:
        value = _parse_json(text)
    except (ValueError, RecursionError):
        parsed = False  # raised below, outside the handler: no __context__
    if not parsed:
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        if isinstance(node, str):
            if not is_utf8(node):  # escaped unpaired surrogate
                raise ModelError(ErrorCode.INVALID_RESPONSE)
        elif isinstance(node, float):
            if not math.isfinite(node):  # e.g. 1e999 decodes to inf
                raise ModelError(ErrorCode.INVALID_RESPONSE)
        elif isinstance(node, dict):
            for key, child in node.items():
                if not is_utf8(key):
                    raise ModelError(ErrorCode.INVALID_RESPONSE)
                stack.append((child, depth + 1))
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in node)
    return value


def _validated(schema: type[BaseModel], text: object) -> BaseModel:
    value = _strict_json(text)
    if not isinstance(value, dict):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    try:
        return schema.model_validate(value, strict=True)
    except ValidationError:
        pass
    raise ModelError(ErrorCode.INVALID_RESPONSE)


def _tool_calls(raw: object, request: ModelRequest) -> tuple[ToolCall, ...]:
    if not isinstance(raw, tuple) or not 1 <= len(raw) <= MAX_TOOL_CALLS:
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    offered = {tool.name: tool for tool in request.tools}
    seen: set[str] = set()
    calls = []
    for item in raw:
        if not isinstance(item, RawToolCall):
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        call_id = item.call_id
        if (
            not isinstance(call_id, str)
            or not 1 <= len(call_id) <= MAX_CALL_ID_LENGTH
            or call_id != call_id.strip()
            or not call_id.isprintable()
            or not is_utf8(call_id)
            or call_id in seen
        ):
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        seen.add(call_id)
        spec = offered.get(item.name) if isinstance(item.name, str) else None
        if spec is None:
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        arguments = _validated(spec.arguments, item.arguments_json)
        calls.append(ToolCall(call_id=call_id, name=spec.name, arguments=arguments))
    return tuple(calls)


def _interpret(
    raw: RawModelResponse, request: ModelRequest, metadata: ResponseMetadata
) -> ModelResult:
    finish = metadata.finish_reason
    if finish is None or not isinstance(raw.tool_calls, tuple):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    if finish is not FinishReason.TOOL_CALLS and raw.tool_calls:
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    if finish is FinishReason.REFUSAL:
        raise ModelError(ErrorCode.REFUSED)
    if finish is FinishReason.LENGTH:
        raise ModelError(ErrorCode.TRUNCATED)
    if finish is FinishReason.ERROR:
        raise ModelError(ErrorCode.PROVIDER_FAILURE)
    if finish is FinishReason.TOOL_CALLS:
        if (
            request.mode is not RequestMode.TOOLS
            or raw.text is not None
            or raw.structured_json is not None
        ):
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        return ToolCallsResult(_tool_calls(raw.tool_calls, request), metadata)
    if request.output is not None:  # STOP in structured mode
        if raw.text is not None:
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        value = _validated(request.output.schema, raw.structured_json)
        return StructuredResult(value, metadata)
    text = raw.text
    if (
        raw.structured_json is not None
        or not isinstance(text, str)
        or not 1 <= len(text) <= MAX_TEXT_CHARS
        or not is_utf8(text)
    ):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    return TextResult(text, metadata)


@dataclass
class _Dispatch:
    reserved: int = 0
    counted_input_tokens: int | None = None
    input_count_dispatched: bool = False
    inference_dispatched: bool = False
    estimated_cost_microusd: int | None = None


async def _generate_counted(
    prepared: PreparedModelCall,
    request: ModelRequest,
    caps: ModelCapabilities,
    dispatch: _Dispatch,
    deadline: float,
) -> RawModelResponse:
    loop = asyncio.get_running_loop()
    if loop.time() >= deadline:
        raise ModelError(ErrorCode.TIMEOUT)
    dispatch.input_count_dispatched = True
    counted = await prepared.count_input()
    if type(counted) is not int or not 0 <= counted <= MAX_TOKENS:
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    dispatch.counted_input_tokens = counted
    reserved = counted + request.max_output_tokens
    if (
        counted > prepared.max_input_tokens
        or reserved > request.token_budget
        or prepared.estimate_cost(counted, request.max_output_tokens)
        > prepared.max_cost_microusd
    ):
        raise ModelError(ErrorCode.BUDGET_DENIED)
    if reserved > caps.max_context_tokens:
        raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)
    dispatch.reserved = reserved
    if loop.time() >= deadline:
        raise ModelError(ErrorCode.TIMEOUT)
    dispatch.inference_dispatched = True
    return await prepared.generate()


def _metadata(
    request: ModelRequest,
    caps: ModelCapabilities,
    dispatch: _Dispatch,
    elapsed: float,
    *,
    finish: FinishReason | None = None,
    usage: Usage | None = None,
    provider_request_id: str | None = None,
    returned_model: str | None = None,
) -> ResponseMetadata:
    cost = (
        CostStatus.UNKNOWN if caps.external_data_transfer else CostStatus.ZERO_OFFLINE
    )
    if dispatch.estimated_cost_microusd is not None:
        cost = CostStatus.ESTIMATED
    return ResponseMetadata(
        contract_version=CONTRACT_VERSION,
        request_id=request.request_id,
        adapter_id=caps.adapter_id,
        provider_request_id=provider_request_id,
        requested_model=request.model_id,
        returned_model=returned_model,
        finish_reason=finish,
        elapsed_seconds=elapsed,
        usage=usage,
        reserved_tokens=dispatch.reserved,
        usage_reconciled=usage is not None,
        cost=cost,
        input_count_dispatched=dispatch.input_count_dispatched,
        inference_dispatched=dispatch.inference_dispatched,
        estimated_cost_microusd=dispatch.estimated_cost_microusd,
        counted_input_tokens=dispatch.counted_input_tokens,
    )


async def call_model(
    adapter: ModelAdapter | CountedModelAdapter, request: ModelRequest
) -> ModelResult:
    """Run exactly one validated model call. Every failure is ``ModelError``."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    if not isinstance(request, ModelRequest):
        raise ModelError(ErrorCode.INVALID_REQUEST)
    deadline = started + request.deadline_seconds
    caps = _check_capabilities(adapter.capabilities, request)
    dispatch = _Dispatch()
    if loop.time() >= deadline:
        raise ModelError(ErrorCode.TIMEOUT)  # expired before dispatch

    budget = asyncio.timeout_at(deadline)
    failure: ErrorCode | None = None
    raw: object = None
    prepared: PreparedModelCall | None = None
    try:
        async with budget:
            if isinstance(adapter, CountedModelAdapter):
                prepared = adapter.prepare(request)
                raw = await _generate_counted(
                    prepared, request, caps, dispatch, deadline
                )
            else:
                reserved = estimate_reservation(request)
                if reserved > request.token_budget:
                    raise ModelError(ErrorCode.BUDGET_DENIED)
                if reserved > caps.max_context_tokens:
                    raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)
                if loop.time() >= deadline:
                    raise ModelError(ErrorCode.TIMEOUT)
                dispatch.reserved = reserved
                dispatch.inference_dispatched = True
                raw = await adapter.generate(request)
    except TimeoutError:
        failure = ErrorCode.TIMEOUT if budget.expired() else ErrorCode.PROVIDER_TIMEOUT
    except ModelError as exc:
        failure = exc.code
    except ModelAdapterError as exc:
        failure = exc.code if exc.code in ADAPTER_CODES else ErrorCode.PROVIDER_FAILURE
    except Exception:  # noqa: BLE001 - normalized; provider text never surfaces
        failure = ErrorCode.PROVIDER_FAILURE
    # Raised outside the handler: the provider exception is not kept as context.
    if failure is not None:
        elapsed = loop.time() - started
        if started + elapsed >= deadline:
            failure = ErrorCode.TIMEOUT
        meta = (
            _metadata(request, caps, dispatch, elapsed)
            if dispatch.input_count_dispatched or dispatch.inference_dispatched
            else None
        )
        raise ModelError(failure, meta) from None

    usage: Usage | None = None
    outcome: ModelResult | ErrorCode
    try:
        if not isinstance(raw, RawModelResponse):
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        usage = _usage(raw)
        finish = _finish(raw.finish_reason)
        if prepared is not None:
            if usage is not None and raw.pricing_verified is True:
                dispatch.estimated_cost_microusd = prepared.estimate_cost(
                    usage.input_tokens, usage.output_tokens
                )
            if usage is not None and (
                usage.input_tokens > prepared.max_input_tokens
                or (
                    dispatch.estimated_cost_microusd is not None
                    and dispatch.estimated_cost_microusd > prepared.max_cost_microusd
                )
            ):
                raise ModelError(ErrorCode.BUDGET_EXCEEDED)
            if finish in (FinishReason.STOP, FinishReason.TOOL_CALLS) and (
                usage is None or dispatch.estimated_cost_microusd is None
            ):
                raise ModelError(ErrorCode.INVALID_RESPONSE)
        ids = (
            _optional_label(raw.provider_request_id),
            _optional_label(raw.returned_model),
        )
        if usage is not None and (
            usage.output_tokens > request.max_output_tokens
            or usage.input_tokens + usage.output_tokens > request.token_budget
            or usage.input_tokens + usage.output_tokens > caps.max_context_tokens
        ):
            raise ModelError(ErrorCode.BUDGET_EXCEEDED)
        meta = _metadata(
            request,
            caps,
            dispatch,
            loop.time() - started,
            finish=finish,
            usage=usage,
            provider_request_id=ids[0],
            returned_model=ids[1],
        )
        outcome = _interpret(raw, request, meta)
    except ModelError as error:
        outcome = error.code

    finished = loop.time()  # one clock read for the late check and elapsed
    elapsed = finished - started
    if finished >= deadline:  # late result or error: discarded
        outcome = ErrorCode.TIMEOUT
    if isinstance(outcome, ErrorCode):
        finish_reason = _finish(getattr(raw, "finish_reason", None))
        meta = _metadata(
            request, caps, dispatch, elapsed, finish=finish_reason, usage=usage
        )
        raise ModelError(outcome, meta) from None
    return outcome
