"""Add immutable published policy versions and scoped source chunks.

Revision ID: 0003_policy_documents
Revises: 0002_erp_simulator
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_policy_documents"
down_revision: str | Sequence[str] | None = "0002_erp_simulator"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = [
    """
    CREATE TABLE policy_document (
        document_id text PRIMARY KEY CHECK (char_length(document_id) BETWEEN 1 AND 64),
        locale text NOT NULL CHECK (locale IN ('en', 'tr'))
    )""",
    """
    CREATE TABLE policy_document_version (
        document_id text NOT NULL REFERENCES policy_document (document_id),
        version bigint NOT NULL CHECK (version > 0),
        title text NOT NULL CHECK (btrim(title) <> ''),
        effective_from date NOT NULL,
        effective_to date CHECK (effective_to > effective_from),
        source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
        status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published')),
        published_at timestamptz,
        CHECK ((status = 'published') = (published_at IS NOT NULL)),
        PRIMARY KEY (document_id, version)
    )""",
    """
    CREATE TABLE policy_version_scope (
        document_id text NOT NULL,
        version bigint NOT NULL,
        location_id text NOT NULL,
        FOREIGN KEY (document_id, version)
            REFERENCES policy_document_version (document_id, version),
        CONSTRAINT policy_scope_known_location FOREIGN KEY (location_id)
            REFERENCES erp_location (location_id),
        PRIMARY KEY (document_id, version, location_id)
    )""",
    """
    CREATE INDEX policy_version_scope_by_location
        ON policy_version_scope (location_id, document_id, version)""",
    """
    CREATE TABLE policy_chunk (
        document_id text NOT NULL,
        version bigint NOT NULL,
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        start_offset bigint NOT NULL CHECK (start_offset >= 0),
        end_offset bigint NOT NULL CHECK (end_offset > start_offset),
        text text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 1024),
        text_sha256 text NOT NULL CHECK (text_sha256 ~ '^[0-9a-f]{64}$'),
        CHECK (end_offset - start_offset = char_length(text)),
        FOREIGN KEY (document_id, version)
            REFERENCES policy_document_version (document_id, version),
        PRIMARY KEY (document_id, version, ordinal)
    )""",
]

TRIGGERS = [
    """
    CREATE FUNCTION policy_guard_locale() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'policy document locale is fixed' USING ERRCODE = '55000';
    END;
    $$""",
    """
    CREATE TRIGGER policy_document_fixed_locale BEFORE UPDATE OF locale ON policy_document
        FOR EACH ROW WHEN (OLD.locale IS DISTINCT FROM NEW.locale)
        EXECUTE FUNCTION policy_guard_locale()""",
    """
    CREATE FUNCTION policy_guard_version() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF OLD.status = 'published' THEN
            RAISE EXCEPTION 'published policy version is immutable' USING ERRCODE = '55000';
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $$""",
    """
    CREATE TRIGGER policy_version_immutable BEFORE UPDATE OR DELETE ON policy_document_version
        FOR EACH ROW EXECUTE FUNCTION policy_guard_version()""",
    """
    CREATE FUNCTION policy_guard_version_child() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        old_document text;
        old_version bigint;
        new_document text;
        new_version bigint;
        parent_status text;
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            old_document := OLD.document_id;
            old_version := OLD.version;
        END IF;
        IF TG_OP <> 'DELETE' THEN
            new_document := NEW.document_id;
            new_version := NEW.version;
        END IF;

        -- Serialize draft child writes with the service's publication lock.
        -- A key-changing UPDATE must check both versions.
        FOR parent_status IN
            SELECT status FROM policy_document_version
            WHERE (document_id, version) IN ((old_document, old_version),
                                             (new_document, new_version))
            ORDER BY document_id, version
            FOR UPDATE
        LOOP
            IF parent_status = 'published' THEN
                RAISE EXCEPTION 'published policy version is immutable' USING ERRCODE = '55000';
            END IF;
        END LOOP;

        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $$""",
    """
    CREATE TRIGGER policy_scope_immutable BEFORE INSERT OR UPDATE OR DELETE ON policy_version_scope
        FOR EACH ROW EXECUTE FUNCTION policy_guard_version_child()""",
    """
    CREATE TRIGGER policy_chunk_immutable BEFORE INSERT OR UPDATE OR DELETE ON policy_chunk
        FOR EACH ROW EXECUTE FUNCTION policy_guard_version_child()""",
]


def upgrade() -> None:
    for statement in (*TABLES, *TRIGGERS):
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "policy_chunk",
        "policy_version_scope",
        "policy_document_version",
        "policy_document",
    ):
        op.execute(f"DROP TABLE {table}")
    for function in (
        "policy_guard_version_child",
        "policy_guard_version",
        "policy_guard_locale",
    ):
        op.execute(f"DROP FUNCTION {function}()")
