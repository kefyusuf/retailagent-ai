"""Static, allowlisted tool registry (M3-02).

Built once by trusted composition (``retailagent.tools.catalog``); there is no
runtime registration, discovery or dynamic import, and a model can neither
register nor modify a tool. Each logical name is registered exactly once with
one version (project choice for v1: no version selection, so no ambiguity).
Only D0 (scoped read) and D1 (side-effect-free analysis) tools can be
registered; D2, D3 and unknown risk classes are rejected at composition.

Offering a tool to a model is not authorization: ``offered`` lists tools whose
permissions are all effective (token scope and server grant), and the
dispatcher checks authorization again, with resources, on every call.
"""

import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel

from retailagent.models.contract import ModelError, OutputSpec, ToolSpec
from retailagent.security.authorization import (
    Grant,
    Permission,
    effective_permissions,
)
from retailagent.security.identity import Identity
from retailagent.tools.naming import ToolNameError, wire_name

MAX_TOOL_TIMEOUT_SECONDS = 10.0
MAX_DESCRIPTION_CHARS = 512


class RiskClass(StrEnum):
    D0 = "D0"  # scoped read
    D1 = "D1"  # analysis or draft without operational side effect
    D2 = "D2"  # business mutation; never registered in M3-02
    D3 = "D3"  # forbidden


REGISTRABLE = frozenset({RiskClass.D0, RiskClass.D1})


class RegistryError(ValueError):
    """A tool definition or registry composition is invalid."""


# handler(backend, validated input, trusted location scope) -> plain output
Handler = Callable[[Any, Any, frozenset[str]], Awaitable[dict[str, object]]]
# resources(validated input) -> location IDs that must be authorized
Resources = Callable[[Any], tuple[str, ...]]
# check(validated input, scope, validated output) -> source versions or None
ResultCheck = Callable[[Any, frozenset[str], Any], tuple[str, ...] | None]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    logical_name: str
    version: int
    description: str
    input_schema: type[BaseModel]
    output_schema: type[BaseModel]
    permissions: frozenset[Permission]
    risk_class: RiskClass
    timeout_seconds: float
    resources: Resources
    handler: Handler
    check_result: ResultCheck
    side_effect: bool = False
    retry: str = "none"
    idempotency: str = "read_only"
    # True: the call's location scope is the whole server grant (bounded),
    # e.g. donor candidates for a simulation; never taken from arguments.
    grant_scope: bool = False


@dataclass(frozen=True, slots=True)
class _Entry:
    definition: ToolDefinition
    wire: str
    spec: ToolSpec = field(repr=False)


def _entry(definition: object) -> _Entry:
    if not isinstance(definition, ToolDefinition):
        raise RegistryError("not a tool definition")
    d = definition
    try:
        wire = wire_name(d.logical_name)
        spec = ToolSpec(wire, d.description, d.input_schema)
        OutputSpec(wire, d.output_schema)  # output must fit the same subset
    except (ToolNameError, ModelError):
        raise RegistryError("tool name or schema is unsupported") from None
    if type(d.version) is not int or d.version < 1:
        raise RegistryError("version must be a positive int")
    if not isinstance(d.risk_class, RiskClass) or d.risk_class not in REGISTRABLE:
        raise RegistryError("only D0 and D1 tools can be registered")
    if d.side_effect is not False or d.retry != "none" or d.idempotency != "read_only":
        raise RegistryError("tools must be side-effect-free, read-only, no retry")
    if (
        not isinstance(d.permissions, frozenset)
        or not d.permissions
        or not all(isinstance(p, Permission) for p in d.permissions)
    ):
        raise RegistryError("permissions must be a non-empty set of Permission")
    timeout = d.timeout_seconds
    if (
        type(timeout) not in (int, float)
        or not 0 < timeout <= MAX_TOOL_TIMEOUT_SECONDS
        or not math.isfinite(timeout)
    ):
        raise RegistryError("timeout must be finite and in (0, 10] seconds")
    if not all(callable(f) for f in (d.resources, d.handler, d.check_result)):
        raise RegistryError("resources, handler and check must be callable")
    if len(d.description) > MAX_DESCRIPTION_CHARS:
        raise RegistryError("description is too long")
    return _Entry(d, wire, spec)


class ToolRegistry:
    """Immutable after construction. Lookup is by exact wire name only."""

    __slots__ = ("_by_wire", "_definitions")

    def __init__(self, definitions: tuple[ToolDefinition, ...]) -> None:
        if not isinstance(definitions, tuple) or not definitions:
            raise RegistryError("definitions must be a non-empty tuple")
        by_wire: dict[str, _Entry] = {}
        logical: set[str] = set()
        for definition in definitions:
            entry = _entry(definition)
            if entry.wire in by_wire or entry.definition.logical_name in logical:
                raise RegistryError("duplicate or colliding tool name")
            by_wire[entry.wire] = entry
            logical.add(entry.definition.logical_name)
        self._by_wire: Mapping[str, _Entry] = MappingProxyType(by_wire)
        self._definitions = tuple(e.definition for e in by_wire.values())

    def __setattr__(self, name: str, value: object) -> None:
        if hasattr(self, "_definitions"):
            raise AttributeError("the registry is immutable")
        object.__setattr__(self, name, value)

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return self._definitions

    def resolve(self, wire: object) -> ToolDefinition | None:
        entry = self._by_wire.get(wire) if isinstance(wire, str) else None
        return None if entry is None else entry.definition

    def offered(self, identity: Identity, grant: Grant | None) -> tuple[ToolSpec, ...]:
        """Tools whose permissions are all effective. Not an authorization."""
        effective = effective_permissions(identity, grant)
        if grant is None or not grant.store_ids:
            return ()
        return tuple(
            entry.spec
            for entry in self._by_wire.values()
            if entry.definition.permissions <= effective
        )
