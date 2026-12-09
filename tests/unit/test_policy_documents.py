from dataclasses import replace
from datetime import date
from hashlib import sha256

import pytest


def test_normalization_and_paragraph_chunks_are_deterministic() -> None:
    from retailagent.domain.policy_documents import prepare_source

    raw = "Cafe\u0301  \r\n\r\nİzmir\t\r".encode()
    expected = "Café\n\nİzmir\n"
    source = prepare_source(raw)
    assert source == prepare_source(expected.encode()) == prepare_source(raw)
    assert source.text == expected
    assert source.sha256 == sha256(expected.encode()).hexdigest()
    assert [
        (c.ordinal, c.start_offset, c.end_offset, c.text) for c in source.chunks
    ] == [
        (0, 0, 6, "Café\n\n"),
        (1, 6, 12, "İzmir\n"),
    ]
    assert "".join(c.text for c in source.chunks) == expected
    assert all(c.sha256 == sha256(c.text.encode()).hexdigest() for c in source.chunks)


def test_oversize_paragraph_is_bounded_and_preserved() -> None:
    from retailagent.domain.policy_documents import MAX_CHUNK_CHARS, prepare_source

    text = "ş" * (MAX_CHUNK_CHARS * 2 + 1) + "\n\n\n"
    source = prepare_source(text.encode())
    assert len(source.chunks) >= 3
    assert all(0 < len(c.text) <= MAX_CHUNK_CHARS for c in source.chunks)
    assert "".join(c.text for c in source.chunks) == text
    for chunk in source.chunks:
        assert text[chunk.start_offset : chunk.end_offset] == chunk.text


@pytest.mark.parametrize("raw", [b"\xff", b"a\x00b"])
def test_malformed_source_is_rejected(raw: bytes) -> None:
    from retailagent.domain.policy_documents import (
        PolicyValidationError,
        prepare_source,
    )

    with pytest.raises(PolicyValidationError):
        prepare_source(raw)


@pytest.mark.parametrize(
    "changes",
    [
        {"locale": "de"},
        {"version": 0},
        {"title": " \t"},
        {"effective_to": date(2026, 1, 1)},
    ],
)
def test_invalid_version_metadata_is_rejected(changes: dict[str, object]) -> None:
    from retailagent.domain.policy_documents import PolicyValidationError, PolicyVersion

    fields = {
        "document_id": "policy",
        "locale": "en",
        "version": 1,
        "title": "Policy",
        "effective_from": date(2026, 1, 1),
        "effective_to": None,
    }
    with pytest.raises(PolicyValidationError):
        PolicyVersion(**(fields | changes))


@pytest.mark.parametrize(
    "damage",
    ["empty", "ordinal", "start", "end", "chunk-hash", "source-hash", "missing-tail"],
)
def test_publication_requires_exact_coverage_and_both_hashes(damage: str) -> None:
    from retailagent.domain.policy_documents import (
        PolicyValidationError,
        prepare_source,
        validate_chunks,
    )

    source = prepare_source(b"First\n\nSecond\n")
    first, second = source.chunks
    chunks = {
        "empty": (),
        "ordinal": (replace(first, ordinal=3), second),
        "start": (first, replace(second, start_offset=8)),
        "end": (replace(first, end_offset=8), second),
        "chunk-hash": (replace(first, sha256="0" * 64), second),
        "missing-tail": (first,),
    }.get(damage, source.chunks)
    checksum = "0" * 64 if damage == "source-hash" else source.sha256
    with pytest.raises(PolicyValidationError):
        validate_chunks(chunks, checksum)
