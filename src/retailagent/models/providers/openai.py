"""OpenAI Responses adapter for the approved GPT-5.4 mini snapshot."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

from httpx2 import AsyncBaseTransport, Response, TimeoutException, TransportError
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncAPIResponse,
    AsyncOpenAI,
    DefaultAsyncHttpxClient,
    RateLimitError,
)

from retailagent.models.contract import (
    Capability,
    ErrorCode,
    FinishReason,
    Message,
    ModelAdapterError,
    ModelCapabilities,
    ModelRequest,
    RawModelResponse,
    RawToolCall,
    RequestMode,
    Role,
)

MODEL_ID = "gpt-5.4-mini-2026-03-17"
BASE_URL = "https://api.openai.com/v1"
MAX_INPUT_TOKENS = 4_000
MAX_OUTPUT_TOKENS = 512
MAX_DEADLINE_SECONDS = 30
MAX_COST_MICROUSD = 5_304
MAX_RESPONSE_BYTES = 256 * 1024
_CAPABILITIES = ModelCapabilities(
    "openai-responses",
    MODEL_ID,
    frozenset({Capability.TEXT, Capability.TOOL_CALLING, Capability.STRUCTURED_OUTPUT}),
    400_000,
    MAX_OUTPUT_TOKENS,
    external_data_transfer=True,
)

# Accept a conservative subset of the documented strict dialect. Keep constraints
# from the local contract intact, including catalogue patterns and length bounds.
_SCHEMA_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "$defs",
        "$ref",
        "anyOf",
        "items",
        "enum",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
    }
)


def _check_schema(node: dict[str, Any]) -> None:
    # These two catalogue patterns already express their complete ASCII length
    # bounds. Other length keywords are not in the documented provider dialect.
    lengths = {key: node[key] for key in ("minLength", "maxLength") if key in node}
    if (
        node.get("pattern") == r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
        and lengths == {"maxLength": 64}
    ) or (
        node.get("pattern") == r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
        and lengths == {"minLength": 10, "maxLength": 10}
    ):
        for key in lengths:
            del node[key]
    if type(node.get("const")) is str and "enum" not in node:
        node["enum"] = [node.pop("const")]
    if not node.keys() <= _SCHEMA_KEYS:
        raise ModelAdapterError(ErrorCode.UNSUPPORTED_CAPABILITY)
    if node.get("type") == "object":
        if (
            node.get("additionalProperties") is not False
            or set(node.get("required", ())) != node["properties"].keys()
        ):
            raise ModelAdapterError(ErrorCode.UNSUPPORTED_CAPABILITY)
        for value in node["properties"].values():
            _check_schema(value)
    for value in node.get("$defs", {}).values():
        _check_schema(value)
    for value in node.get("anyOf", ()):
        _check_schema(value)
    if "items" in node:
        _check_schema(node["items"])


def _message(message: Message) -> dict[str, str]:
    if message.role is Role.TOOL:
        raise ModelAdapterError(ErrorCode.UNSUPPORTED_CAPABILITY)
    return {"role": message.role.value, "content": message.content}


def _payload(request: ModelRequest) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": MODEL_ID,
        "input": [_message(message) for message in request.messages],
        "reasoning": {"effort": "none"},
        "parallel_tool_calls": False,
        "truncation": "disabled",
    }
    if request.output is not None:
        schema = request.output.json_schema()
        _check_schema(schema)
        body["text"] = {
            "format": {
                "type": "json_schema",
                "name": request.output.name,
                "schema": schema,
                "strict": True,
            }
        }
    if request.tools:
        tools = []
        for tool in request.tools:
            schema = tool.json_schema()
            _check_schema(schema)
            tools.append(
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": schema,
                    "strict": True,
                }
            )
        body["tools"] = tools
        body["tool_choice"] = "auto"
    return body


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _reject_constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


async def _read_json(response: AsyncAPIResponse[Any]) -> dict[str, Any]:
    data = bytearray()
    async for chunk in response.iter_bytes(chunk_size=8_192):
        if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ModelAdapterError(ErrorCode.INVALID_RESPONSE)
        data.extend(chunk)
    try:
        body = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if isinstance(body, dict):
            return body
    except (ValueError, RecursionError):
        pass
    raise ModelAdapterError(ErrorCode.INVALID_RESPONSE)


async def _screen_response(response: Response) -> None:
    # The SDK otherwise buffers non-success bodies to build an exception.
    status = response.status_code
    if not 200 <= status < 300:
        code = (
            ErrorCode.RATE_LIMITED
            if status == 429
            else ErrorCode.TRANSIENT
            if status >= 500
            else ErrorCode.PROVIDER_FAILURE
        )
        raise ModelAdapterError(code)
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ModelAdapterError(ErrorCode.INVALID_RESPONSE)


def _output(
    body: dict[str, Any], mode: RequestMode
) -> tuple[FinishReason | str, str | None, tuple[RawToolCall, ...]]:
    invalid = ("invalid", None, ())
    status = body.get("status")
    if body.get("object") != "response" or body.get("model") != MODEL_ID:
        return invalid
    if status in ("failed", "cancelled"):
        return FinishReason.ERROR, None, ()
    if status == "incomplete":
        details = body.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        if reason == "max_output_tokens":
            return FinishReason.LENGTH, None, ()
        if reason == "content_filter":
            return FinishReason.REFUSAL, None, ()
        return invalid
    output = body.get("output")
    if (
        status != "completed"
        or body.get("parallel_tool_calls") is not False
        or body.get("error") is not None
        or body.get("incomplete_details") is not None
        or not isinstance(output, list)
        or len(output) != 1
        or not isinstance(output[0], dict)
    ):
        return invalid
    item = output[0]
    if item.get("type") == "function_call" and mode is RequestMode.TOOLS:
        if (
            item.get("status") not in (None, "completed")
            or item.get("async") not in (None, False)
            or item.get("namespace") is not None
            or item.get("caller") not in (None, {"type": "direct"})
        ):
            return invalid
        call_id, name, arguments = (
            item.get(key) for key in ("call_id", "name", "arguments")
        )
        if (
            isinstance(call_id, str)
            and isinstance(name, str)
            and isinstance(arguments, str)
        ):
            return (
                FinishReason.TOOL_CALLS,
                None,
                (RawToolCall(call_id, name, arguments),),
            )
        return invalid
    if (
        item.get("type") != "message"
        or item.get("role") != "assistant"
        or item.get("status") != "completed"
        or item.get("phase") not in (None, "final_answer")
    ):
        return invalid
    content = item.get("content")
    if (
        not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
    ):
        return invalid
    part = content[0]
    if part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
        return FinishReason.REFUSAL, None, ()
    text = part.get("text")
    if (
        part.get("type") == "output_text"
        and isinstance(text, str)
        and not part.get("annotations")
    ):
        return FinishReason.STOP, text, ()
    return invalid


def _normalize(
    body: dict[str, Any], request_id: str | None, mode: RequestMode
) -> RawModelResponse:
    finish, text, calls = _output(body, mode)
    usage = body.get("usage")
    input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    if (
        type(input_tokens) is int
        and type(output_tokens) is int
        and (type(total) is not int or total != input_tokens + output_tokens)
    ):
        finish = "invalid"
    return RawModelResponse(
        finish,
        text=text if mode is not RequestMode.STRUCTURED else None,
        structured_json=text if mode is RequestMode.STRUCTURED else None,
        tool_calls=calls,
        provider_request_id=request_id,
        returned_model=MODEL_ID,
        pricing_verified=(
            body.get("model") == MODEL_ID and body.get("service_tier") == "default"
        ),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


@dataclass(frozen=True, slots=True)
class _ResponsesCall:
    _client: AsyncOpenAI = field(repr=False)
    _body: dict[str, Any] = field(repr=False)
    _mode: RequestMode
    _max_output_tokens: int
    max_cost_microusd: int
    max_input_tokens: int = MAX_INPUT_TOKENS

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> int:
        # USD 0.75 / 1M input tokens and USD 4.50 / 1M output tokens.
        # Round up to the nearest microdollar. Cached input is charged at full rate.
        return (3 * input_tokens + 18 * output_tokens + 3) // 4

    async def count_input(self) -> int:
        body, _ = await self._request(inference=False)
        value = body.get("input_tokens")
        if body.get("object") != "response.input_tokens" or type(value) is not int:
            raise ModelAdapterError(ErrorCode.INVALID_RESPONSE)
        return value

    async def generate(self) -> RawModelResponse:
        body, request_id = await self._request(inference=True)
        return _normalize(body, request_id, self._mode)

    async def _request(self, *, inference: bool) -> tuple[dict[str, Any], str | None]:
        responses = self._client.responses
        if inference:
            exchange = responses.with_streaming_response.create(
                **self._body,
                max_output_tokens=self._max_output_tokens,
                store=False,
                stream=False,
                background=False,
                service_tier="default",
            )
        else:
            exchange = responses.input_tokens.with_streaming_response.count(
                **self._body
            )
        try:
            async with exchange as response:
                return await _read_json(response), response.headers.get("x-request-id")
        except (APITimeoutError, TimeoutException):
            code = ErrorCode.PROVIDER_TIMEOUT
        except RateLimitError:
            code = ErrorCode.RATE_LIMITED
        except APIConnectionError as exc:
            if isinstance(exc.__cause__, ModelAdapterError):
                code = exc.__cause__.code
            else:
                code = ErrorCode.TRANSIENT
        except TransportError:
            code = ErrorCode.TRANSIENT
        except APIStatusError as exc:
            code = (
                ErrorCode.TRANSIENT
                if exc.status_code >= 500
                else ErrorCode.PROVIDER_FAILURE
            )
        raise ModelAdapterError(code)


class OpenAIAdapter:
    """Explicitly composed provider adapter. Use only through the model gateway."""

    capabilities = _CAPABILITIES

    def __init__(
        self,
        api_key: str,
        *,
        max_cost_microusd: int,
        transport: AsyncBaseTransport | None = None,
    ) -> None:
        if (
            type(api_key) is not str
            or not api_key
            or len(api_key) > 512
            or not api_key.isascii()
            or not api_key.isprintable()
            or any(char.isspace() for char in api_key)
            or type(max_cost_microusd) is not int
            or not 1 <= max_cost_microusd <= MAX_COST_MICROUSD
            or "OPENAI_CUSTOM_HEADERS" in os.environ
        ):
            raise ModelAdapterError(ErrorCode.UNSUPPORTED_CAPABILITY)
        self._max_cost_microusd = max_cost_microusd
        # SDK debug logging includes raw request data. This process uses metadata only.
        logging.getLogger("openai._base_client").disabled = True
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=BASE_URL,
            max_retries=0,
            timeout=MAX_DEADLINE_SECONDS,
            organization="",
            project="",
            admin_api_key="",
            webhook_secret="",
            default_headers={"Accept-Encoding": "identity"},
            http_client=DefaultAsyncHttpxClient(
                trust_env=False,
                follow_redirects=False,
                transport=transport,
                event_hooks={"response": [_screen_response]},
            ),
        )

    def prepare(self, request: ModelRequest) -> _ResponsesCall:
        if (
            request.model_id != MODEL_ID
            or not 16 <= request.max_output_tokens <= MAX_OUTPUT_TOKENS
            or request.deadline_seconds > MAX_DEADLINE_SECONDS
            or self._client.is_closed()
        ):
            raise ModelAdapterError(ErrorCode.UNSUPPORTED_CAPABILITY)
        if request.external_transfer_approved is not True:
            raise ModelAdapterError(ErrorCode.DATA_TRANSFER_NOT_APPROVED)
        return _ResponsesCall(
            self._client,
            _payload(request),
            request.mode,
            request.max_output_tokens,
            self._max_cost_microusd,
        )

    async def __aenter__(self) -> OpenAIAdapter:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.close()
