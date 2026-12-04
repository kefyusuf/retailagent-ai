"""Single-call tool dispatcher (M3-02).

Pipeline for one untrusted ``ToolCall`` (no loop, batch, retry or fallback):

1. The whole-call deadline starts at entry: ``min(deadline_seconds, tool
   timeout)``, at most 10 s. Trusted context (identity, policy, offered set,
   step ID, deadline) is checked first: ``INVALID_CONTEXT``.
2. The wire name resolves through the trusted registry and must be offered:
   ``UNKNOWN_TOOL`` otherwise. Logical names, unknown names and D2/D3 tools
   never resolve.
3. Argument snapshot: the arguments must be an instance of exactly the
   registered input model with exactly its field names (no extra entries from
   ``model_copy(update=...)``), every value a plain ``str``. The plain values
   are size- and UTF-8-checked and validated again in strict mode into a
   fresh instance; dates are parsed and their window must not overflow.
   Authorization and execution both use only that fresh instance:
   ``INVALID_ARGUMENTS``.
4. Authorization: the grant is fetched for the exact ``(issuer, subject)``;
   every required permission must be both delegated by the token and granted,
   for every resource location (default deny; a policy exception denies).
   ``inventory.simulate_transfer`` uses the whole granted store set as its
   donor scope, at most 32 locations, never anything from arguments:
   ``DENIED``. Nothing is read before this point.
5. The remaining time is checked, then the handler runs once under
   ``asyncio.timeout_at``. Expiry is ``TIMEOUT``; a missing authorized record
   is ``NOT_FOUND``; anything else is ``DEPENDENCY_FAILURE``. Cancellation
   propagates unchanged.
6. The plain handler output passes a bounded preflight (node count, depth,
   collection width before enqueueing, aggregate UTF-8 budget, 128-bit
   integers), then its raw canonical JSON must fit 64 KiB; only then is it
   validated in strict mode against
   the registered output schema and checked for scope and domain invariants:
   ``INVALID_RESULT``.
7. The grant is fetched again; if the call is no longer authorized with the
   same scope the result is withheld (``DENIED``). This narrows, but does not
   close, the window for revocation during a call.
8. The deadline is checked again; a late result is ``TIMEOUT``.

asyncio cannot interrupt blocking synchronous work; a blocking backend only
delays detection. Errors are raised outside exception handlers, so backend
exceptions are neither chained nor kept as ``__context__``.

Evidence (``ToolEvidence``) is minimal and redacted: the trusted step ID,
logical tool and version, status, whether the backend was invoked, duration,
a SHA-256 digest of the validated output in a project-defined canonical JSON
encoding (``retailagent-canonical-json-v1``: sorted keys, no whitespace,
UTF-8; not RFC 8785), and source versions. It never holds arguments, the
model's call ID, SQL or exception text. It is returned, not persisted.
"""

import asyncio
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from retailagent.models.contract import ToolCall, is_utf8
from retailagent.security.authorization import (
    AuthorizationPolicy,
    Grant,
    is_authorized,
)
from retailagent.security.identity import Identity
from retailagent.tools.naming import MAX_WIRE_LENGTH, ToolNameError, logical_name
from retailagent.tools.registry import ToolDefinition, ToolRegistry

MAX_SCOPE_LOCATIONS = 32
MAX_INPUT_BYTES = 16_384
MAX_OUTPUT_BYTES = 65_536
MAX_DISPATCH_SECONDS = 10.0
MAX_STEP_ID_LENGTH = 64
MAX_RESULT_DEPTH = 8
MAX_RESULT_NODES = 4_096
# Generous: the largest catalogue value is a 14-row BIGINT total (67 bits).
MAX_RESULT_INT_BITS = 128
DIGEST_ENCODING = "retailagent-canonical-json-v1"
# Dates whose 14-day history window and 7-day horizon stay representable.
MIN_AS_OF = date.min + timedelta(days=14)
MAX_AS_OF = date.max - timedelta(days=6)


class ToolErrorCode(StrEnum):
    INVALID_CONTEXT = "invalid_context"
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    TIMEOUT = "timeout"
    INVALID_RESULT = "invalid_result"
    DEPENDENCY_FAILURE = "dependency_failure"


_MESSAGES = {
    ToolErrorCode.INVALID_CONTEXT: "the dispatch context is invalid",
    ToolErrorCode.UNKNOWN_TOOL: "the tool is unknown or not offered",
    ToolErrorCode.INVALID_ARGUMENTS: "the tool arguments are invalid",
    ToolErrorCode.DENIED: "the tool call is not authorized",
    ToolErrorCode.NOT_FOUND: "the requested record was not found",
    ToolErrorCode.TIMEOUT: "the tool deadline expired",
    ToolErrorCode.INVALID_RESULT: "the tool result failed validation",
    ToolErrorCode.DEPENDENCY_FAILURE: "the tool backend failed",
}


class ToolDataNotFound(Exception):
    """An authorized record does not exist (raised by a backend)."""


@dataclass(frozen=True, slots=True)
class ToolEvidence:
    """Redacted per-call evidence. Safe to log through ``log_fields()``."""

    step_id: str
    tool: str | None
    version: int | None
    status: str
    dispatched: bool
    duration_seconds: float
    result_digest: str | None
    source_versions: tuple[str, ...]

    def log_fields(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "tool": self.tool,
            "version": self.version,
            "status": self.status,
            "dispatched": self.dispatched,
            "duration_seconds": self.duration_seconds,
            "result_digest": self.result_digest,
            "digest_encoding": DIGEST_ENCODING,
            "source_versions": list(self.source_versions),
        }


class ToolError(Exception):
    """Every dispatch failure. The message is fixed per code (no payload)."""

    def __init__(
        self, code: ToolErrorCode, evidence: ToolEvidence | None = None
    ) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.evidence = evidence

    def __repr__(self) -> str:
        return f"ToolError(code={self.code.value!r})"


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Validated output. The data is untrusted input for any next model step."""

    tool: str
    version: int
    output: BaseModel
    evidence: ToolEvidence


def _canonical(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _wire(name: object) -> bool:
    """Exact, bounded, canonical wire name (checked before any set lookup)."""
    if type(name) is not str or len(name) > MAX_WIRE_LENGTH:
        return False
    try:
        logical_name(name)
    except ToolNameError:
        return False
    return True


def _plain_result(value: object) -> bool:
    """Bounded plain JSON data: exact ``dict`` (str keys), ``list``, ``str``
    (valid UTF-8), ``int`` (at most 128 bits), ``bool`` or ``None``; no
    floats, tuples, models or other objects. Iterative, so cycles and deep
    nesting are rejected without recursion. A collection is rejected before
    its children are enqueued if they exceed the remaining node allowance,
    and every key and value is charged against one aggregate UTF-8 budget of
    ``MAX_OUTPUT_BYTES`` (a lower bound of the canonical size) before it is
    encoded. The exact raw canonical size is checked afterwards."""
    stack: list[tuple[object, int]] = [(value, 1)]
    nodes = 0
    budget = MAX_OUTPUT_BYTES

    def charge(text: str, overhead: int) -> bool:
        nonlocal budget
        if len(text) + overhead > budget or not is_utf8(text):  # chars <= bytes
            return False
        budget -= len(text.encode("utf-8")) + overhead
        return budget >= 0

    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_RESULT_NODES or depth > MAX_RESULT_DEPTH:
            return False
        kind = type(node)
        if kind is str:
            if not charge(node, 2):  # type: ignore[arg-type]
                return False
        elif kind is dict or kind is list:
            width = len(node)  # type: ignore[arg-type]
            budget -= 2 + width  # brackets and separators
            if width > MAX_RESULT_NODES - nodes - len(stack) or budget < 0:
                return False  # before any child is enqueued
            if kind is dict:
                for key, child in node.items():  # type: ignore[attr-defined]
                    if type(key) is not str or len(key) > 64 or not charge(key, 2):
                        return False
                    stack.append((child, depth + 1))
            else:
                stack.extend((child, depth + 1) for child in node)  # type: ignore[attr-defined]
        elif kind is int:
            if node.bit_length() > MAX_RESULT_INT_BITS:  # type: ignore[attr-defined]
                return False
            budget -= len(str(node))
        elif kind is bool or node is None:
            budget -= 5
        else:
            return False
        if budget < 0:
            return False
    return True


def _identifier(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and value == value.strip()
        and value.isprintable()
        and is_utf8(value)
    )


def _context_valid(
    identity: object,
    policy: object,
    offered: object,
    step_id: object,
    deadline_seconds: object,
) -> bool:
    return (
        isinstance(identity, Identity)
        and callable(getattr(policy, "grant_for", None))
        and isinstance(offered, frozenset)
        and _identifier(step_id, MAX_STEP_ID_LENGTH)
        and type(deadline_seconds) in (int, float)
        and 0 < deadline_seconds <= MAX_DISPATCH_SECONDS  # type: ignore[operator]
        and math.isfinite(deadline_seconds)  # type: ignore[arg-type]
    )


def _snapshot(definition: ToolDefinition, arguments: object) -> BaseModel | None:
    """Fresh, strictly validated input from plain values, or ``None``."""
    schema = definition.input_schema
    if type(arguments) is not schema:
        return None
    assert isinstance(arguments, BaseModel)
    values = dict(vars(arguments))
    if set(values) != set(schema.model_fields) or arguments.__pydantic_extra__:
        return None
    # Length before encoding or serializing anything (tampered values).
    if not all(
        type(v) is str and len(v) <= MAX_INPUT_BYTES and is_utf8(v)
        for v in values.values()
    ):
        return None
    if len(_canonical(values).encode("utf-8")) > MAX_INPUT_BYTES:
        return None
    try:
        fresh = schema.model_validate(values, strict=True)
    except ValidationError:
        return None
    day = values.get("as_of_business_date")
    if day is not None:
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            return None
        if not MIN_AS_OF <= parsed <= MAX_AS_OF:
            return None
    return fresh


def _authorized(
    identity: Identity,
    grant: Grant | None,
    definition: ToolDefinition,
    arguments: BaseModel,
) -> frozenset[str] | None:
    """The trusted location scope for this call, or ``None`` if denied."""
    if grant is None or not isinstance(grant, Grant):
        return None
    resources = definition.resources(arguments)
    if not all(
        is_authorized(identity, grant, permission, resources)
        for permission in definition.permissions
    ):
        return None
    if definition.grant_scope:
        scope = grant.store_ids
        if len(scope) > MAX_SCOPE_LOCATIONS:
            return None  # rejected, never truncated
        return scope
    return frozenset(resources)


def _grant(policy: AuthorizationPolicy, identity: Identity) -> Grant | None:
    try:
        return policy.grant_for(identity.issuer, identity.subject)
    except Exception:  # noqa: BLE001 - fail closed; policy text never surfaces
        return None


async def dispatch_tool_call(
    registry: ToolRegistry,
    call: object,
    *,
    identity: Identity,
    policy: AuthorizationPolicy,
    backend: Any,
    offered: frozenset[str],
    step_id: str,
    deadline_seconds: float,
) -> ToolResult:
    """Run exactly one validated, authorized, read-only tool call."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    if not _context_valid(identity, policy, offered, step_id, deadline_seconds):
        raise ToolError(ToolErrorCode.INVALID_CONTEXT)

    definition: ToolDefinition | None = None
    dispatched = False

    def fail(code: ToolErrorCode) -> ToolError:
        evidence = ToolEvidence(
            step_id=step_id,
            tool=None if definition is None else definition.logical_name,
            version=None if definition is None else definition.version,
            status=code.value,
            dispatched=dispatched,
            duration_seconds=loop.time() - started,
            result_digest=None,
            source_versions=(),
        )
        return ToolError(code, evidence)

    if type(call) is not ToolCall or not _identifier(call.call_id, 64):
        raise fail(ToolErrorCode.INVALID_ARGUMENTS)
    if not _wire(call.name) or call.name not in offered:
        raise fail(ToolErrorCode.UNKNOWN_TOOL)
    definition = registry.resolve(call.name)
    if definition is None:
        raise fail(ToolErrorCode.UNKNOWN_TOOL)
    deadline = started + min(float(deadline_seconds), definition.timeout_seconds)

    arguments = _snapshot(definition, call.arguments)
    if arguments is None:
        raise fail(ToolErrorCode.INVALID_ARGUMENTS)
    scope = _authorized(identity, _grant(policy, identity), definition, arguments)
    if scope is None:
        raise fail(ToolErrorCode.DENIED)
    if loop.time() >= deadline:
        raise fail(ToolErrorCode.TIMEOUT)  # expired before dispatch

    budget = asyncio.timeout_at(deadline)
    failure: ToolErrorCode | None = None
    raw: object = None
    dispatched = True
    try:
        async with budget:
            raw = await definition.handler(backend, arguments, scope)
    except TimeoutError:
        failure = (
            ToolErrorCode.TIMEOUT
            if budget.expired()
            else ToolErrorCode.DEPENDENCY_FAILURE
        )
    except ToolDataNotFound:
        failure = ToolErrorCode.NOT_FOUND
    except Exception:  # noqa: BLE001 - normalized; backend text never surfaces
        failure = ToolErrorCode.DEPENDENCY_FAILURE
    if failure is not None:  # raised outside the handler: no __context__
        raise fail(failure)

    output: BaseModel | None = None
    sources: tuple[str, ...] | None = None
    digest = ""
    try:
        if (
            type(raw) is dict
            and _plain_result(raw)  # bounded preflight
            and len(_canonical(raw).encode("utf-8")) <= MAX_OUTPUT_BYTES  # raw size
        ):
            output = definition.output_schema.model_validate(raw, strict=True)
            encoded = _canonical(output.model_dump(mode="json")).encode("utf-8")
            if len(encoded) <= MAX_OUTPUT_BYTES:  # final validated size
                sources = definition.check_result(arguments, scope, output)
                digest = hashlib.sha256(encoded).hexdigest()
    except Exception:  # noqa: BLE001 - validation/check failure, normalized below
        sources = None
    if output is None or sources is None:  # raised outside the handler
        raise fail(ToolErrorCode.INVALID_RESULT)

    if _authorized(identity, _grant(policy, identity), definition, arguments) != scope:
        raise fail(ToolErrorCode.DENIED)  # grant changed: result withheld
    finished = loop.time()
    if finished >= deadline:
        raise fail(ToolErrorCode.TIMEOUT)  # late result: discarded
    evidence = ToolEvidence(
        step_id=step_id,
        tool=definition.logical_name,
        version=definition.version,
        status="succeeded",
        dispatched=True,
        duration_seconds=finished - started,
        result_digest=digest,
        source_versions=sources,
    )
    return ToolResult(definition.logical_name, definition.version, output, evidence)
