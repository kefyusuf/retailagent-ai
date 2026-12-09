"""Transactional ingestion and authorized reads for versioned policy sources."""

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import date

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from retailagent.domain.policy_documents import (
    PolicyChunk,
    PolicyCitation,
    PolicyValidationError,
    PolicyVersion,
    prepare_source,
    validate_chunks,
    validate_locale,
)
from retailagent.infrastructure.db.erp_simulator import (
    LOCK_TIMEOUT,
    STATEMENT_TIMEOUT,
    read_only_transaction,
)
from retailagent.security.authorization import Grant, Permission, is_authorized
from retailagent.security.identity import Identity


class PolicyAccessDenied(PermissionError):
    """The caller has no effective policy read permission at this location."""


class PolicyVersionConflict(RuntimeError):
    """Multiple versions of the same document are effective in this scope."""


@asynccontextmanager
async def _write_transaction(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    # After acquiring the version lock, each validation query must see any
    # child writes committed by the previous holder of that lock.
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="READ COMMITTED")
        async with conn.begin():
            await conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            await conn.execute(
                text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            )
            yield conn


class PolicyStore:
    """The writer is for trusted ingestion; the reader requires a trusted grant."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_draft(
        self, metadata: PolicyVersion, source: bytes, location_ids: Collection[str]
    ) -> None:
        prepared = prepare_source(source)
        scope = sorted(set(location_ids))
        key = {"doc": metadata.document_id, "version": metadata.version}
        try:
            async with _write_transaction(self._engine) as conn:
                await conn.execute(
                    text(
                        "INSERT INTO policy_document (document_id, locale) VALUES (:doc, :locale)"
                        " ON CONFLICT (document_id) DO NOTHING"
                    ),
                    {"doc": metadata.document_id, "locale": metadata.locale},
                )
                locale = await conn.scalar(
                    text("SELECT locale FROM policy_document WHERE document_id = :doc"),
                    {"doc": metadata.document_id},
                )
                if locale != metadata.locale:
                    raise PolicyValidationError("policy document locale cannot change")

                await conn.execute(
                    text(
                        "INSERT INTO policy_document_version"
                        " (document_id, version, title, effective_from, effective_to, source_sha256)"
                        " VALUES (:doc, :version, :title, :valid_from, :valid_to, :checksum)"
                    ),
                    {
                        **key,
                        "title": metadata.title,
                        "valid_from": metadata.effective_from,
                        "valid_to": metadata.effective_to,
                        "checksum": prepared.sha256,
                    },
                )
                if scope:
                    await conn.execute(
                        text(
                            "INSERT INTO policy_version_scope (document_id, version, location_id)"
                            " VALUES (:doc, :version, :location)"
                        ),
                        [{**key, "location": location} for location in scope],
                    )
                if prepared.chunks:
                    await conn.execute(
                        text(
                            "INSERT INTO policy_chunk"
                            " (document_id, version, ordinal, start_offset, end_offset,"
                            " text, text_sha256)"
                            " VALUES (:doc, :version, :ordinal, :start, :end, :body, :checksum)"
                        ),
                        [
                            {
                                **key,
                                "ordinal": chunk.ordinal,
                                "start": chunk.start_offset,
                                "end": chunk.end_offset,
                                "body": chunk.text,
                                "checksum": chunk.sha256,
                            }
                            for chunk in prepared.chunks
                        ],
                    )
        except IntegrityError as exc:
            constraint = getattr(
                getattr(exc.orig, "diag", None), "constraint_name", None
            )
            if constraint == "policy_scope_known_location":
                raise PolicyValidationError("unknown policy scope location") from exc
            raise

    async def publish(self, document_id: str, version: int) -> None:
        key = {"doc": document_id, "version": version}
        async with _write_transaction(self._engine) as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT d.locale, v.title, v.effective_from, v.effective_to,"
                        " v.source_sha256, v.status"
                        " FROM policy_document_version AS v"
                        " JOIN policy_document AS d USING (document_id)"
                        " WHERE v.document_id = :doc AND v.version = :version FOR UPDATE OF v"
                    ),
                    key,
                )
            ).one_or_none()
            if row is None or row.status != "draft":
                raise PolicyValidationError("policy version is not a draft")

            PolicyVersion(
                document_id,
                row.locale,
                version,
                row.title,
                row.effective_from,
                row.effective_to,
            )
            has_scope = await conn.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM policy_version_scope"
                    " WHERE document_id = :doc AND version = :version)"
                ),
                key,
            )
            if not has_scope:
                raise PolicyValidationError(
                    "a policy requires at least one scope location"
                )
            chunks = await conn.execute(
                text(
                    "SELECT ordinal, start_offset, end_offset, text, text_sha256"
                    " FROM policy_chunk WHERE document_id = :doc AND version = :version"
                    " ORDER BY ordinal"
                ),
                key,
            )
            validate_chunks(
                [PolicyChunk(*chunk) for chunk in chunks], row.source_sha256
            )
            await conn.execute(
                text("SET LOCAL retailagent.policy_publish = 'validated'")
            )
            await conn.execute(
                text(
                    "UPDATE policy_document_version SET status = 'published',"
                    " published_at = statement_timestamp()"
                    " WHERE document_id = :doc AND version = :version"
                ),
                key,
            )

    async def current_policy_chunks(
        self,
        identity: Identity,
        grant: Grant | None,
        location_id: str,
        as_of: date,
        locale: str,
    ) -> tuple[PolicyCitation, ...]:
        if not is_authorized(identity, grant, Permission.POLICY_READ, [location_id]):
            raise PolicyAccessDenied("policy read denied")
        validate_locale(locale)
        async with read_only_transaction(self._engine) as conn:
            rows = await conn.execute(
                text(
                    """
                    WITH effective AS (
                        SELECT v.document_id, v.version,
                               count(*) OVER (PARTITION BY v.document_id) AS version_count
                        FROM policy_version_scope AS s
                        JOIN policy_document_version AS v USING (document_id, version)
                        JOIN policy_document AS d USING (document_id)
                        WHERE s.location_id = :location AND d.locale = :locale
                          AND v.status = 'published' AND v.effective_from <= :as_of
                          AND (v.effective_to IS NULL OR :as_of < v.effective_to)
                    )
                    SELECT e.document_id, e.version, e.version_count,
                           c.ordinal, c.start_offset, c.end_offset, c.text, c.text_sha256
                    FROM effective AS e
                    LEFT JOIN policy_chunk AS c
                        ON (c.document_id, c.version) = (e.document_id, e.version)
                       AND e.version_count = 1
                    ORDER BY e.document_id, c.ordinal
                    """
                ),
                {"location": location_id, "as_of": as_of, "locale": locale},
            )
            citations: list[PolicyCitation] = []
            for row in rows:
                if row.version_count > 1:
                    raise PolicyVersionConflict(
                        "multiple policy versions are effective"
                    )
                if row.ordinal is None:
                    raise PolicyValidationError("published policy has no chunks")
                citations.append(
                    PolicyCitation(
                        ordinal=row.ordinal,
                        start_offset=row.start_offset,
                        end_offset=row.end_offset,
                        text=row.text,
                        sha256=row.text_sha256,
                        document_id=row.document_id,
                        version=row.version,
                    )
                )
        return tuple(citations)
