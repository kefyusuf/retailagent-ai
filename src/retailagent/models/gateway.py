"""Single-call model gateway (M3-01): capability, budget, deadline and
response validation around one injected ``ModelAdapter``.

Order of checks for one call:
1. The whole-call deadline starts at gateway entry (absolute, monotonic).
2. Request type, adapter capabilities, model ID, output limit and the
   external-transfer approval; no dispatch if any fails.
3. Token reservation (``estimate_reservation``) against the per-call budget
   and the context window (input plus output); no dispatch if it does not fit.
4. The remaining time is checked; an expired deadline is ``TIMEOUT`` with no
   dispatch.
5. One ``await adapter.generate(request)`` under ``asyncio.timeout_at`` for
   the same deadline. Expiry is ``TIMEOUT``; a ``TimeoutError`` the adapter
   raised itself is ``PROVIDER_TIMEOUT``. External cancellation propagates
   unchanged. No retry, fallback or routing.
6. Metadata and usage validation, usage reconciliation (overrun is
   ``BUDGET_EXCEEDED``; missing usage stays unknown), then strict result
   validation.
7. The deadline is checked again after validation: a result or error produced
   past the deadline is discarded and reported as ``TIMEOUT``.

asyncio cannot interrupt synchronous work: a blocking adapter or validator
delays detection until it yields or returns. The gateway bounds its own work
(schema subset, size and depth caps) and never returns a late result; it does
not enforce a hard CPU deadline.

Metadata: pre-dispatch failures carry none. On success, ``elapsed_seconds``
runs from gateway entry to the end of the adapter call and metadata checks
(before result validation); on errors it runs to the final deadline check. Once dispatched, every error
carries metadata with the reservation, the elapsed time and the cost status;
usage stays ``None`` (``usage_reconciled=False``) unless valid usage was
reported. Untrusted provider identifiers appear only on successful results.

Budget limits: the reservation is a synthetic heuristic (UTF-8 bytes / 4 of
every transmitted field plus fixed overheads plus ``max_output_tokens``). It
is not a tokenizer and is not a proven upper bound for any provider. A local
cap cannot stop a provider from consuming tokens that it later reports; the
overrun is surfaced, not prevented. There is no shared ledger across calls and
no money.
"""

import asyncio
import json
import math
from typing import Any

from pydantic import BaseModel, ValidationError

from retailagent.models.contract import (
    CONTRACT_VERSION,
    MAX_LABEL_LENGTH,
    MAX_TOKENS,
    Capability,
    CostStatus,
    ErrorCode,
    FinishReason,
    ModelAdapter,
    ModelAdapterError,
    ModelCapabilities,
    ModelError,
    ModelRequest,
    ModelResult,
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


def _metadata(
    request: ModelRequest,
    caps: ModelCapabilities,
    reserved: int,
    elapsed: float,
    *,
    finish: FinishReason | None = None,
    usage: Usage | None = None,
    provider_request_id: str | None = None,
    returned_model: str | None = None,
) -> ResponseMetadata:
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
        reserved_tokens=reserved,
        usage_reconciled=usage is not None,
        cost=CostStatus.UNKNOWN
        if caps.external_data_transfer
        else CostStatus.ZERO_OFFLINE,
    )


async def call_model(adapter: ModelAdapter, request: ModelRequest) -> ModelResult:
    """Run exactly one validated model call. Every failure is ``ModelError``."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    if not isinstance(request, ModelRequest):
        raise ModelError(ErrorCode.INVALID_REQUEST)
    deadline = started + request.deadline_seconds
    caps = _check_capabilities(adapter.capabilities, request)
    reserved = estimate_reservation(request)
    if reserved > request.token_budget:
        raise ModelError(ErrorCode.BUDGET_DENIED)
    if reserved > caps.max_context_tokens:  # window covers input and output
        raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)
    if loop.time() >= deadline:
        raise ModelError(ErrorCode.TIMEOUT)  # expired before dispatch

    budget = asyncio.timeout_at(deadline)
    failure: ErrorCode | None = None
    raw: object = None
    try:
        async with budget:
            raw = await adapter.generate(request)
    except TimeoutError:
        failure = ErrorCode.TIMEOUT if budget.expired() else ErrorCode.PROVIDER_TIMEOUT
    except ModelAdapterError as exc:
        failure = exc.code if exc.code in ADAPTER_CODES else ErrorCode.PROVIDER_FAILURE
    except Exception:  # noqa: BLE001 - normalized; provider text never surfaces
        failure = ErrorCode.PROVIDER_FAILURE
    # Raised outside the handler: the provider exception is not kept as context.
    if failure is not None:
        meta = _metadata(request, caps, reserved, loop.time() - started)
        raise ModelError(failure, meta) from None

    usage: Usage | None = None
    outcome: ModelResult | ErrorCode
    try:
        if not isinstance(raw, RawModelResponse):
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        usage = _usage(raw)
        finish = _finish(raw.finish_reason)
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
            reserved,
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
            request, caps, reserved, elapsed, finish=finish_reason, usage=usage
        )
        raise ModelError(outcome, meta) from None
    return outcome
