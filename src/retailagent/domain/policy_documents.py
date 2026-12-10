"""Canonical policy sources, immutable version metadata and citation offsets."""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

MAX_CHUNK_CHARS = 1024
MAX_BIGINT = 2**63 - 1
_PARAGRAPH_END = re.compile(r"\n{2,}|\Z")


class PolicyValidationError(ValueError):
    """A source or version is unsuitable for publication."""


@dataclass(frozen=True, slots=True)
class PolicyVersion:
    document_id: str
    locale: str
    version: int
    title: str
    effective_from: date
    effective_to: date | None = None

    def __post_init__(self) -> None:
        validate_locale(self.locale)
        if not self.document_id.strip() or len(self.document_id) > 64:
            raise PolicyValidationError("invalid policy document ID")
        if type(self.version) is not int or not 1 <= self.version <= MAX_BIGINT:
            raise PolicyValidationError("invalid policy version number")
        if not self.title.strip():
            raise PolicyValidationError("a policy title is required")
        if type(self.effective_from) is not date or (
            self.effective_to is not None
            and (
                type(self.effective_to) is not date
                or self.effective_to <= self.effective_from
            )
        ):
            raise PolicyValidationError("invalid policy effective window")


@dataclass(frozen=True, slots=True)
class PolicyChunk:
    ordinal: int
    start_offset: int
    end_offset: int
    text: str
    sha256: str


@dataclass(frozen=True, slots=True)
class PolicySource:
    text: str
    sha256: str
    chunks: tuple[PolicyChunk, ...]


@dataclass(frozen=True, slots=True)
class PolicyCitation(PolicyChunk):
    document_id: str
    version: int


def validate_locale(locale: str) -> None:
    if locale not in ("en", "tr"):
        raise PolicyValidationError("policy locale must be en or tr")


def prepare_source(raw: bytes) -> PolicySource:
    """Normalize UTF-8 and preserve paragraph delimiters in the preceding chunk."""
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PolicyValidationError("policy source must be UTF-8") from exc
    if "\x00" in decoded:
        raise PolicyValidationError("policy source contains a NUL character")

    lf = decoded.replace("\r\n", "\n").replace("\r", "\n")
    normalized = unicodedata.normalize(
        "NFC", "\n".join(line.rstrip(" \t") for line in lf.split("\n"))
    )
    chunks: list[PolicyChunk] = []
    if normalized.strip():
        paragraph_start = 0
        for boundary in _PARAGRAPH_END.finditer(normalized):
            paragraph_end = boundary.end()
            for start in range(paragraph_start, paragraph_end, MAX_CHUNK_CHARS):
                end = min(start + MAX_CHUNK_CHARS, paragraph_end)
                content = normalized[start:end]
                chunks.append(
                    PolicyChunk(
                        len(chunks),
                        start,
                        end,
                        content,
                        sha256(content.encode()).hexdigest(),
                    )
                )
            paragraph_start = paragraph_end
    return PolicySource(
        normalized, sha256(normalized.encode()).hexdigest(), tuple(chunks)
    )


def validate_chunks(chunks: Sequence[PolicyChunk], source_sha256: str) -> None:
    """Verify a draft against its independently recorded normalized-source digest."""
    if not chunks:
        raise PolicyValidationError("a policy requires at least one chunk")
    source = sha256()
    offset = 0
    has_content = False
    for ordinal, chunk in enumerate(chunks):
        size = len(chunk.text)
        if (
            chunk.ordinal != ordinal
            or chunk.start_offset != offset
            or not 0 < size <= MAX_CHUNK_CHARS
            or chunk.end_offset != offset + size
        ):
            raise PolicyValidationError("policy chunks must cover the source exactly")
        encoded = chunk.text.encode("utf-8")
        if sha256(encoded).hexdigest() != chunk.sha256:
            raise PolicyValidationError("policy chunk checksum mismatch")
        source.update(encoded)
        has_content = has_content or bool(chunk.text.strip())
        offset = chunk.end_offset
    if not has_content:
        raise PolicyValidationError("policy source is empty")
    if source.hexdigest() != source_sha256:
        raise PolicyValidationError("policy source checksum mismatch")
