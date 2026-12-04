"""Logical-to-wire tool names (M3-02).

Logical names are the dotted names of ``docs/contracts/TOOL-CONTRACT.md``,
for example ``inventory.get_positions``. Each of at least two segments fully
matches ``[a-z][a-z0-9]*(?:_[a-z0-9]+)*``: lowercase ASCII words of letters
and digits joined by single underscores, starting with a letter, with no
leading, trailing or double underscore. The wire name offered to a model
replaces each ``.`` with ``__`` (``inventory__get_positions``) and is at most
64 characters, so it also fits the M3-01 name grammar. Because a segment can
never contain ``__`` or start or end with ``_``, the mapping is a bijection:
``logical_name(wire_name(x)) == x``. No lowercasing, trimming or alias
fallback is applied. Collisions are rejected by the registry.
"""

import re

MAX_WIRE_LENGTH = 64
SEPARATOR = "__"
_SEGMENT = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")


class ToolNameError(ValueError):
    """A logical or wire tool name is outside the grammar."""


def _segments(segments: list[str]) -> None:
    if len(segments) < 2 or not all(_SEGMENT.fullmatch(s) for s in segments):
        raise ToolNameError("tool name is outside the grammar")


def wire_name(logical: object) -> str:
    if not isinstance(logical, str):
        raise ToolNameError("tool name must be a string")
    segments = logical.split(".")
    _segments(segments)
    wire = SEPARATOR.join(segments)
    if len(wire) > MAX_WIRE_LENGTH:
        raise ToolNameError("wire name is too long")
    return wire


def logical_name(wire: object) -> str:
    if not isinstance(wire, str) or len(wire) > MAX_WIRE_LENGTH:
        raise ToolNameError("wire name is outside the grammar")
    segments = wire.split(SEPARATOR)
    _segments(segments)
    logical = ".".join(segments)
    if wire_name(logical) != wire:  # e.g. "a___b" splits into "a", "_b"
        raise ToolNameError("wire name is outside the grammar")
    return logical
