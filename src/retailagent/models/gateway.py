"""Single-call model gateway (M3-01): capability, budget, deadline and
response validation around one injected ``ModelAdapter``.

Order of checks for one call:
1. Request type, adapter capabilities, model ID, output limit and the
   external-transfer approval; no dispatch if any fails.
2. Token reservation (``estimate_reservation``) against the per-call budget
   and the context limit; no dispatch if it does not fit.
3. One ``await adapter.generate(request)`` under ``asyncio.timeout_at`` with an
   absolute monotonic deadline. Expiry is ``TIMEOUT``; a ``TimeoutError`` the
   adapter raised itself is ``PROVIDER_TIMEOUT``. External cancellation
   propagates unchanged. No retry, fallback or routing.
4. Metadata and usage validation, a late-response check, usage reconciliation
   (overrun is ``BUDGET_EXCEEDED``; missing usage stays unknown), then strict
   result validation.

Budget limits: the reservation is a synthetic upper-bound heuristic (UTF-8
bytes / 4 plus fixed overheads), not a tokenizer. A local cap cannot stop a
provider from consuming tokens that it later reports; the overrun is surfaced,
not prevented. There is no shared ledger across calls and no money.
"""

import asyncio
import json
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
    """Synthetic upper-bound token reservation (input estimate + max output)."""
    total = REQUEST_OVERHEAD_TOKENS + request.max_output_tokens
    for message in request.messages:
        total += MESSAGE_OVERHEAD_TOKENS + _tokens(message.content)
    schemas = [tool.json_schema() for tool in request.tools]
    if request.output is not None:
        schemas.append(request.output.json_schema())
    for schema in schemas:
        total += _tokens(json.dumps(schema, sort_keys=True, separators=(",", ":")))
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
    except ValueError:
        return None


def _strict_json(text: object) -> object:
    """Standard-library parse with duplicate keys, NaN/Infinity, size and depth
    rejected. Raises ``ModelError(INVALID_RESPONSE)``."""
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_JSON_BYTES:
        raise ModelError(ErrorCode.INVALID_RESPONSE)

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(name: str) -> None:
        raise ValueError("non-finite number")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        raise ModelError(ErrorCode.INVALID_RESPONSE) from None
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ModelError(ErrorCode.INVALID_RESPONSE)
        if isinstance(node, dict):
            stack.extend((child, depth + 1) for child in node.values())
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
        raise ModelError(ErrorCode.INVALID_RESPONSE) from None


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
    ):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    return TextResult(text, metadata)


async def call_model(adapter: ModelAdapter, request: ModelRequest) -> ModelResult:
    """Run exactly one validated model call. Every failure is ``ModelError``."""
    if not isinstance(request, ModelRequest):
        raise ModelError(ErrorCode.INVALID_REQUEST)
    caps = _check_capabilities(adapter.capabilities, request)
    reserved = estimate_reservation(request)
    if reserved > request.token_budget:
        raise ModelError(ErrorCode.BUDGET_DENIED)
    if reserved - request.max_output_tokens > caps.max_context_tokens:
        raise ModelError(ErrorCode.UNSUPPORTED_CAPABILITY)

    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + request.deadline_seconds
    budget = asyncio.timeout_at(deadline)
    try:
        async with budget:
            raw = await adapter.generate(request)
    except TimeoutError:
        code = ErrorCode.TIMEOUT if budget.expired() else ErrorCode.PROVIDER_TIMEOUT
        raise ModelError(code) from None
    except ModelAdapterError as exc:
        code = exc.code if exc.code in ADAPTER_CODES else ErrorCode.PROVIDER_FAILURE
        raise ModelError(code) from None
    except Exception:  # noqa: BLE001 - normalized; provider text never surfaces
        raise ModelError(ErrorCode.PROVIDER_FAILURE) from None
    elapsed = loop.time() - started

    if not isinstance(raw, RawModelResponse):
        raise ModelError(ErrorCode.INVALID_RESPONSE)
    usage = _usage(raw)
    metadata = ResponseMetadata(
        contract_version=CONTRACT_VERSION,
        request_id=request.request_id,
        adapter_id=caps.adapter_id,
        provider_request_id=_optional_label(raw.provider_request_id),
        requested_model=request.model_id,
        returned_model=_optional_label(raw.returned_model),
        finish_reason=_finish(raw.finish_reason),
        elapsed_seconds=elapsed,
        usage=usage,
        reserved_tokens=reserved,
        usage_reconciled=usage is not None,
        cost=CostStatus.UNKNOWN
        if caps.external_data_transfer
        else CostStatus.ZERO_OFFLINE,
    )
    if loop.time() >= deadline:
        raise ModelError(ErrorCode.TIMEOUT, metadata)  # late: result discarded
    if usage is not None and (
        usage.output_tokens > request.max_output_tokens
        or usage.input_tokens + usage.output_tokens > request.token_budget
    ):
        raise ModelError(ErrorCode.BUDGET_EXCEEDED, metadata)
    try:
        return _interpret(raw, request, metadata)
    except ModelError as error:
        raise ModelError(error.code, metadata) from None
