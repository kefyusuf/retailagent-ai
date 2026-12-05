"""Provider-independent model contract, version 1 (M3-01).

Trust boundary
--------------
Trusted (from code and server configuration): ``ModelCapabilities``,
``ToolSpec``/``OutputSpec`` (strict, closed Pydantic models), model ID, limits,
deadline, token budget and the external-transfer approval flag. Untrusted:
message content and everything an adapter returns (``RawModelResponse``),
which the gateway validates before it becomes a ``ModelResult``. Model output
never carries actor, scope or authorization.

Supported subset
----------------
- Roles: ``system`` (trusted local instruction), ``user``, ``assistant`` and
  ``tool`` (a tool result; requires ``tool_call_id``). No streaming, no
  embeddings, no multimodal content.
- Schemas (closed v1 subset, checked at ``ToolSpec``/``OutputSpec``
  construction): a Pydantic v2 model whose own config is ``strict=True`` and
  ``extra="forbid"``, with no custom validators or serializers. Every field
  type is one of ``str``, ``int``, ``float``, ``bool``, a ``Literal`` of
  ``str`` values only (strict mode still coerces ``true``/``1.0`` to a
  numeric literal), another model of this same subset (nested
  configs do not inherit, so each nested model is checked itself),
  ``list[T]`` of a supported ``T``, or ``T | None``. Rejected: ``Any``,
  mappings, other unions, sets, tuples, ``json_schema_extra``, field-level
  overrides (``strict=False``, ``BeforeValidator``, ``PlainValidator``,
  ``SkipValidation``, ``WithJsonSchema`` and any other unlisted metadata) and
  nesting deeper than 8 models, ``default_factory``, and defaults on a model
  whose config does not set ``validate_default=True`` (Pydantic skips default
  validation otherwise, so an invalid default would pass). Classes may not
  define custom schema or validation hooks
  (``__get_pydantic_core_schema__``, ``__get_pydantic_json_schema__``,
  ``model_post_init``, ``model_validate*``, ``model_json_schema``), and the
  generated schema must forbid additional properties at every object level. Field metadata is an allowlist: numeric and
  length constraints, ``pattern``, ``strict=True`` and
  ``allow_inf_nan=False``. The offered
  ``json_schema()`` is generated once by Pydantic from the same model that
  validates the data, is closed (``additionalProperties: false``) at every
  object level, and is at most 8 KiB as canonical JSON; generation failure is
  ``INVALID_REQUEST``. Model JSON is parsed by the standard library first
  (invalid UTF-8, unpaired surrogates in strings or keys, duplicate keys,
  NaN/Infinity and overflowing numbers such as ``1e999`` rejected; size and
  depth bounded), then validated in Pydantic strict *Python* mode. This is
  not a general JSON Schema 2020-12 validator and makes no claim about any
  provider's schema dialect. A validated value is still untrusted input for
  any downstream authorization decision.
- Names: ``ToolSpec.name`` and ``OutputSpec.name`` are *wire* names that
  must fully match ``[a-z][a-z0-9_]{0,63}`` (no trailing newline). Proposed
  naming rule, pending owner approval and not implemented here: the dotted
  names in ``docs/contracts/TOOL-CONTRACT.md`` (``inventory.get_positions``)
  stay the logical names; the wire name replaces each ``.`` with ``__``
  (``inventory__get_positions``), and logical segments never contain ``__``,
  so the mapping is deterministic and reversible. The registry that applies
  it belongs to M3-02.
- Text: every string the request carries must be valid UTF-8 (no unpaired
  surrogates); the whole request is at most 256 KiB as UTF-8.
- Results: ``TextResult``, ``StructuredResult`` or ``ToolCallsResult``. Every
  failure is a ``ModelError`` with a typed ``ErrorCode``; there is no
  discriminated error result. ``retryable`` is advisory: nothing retries.

Errors carry fixed messages and optional ``ResponseMetadata``; they never
include prompts, model output, provider error text or secrets, and they are
raised outside the handler so the provider exception is neither chained nor
kept as ``__context__``. This is a claim about the public error projection
(``str``, ``repr``, ``metadata``, ``ResponseMetadata.log_fields()``) only: do
not serialize tracebacks or frame locals.
"""

import copy
import json
import math
import re
import types
from collections.abc import Awaitable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import (
    Any,
    Literal,
    Protocol,
    Union,
    get_args,
    get_origin,
    runtime_checkable,
)

from pydantic import BaseModel
from pydantic.types import AllowInfNan, Strict

CONTRACT_VERSION = 1
MAX_ID_LENGTH = 64
MAX_LABEL_LENGTH = 128
MAX_MESSAGES = 64
MAX_MESSAGE_CHARS = 32_000
MAX_REQUEST_CHARS = 256_000
MAX_TOOLS = 16
MAX_DESCRIPTION_CHARS = 1_024
MAX_TOKENS = 10**9
MAX_OUTPUT_TOKENS = 1_000_000
MAX_DEADLINE_SECONDS = 120.0
MAX_SCHEMA_BYTES = 8_192
MAX_REQUEST_BYTES = 262_144
MAX_SCHEMA_NESTING = 8
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")  # used with fullmatch only


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Capability(StrEnum):
    TEXT = "text"
    TOOL_CALLING = "tool_calling"
    STRUCTURED_OUTPUT = "structured_output"
    STREAMING = "streaming"  # declared for completeness; not supported in v1


class RequestMode(StrEnum):
    TEXT = "text"
    STRUCTURED = "structured"
    TOOLS = "tools"


class FinishReason(StrEnum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    REFUSAL = "refusal"
    ERROR = "error"


class CostStatus(StrEnum):
    ZERO_OFFLINE = "zero_offline"  # offline adapter: no provider was paid
    UNKNOWN = "unknown"  # never reported as zero
    ESTIMATED = "estimated"


class ErrorCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    DATA_TRANSFER_NOT_APPROVED = "data_transfer_not_approved"
    BUDGET_DENIED = "budget_denied"
    BUDGET_EXCEEDED = "budget_exceeded"
    TIMEOUT = "timeout"
    PROVIDER_TIMEOUT = "provider_timeout"
    RATE_LIMITED = "rate_limited"
    TRANSIENT = "transient"
    INVALID_RESPONSE = "invalid_response"
    REFUSED = "refused"
    TRUNCATED = "truncated"
    PROVIDER_FAILURE = "provider_failure"
    SCRIPT_EXHAUSTED = "script_exhausted"
    SCRIPT_MISMATCH = "script_mismatch"


RETRYABLE = frozenset(
    {
        ErrorCode.TIMEOUT,
        ErrorCode.PROVIDER_TIMEOUT,
        ErrorCode.RATE_LIMITED,
        ErrorCode.TRANSIENT,
    }
)
_MESSAGES = {
    ErrorCode.INVALID_REQUEST: "the model request is invalid",
    ErrorCode.UNSUPPORTED_CAPABILITY: "the adapter does not support this request",
    ErrorCode.DATA_TRANSFER_NOT_APPROVED: "external data transfer is not approved",
    ErrorCode.BUDGET_DENIED: "the token reservation exceeds the call budget",
    ErrorCode.BUDGET_EXCEEDED: "reported usage exceeds the call budget",
    ErrorCode.TIMEOUT: "the call deadline expired",
    ErrorCode.PROVIDER_TIMEOUT: "the provider reported a timeout",
    ErrorCode.RATE_LIMITED: "the provider rate-limited the call",
    ErrorCode.TRANSIENT: "the provider reported a transient failure",
    ErrorCode.INVALID_RESPONSE: "the model response failed validation",
    ErrorCode.REFUSED: "the model refused",
    ErrorCode.TRUNCATED: "the model output was truncated",
    ErrorCode.PROVIDER_FAILURE: "the provider call failed",
    ErrorCode.SCRIPT_EXHAUSTED: "the scripted model has no step left",
    ErrorCode.SCRIPT_MISMATCH: "the request does not match the scripted step",
}


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class ResponseMetadata:
    """Validated metadata. ``usage`` is ``None`` when unknown (never zero);
    ``usage_reconciled`` is true only when reported usage was checked.

    ``provider_request_id`` and ``returned_model`` come from the provider: they
    are length- and printability-checked but untrusted, set only on successful
    results, hidden from ``repr`` and excluded from ``log_fields()``. Error
    metadata never carries them."""

    contract_version: int
    request_id: str
    adapter_id: str
    provider_request_id: str | None = field(repr=False)
    requested_model: str
    returned_model: str | None = field(repr=False)
    finish_reason: FinishReason | None
    elapsed_seconds: float
    usage: Usage | None
    reserved_tokens: int
    usage_reconciled: bool
    cost: CostStatus
    input_count_dispatched: bool = False
    inference_dispatched: bool = False
    estimated_cost_microusd: int | None = None
    counted_input_tokens: int | None = None

    def log_fields(self) -> dict[str, object]:
        """Safe-to-log projection: trusted and gateway-computed fields only."""
        usage = self.usage
        return {
            "contract_version": self.contract_version,
            "request_id": self.request_id,
            "adapter_id": self.adapter_id,
            "requested_model": self.requested_model,
            "finish_reason": None
            if self.finish_reason is None
            else str(self.finish_reason),
            "elapsed_seconds": self.elapsed_seconds,
            "input_tokens": None if usage is None else usage.input_tokens,
            "output_tokens": None if usage is None else usage.output_tokens,
            "reserved_tokens": self.reserved_tokens,
            "usage_reconciled": self.usage_reconciled,
            "cost": str(self.cost),
            "input_count_dispatched": self.input_count_dispatched,
            "inference_dispatched": self.inference_dispatched,
            "estimated_cost_microusd": self.estimated_cost_microusd,
            "counted_input_tokens": self.counted_input_tokens,
        }


class ModelError(Exception):
    """Every gateway failure. The message is fixed per code (no payload)."""

    def __init__(
        self, code: ErrorCode, metadata: ResponseMetadata | None = None
    ) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.retryable = code in RETRYABLE
        self.metadata = metadata

    def __repr__(self) -> str:
        return f"ModelError(code={self.code.value!r}, retryable={self.retryable})"


class ModelAdapterError(Exception):
    """Typed failure an adapter may raise; anything else is a provider failure."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


def _invalid() -> ModelError:
    return ModelError(ErrorCode.INVALID_REQUEST)


def is_utf8(value: str) -> bool:
    """True if ``value`` encodes as UTF-8 (no unpaired surrogates)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _identifier(value: object, limit: int = MAX_ID_LENGTH) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or value != value.strip()
        or not value.isprintable()
        or not is_utf8(value)
    ):
        raise _invalid()
    return value


def _name(value: object) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise _invalid()
    return value


def _count(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _invalid()
    return value


_SCALARS = (str, int, float, bool)
# ``annotated_types`` constraint classes, matched by name so the contract does
# not import Pydantic's transitive dependency directly.
_CONSTRAINTS = frozenset({"Gt", "Ge", "Lt", "Le", "MultipleOf", "MinLen", "MaxLen"})


def _supported_metadata(item: object) -> bool:
    """Allowlist: numeric/length constraints, ``Strict(True)``,
    ``AllowInfNan(False)`` and a ``pattern``. Anything else (validators,
    ``SkipValidation``, ``WithJsonSchema``, ``Strict(False)``) is rejected."""
    kind = type(item)
    if kind.__module__ == "annotated_types" and kind.__name__ in _CONSTRAINTS:
        return True
    if isinstance(item, Strict):
        return item.strict is True
    if isinstance(item, AllowInfNan):
        return item.allow_inf_nan is False
    # Pydantic wraps ``Field(pattern=...)`` in a private general-metadata
    # class; accept it only when ``pattern`` is all it carries.
    values = getattr(item, "__dict__", None)
    return (
        type(item).__module__.startswith("pydantic.")
        and isinstance(values, dict)
        and set(values) == {"pattern"}
        and isinstance(values["pattern"], str)
    )


def _supported_type(annotation: object, depth: int) -> bool:
    if annotation in _SCALARS:
        return True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _supported_model(annotation, depth + 1)
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Literal:  # strict mode still coerces numeric/bool literals
        return all(type(a) is str for a in args)
    if origin is list and len(args) == 1:
        return _supported_type(args[0], depth)
    if origin in (Union, types.UnionType):
        rest = [a for a in args if a is not type(None)]
        return len(args) == 2 and len(rest) == 1 and _supported_type(rest[0], depth)
    return False


def _supported_model(schema: type[BaseModel], depth: int) -> bool:
    if depth > MAX_SCHEMA_NESTING:
        return False
    config = schema.model_config
    if (
        config.get("strict") is not True
        or config.get("extra") != "forbid"
        or config.get("json_schema_extra") is not None
    ):
        return False
    # Custom schema or validation hooks can reopen the subset; reject them.
    for klass in schema.__mro__[: schema.__mro__.index(BaseModel)]:
        if _HOOKS & set(vars(klass)):
            return False
    has_default = False
    decorators = schema.__pydantic_decorators__
    if any(
        (
            decorators.validators,
            decorators.field_validators,
            decorators.root_validators,
            decorators.field_serializers,
            decorators.model_serializers,
            decorators.model_validators,
            decorators.computed_fields,
        )
    ):
        return False
    for info in schema.model_fields.values():
        if info.json_schema_extra is not None or info.default_factory is not None:
            return False
        if not info.is_required():
            has_default = True
            if info.validate_default is False:
                return False
        if not all(_supported_metadata(m) for m in info.metadata):
            return False
        if not _supported_type(info.annotation, depth):
            return False
    # Pydantic does not validate defaults unless asked; require it.
    return not has_default or config.get("validate_default") is True


_HOOKS = frozenset(
    {
        "__get_pydantic_core_schema__",
        "__get_pydantic_json_schema__",
        "model_post_init",
        "model_validate",
        "model_validate_json",
        "model_validate_strings",
        "model_json_schema",
    }
)


def _closed_schema(node: object) -> bool:
    """Every object in the generated schema forbids additional properties."""
    if isinstance(node, list):
        return all(_closed_schema(item) for item in node)
    if not isinstance(node, dict):
        return True
    if (node.get("type") == "object" or "properties" in node) and node.get(
        "additionalProperties"
    ) is not False:
        return False
    return all(_closed_schema(value) for value in node.values())


def _strict_model(schema: object) -> tuple[type[BaseModel], dict[str, Any], int]:
    """Check the closed v1 subset; return the model, its offered JSON Schema
    and the schema's canonical UTF-8 size."""
    if not (isinstance(schema, type) and issubclass(schema, BaseModel)):
        raise _invalid()
    try:
        supported = _supported_model(schema, 1)
        generated = schema.model_json_schema()
        supported = supported and _closed_schema(generated)
        size = len(canonical_json(generated).encode("utf-8"))
    except Exception:  # noqa: BLE001 - trusted code failed; normalized
        supported = False
    if not supported:
        raise _invalid()
    if size > MAX_SCHEMA_BYTES:
        raise _invalid()
    return schema, generated, size


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class Message:
    """Plain value; validated as part of ``ModelRequest``."""

    role: Role
    content: str
    tool_call_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Trusted tool description offered to the model. Never executed here."""

    name: str
    description: str
    arguments: type[BaseModel]
    _schema: dict[str, Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _name(self.name)
        _identifier(self.description, MAX_DESCRIPTION_CHARS)
        _, schema, _ = _strict_model(self.arguments)
        object.__setattr__(self, "_schema", schema)

    def json_schema(self) -> dict[str, Any]:
        return copy.deepcopy(self._schema)


@dataclass(frozen=True, slots=True)
class OutputSpec:
    name: str
    schema: type[BaseModel]
    _schema: dict[str, Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _name(self.name)
        _, schema, _ = _strict_model(self.schema)
        object.__setattr__(self, "_schema", schema)

    def json_schema(self) -> dict[str, Any]:
        return copy.deepcopy(self._schema)


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    """Declared by the adapter (trusted code). Callers cannot override it."""

    adapter_id: str
    model_id: str
    capabilities: frozenset[Capability]
    max_context_tokens: int
    max_output_tokens: int
    external_data_transfer: bool

    def __post_init__(self) -> None:
        _identifier(self.adapter_id)
        _identifier(self.model_id, MAX_LABEL_LENGTH)
        caps = self.capabilities
        if not isinstance(caps, frozenset) or not caps:
            raise _invalid()
        if not all(isinstance(c, Capability) for c in caps):
            raise _invalid()
        if Capability.STREAMING in caps:  # no streaming support in v1
            raise _invalid()
        _count(self.max_context_tokens, 1, MAX_TOKENS)
        _count(self.max_output_tokens, 1, MAX_OUTPUT_TOKENS)
        if type(self.external_data_transfer) is not bool:
            raise _invalid()


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """One model call. Invalid values raise ``ModelError(INVALID_REQUEST)``."""

    request_id: str
    model_id: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    output: OutputSpec | None = None
    max_output_tokens: int = 256
    token_budget: int = 4096
    deadline_seconds: float = 10.0
    external_transfer_approved: bool = False

    def __post_init__(self) -> None:
        _identifier(self.request_id)
        _identifier(self.model_id, MAX_LABEL_LENGTH)
        messages = self.messages
        if not isinstance(messages, tuple) or not 1 <= len(messages) <= MAX_MESSAGES:
            raise _invalid()
        total = 0
        for message in messages:
            if not isinstance(message, Message) or not isinstance(message.role, Role):
                raise _invalid()
            content = message.content
            if (
                not isinstance(content, str)
                or not 1 <= len(content) <= MAX_MESSAGE_CHARS
                or not is_utf8(content)
            ):
                raise _invalid()
            total += len(content)
            if (message.role is Role.TOOL) != (message.tool_call_id is not None):
                raise _invalid()
            if message.tool_call_id is not None:
                _identifier(message.tool_call_id)
        if total > MAX_REQUEST_CHARS:
            raise _invalid()
        tools = self.tools
        if not isinstance(tools, tuple) or len(tools) > MAX_TOOLS:
            raise _invalid()
        if not all(isinstance(t, ToolSpec) for t in tools):
            raise _invalid()
        if len({t.name for t in tools}) != len(tools):
            raise _invalid()
        if self.output is not None and not isinstance(self.output, OutputSpec):
            raise _invalid()
        if self.output is not None and tools:
            raise _invalid()  # one mode per call in v1
        _count(self.max_output_tokens, 1, MAX_OUTPUT_TOKENS)
        _count(self.token_budget, 1, MAX_TOKENS)
        deadline = self.deadline_seconds
        if (
            type(deadline) not in (int, float)
            # Range first: exact comparison, no float conversion of huge ints.
            or not 0 < deadline <= MAX_DEADLINE_SECONDS
            or not math.isfinite(deadline)
        ):
            raise _invalid()
        if type(self.external_transfer_approved) is not bool:
            raise _invalid()
        if request_bytes(self) > MAX_REQUEST_BYTES:
            raise _invalid()

    @property
    def mode(self) -> RequestMode:
        if self.output is not None:
            return RequestMode.STRUCTURED
        if self.tools:
            return RequestMode.TOOLS
        return RequestMode.TEXT


def transmitted_parts(request: ModelRequest) -> list[str]:
    """Every semantic field an adapter may transmit, as canonical strings:
    per message its role, content and tool-call ID; per tool its name,
    description and schema; the output name and schema. Used for the size
    limit and for the synthetic reservation."""
    parts: list[str] = []
    for message in request.messages:
        parts.append(
            canonical_json([str(message.role), message.content, message.tool_call_id])
        )
    for tool in request.tools:
        parts.append(canonical_json([tool.name, tool.description, tool.json_schema()]))
    if request.output is not None:
        parts.append(
            canonical_json([request.output.name, request.output.json_schema()])
        )
    return parts


def request_bytes(request: ModelRequest) -> int:
    return sum(len(part.encode("utf-8")) for part in transmitted_parts(request))


@dataclass(frozen=True, slots=True)
class RawToolCall:
    """Untrusted tool request as normalized by an adapter."""

    call_id: str
    name: str
    arguments_json: str


@dataclass(frozen=True, slots=True)
class RawModelResponse:
    """Untrusted adapter output; every field is validated by the gateway."""

    finish_reason: FinishReason | str
    text: str | None = None
    structured_json: str | None = None
    tool_calls: tuple[RawToolCall, ...] = ()
    provider_request_id: str | None = None
    returned_model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    pricing_verified: bool = False


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Validated request to call an offered tool. Not an authorization."""

    call_id: str
    name: str
    arguments: BaseModel


@dataclass(frozen=True, slots=True)
class TextResult:
    text: str
    metadata: ResponseMetadata


@dataclass(frozen=True, slots=True)
class StructuredResult:
    value: BaseModel
    metadata: ResponseMetadata


@dataclass(frozen=True, slots=True)
class ToolCallsResult:
    calls: tuple[ToolCall, ...]
    metadata: ResponseMetadata


ModelResult = TextResult | StructuredResult | ToolCallsResult


class ModelAdapter(Protocol):
    """Provider port. Adapters keep SDK types inside and never execute tools."""

    @property
    def capabilities(self) -> ModelCapabilities: ...

    def generate(self, request: ModelRequest) -> Awaitable[RawModelResponse]: ...


class PreparedModelCall(Protocol):
    """One payload and its provider-specific accounting policy."""

    @property
    def max_input_tokens(self) -> int: ...

    @property
    def max_cost_microusd(self) -> int: ...

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> int: ...

    def count_input(self) -> Awaitable[int]: ...

    def generate(self) -> Awaitable[RawModelResponse]: ...


@runtime_checkable
class CountedModelAdapter(Protocol):
    """Provider port for adapters with exact pre-inference input counting."""

    @property
    def capabilities(self) -> ModelCapabilities: ...

    def prepare(self, request: ModelRequest) -> PreparedModelCall: ...
