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
    CREATE TABLE public.policy_document (
        document_id text PRIMARY KEY CHECK (char_length(document_id) BETWEEN 1 AND 64),
        locale text NOT NULL CHECK (locale IN ('en', 'tr'))
    )""",
    """
    CREATE TABLE public.policy_document_version (
        document_id text NOT NULL REFERENCES public.policy_document (document_id),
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
    CREATE TABLE public.policy_version_scope (
        document_id text NOT NULL,
        version bigint NOT NULL,
        location_id text NOT NULL,
        FOREIGN KEY (document_id, version)
            REFERENCES public.policy_document_version (document_id, version),
        CONSTRAINT policy_scope_known_location FOREIGN KEY (location_id)
            REFERENCES public.erp_location (location_id),
        PRIMARY KEY (document_id, version, location_id)
    )""",
    """
    CREATE INDEX policy_version_scope_by_location
        ON public.policy_version_scope (location_id, document_id, version)""",
    """
    CREATE TABLE public.policy_chunk (
        document_id text NOT NULL,
        version bigint NOT NULL,
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        start_offset bigint NOT NULL CHECK (start_offset >= 0),
        end_offset bigint NOT NULL CHECK (end_offset > start_offset),
        text text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 1024),
        text_sha256 text NOT NULL CHECK (text_sha256 ~ '^[0-9a-f]{64}$'),
        CHECK (end_offset - start_offset = char_length(text)),
        FOREIGN KEY (document_id, version)
            REFERENCES public.policy_document_version (document_id, version),
        PRIMARY KEY (document_id, version, ordinal)
    )""",
    """
    CREATE TABLE public.policy_publication_guard (
        document_id text NOT NULL,
        version bigint NOT NULL,
        PRIMARY KEY (document_id, version)
    )""",
    "REVOKE ALL ON TABLE public.policy_publication_guard FROM PUBLIC",
    """
    CREATE TABLE public.policy_version_closure (
        document_id text NOT NULL,
        version bigint NOT NULL,
        closed_from date NOT NULL
            CHECK (closed_from BETWEEN DATE '0001-01-02' AND DATE '9999-12-31'),
        FOREIGN KEY (document_id, version)
            REFERENCES public.policy_document_version (document_id, version),
        PRIMARY KEY (document_id, version)
    )""",
]

PUBLICATION = [
    r"""
    CREATE FUNCTION public.policy_publish_version(target_document text, target_version bigint)
    RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        draft public.policy_document_version%ROWTYPE;
        published record;
        version_to_close bigint;
        chunk_count bigint;
        contiguous boolean;
        valid_chunk_hashes boolean;
        source_text text;
        -- Match Python str.strip() for the existing nonblank checks.
        whitespace CONSTANT text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020'
            || U&'\0085\00A0\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
            || U&'\2028\2029\202F\205F\3000';
    BEGIN
        -- Validation needs a fresh snapshot after waiting for concurrent writes.
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'policy publication requires read committed isolation'
                USING ERRCODE = '22023';
        END IF;
        -- Serialize publishers before locking versions, without blocking FK key-share locks.
        PERFORM 1 FROM public.policy_document
        WHERE document_id = target_document
        FOR NO KEY UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'policy version is not a draft' USING ERRCODE = '22023';
        END IF;
        -- Draft child writes take this same version lock.
        SELECT * INTO draft FROM public.policy_document_version
        WHERE (document_id, version) = (target_document, target_version)
        FOR UPDATE;
        -- A retry after a lost commit response must not fail or touch closure records.
        IF FOUND AND draft.status = 'published' THEN
            RETURN;
        END IF;
        IF NOT FOUND OR draft.status <> 'draft' THEN
            RAISE EXCEPTION 'policy version is not a draft' USING ERRCODE = '22023';
        END IF;
        IF btrim(draft.document_id, whitespace) = '' OR btrim(draft.title, whitespace) = ''
            OR draft.effective_from NOT BETWEEN DATE '0001-01-01' AND DATE '9999-12-31'
            OR draft.effective_to NOT BETWEEN DATE '0001-01-01' AND DATE '9999-12-31'
        THEN
            RAISE EXCEPTION 'invalid policy version metadata' USING ERRCODE = '22023';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM public.policy_version_scope AS scope
            JOIN public.erp_location AS location USING (location_id)
            WHERE (scope.document_id, scope.version) = (target_document, target_version)
        ) THEN
            RAISE EXCEPTION 'a policy requires at least one scope location' USING ERRCODE = '22023';
        END IF;

        SELECT count(*),
               bool_and(ordinal = expected_ordinal AND start_offset = previous_end
                        AND end_offset - start_offset = char_length(text)),
               bool_and(text_sha256 = encode(sha256(convert_to(text, 'UTF8')), 'hex')),
               string_agg(text, '' ORDER BY ordinal)
        INTO chunk_count, contiguous, valid_chunk_hashes, source_text
        FROM (
            SELECT ordinal, start_offset, end_offset, text, text_sha256,
                   row_number() OVER ordered - 1 AS expected_ordinal,
                   lag(end_offset, 1, 0::bigint) OVER ordered AS previous_end
            FROM public.policy_chunk
            WHERE (document_id, version) = (target_document, target_version)
            WINDOW ordered AS (ORDER BY ordinal)
        ) AS chunks;
        IF chunk_count = 0 THEN
            RAISE EXCEPTION 'a policy requires at least one chunk' USING ERRCODE = '22023';
        END IF;
        IF NOT contiguous THEN
            RAISE EXCEPTION 'policy chunks must cover the source exactly' USING ERRCODE = '22023';
        END IF;
        IF NOT valid_chunk_hashes THEN
            RAISE EXCEPTION 'policy chunk checksum mismatch' USING ERRCODE = '22023';
        END IF;
        IF btrim(source_text, whitespace) = '' THEN
            RAISE EXCEPTION 'policy source is empty' USING ERRCODE = '22023';
        END IF;
        IF encode(sha256(convert_to(source_text, 'UTF8')), 'hex') <> draft.source_sha256 THEN
            RAISE EXCEPTION 'policy source checksum mismatch' USING ERRCODE = '22023';
        END IF;

        FOR published IN
            SELECT v.version, v.effective_from,
                   COALESCE(v.effective_to, c.closed_from) AS effective_end,
                   v.effective_to IS NULL AND c.closed_from IS NULL AS open_ended
            FROM public.policy_document_version AS v
            LEFT JOIN public.policy_version_closure AS c
                ON (c.document_id, c.version) = (v.document_id, v.version)
            WHERE v.document_id = target_document AND v.status = 'published'
            ORDER BY v.version
            FOR UPDATE OF v
        LOOP
            IF published.version < target_version
                AND draft.effective_from <= published.effective_from
            THEN
                RAISE EXCEPTION 'policy effective start must follow earlier versions'
                    USING ERRCODE = '22023';
            END IF;
            IF published.version > target_version
                AND draft.effective_from >= published.effective_from
            THEN
                RAISE EXCEPTION 'policy effective start must precede later versions'
                    USING ERRCODE = '22023';
            END IF;
            IF daterange(published.effective_from, published.effective_end)
                && daterange(draft.effective_from, draft.effective_to)
            THEN
                IF published.version < target_version AND published.open_ended
                    AND version_to_close IS NULL
                THEN
                    version_to_close := published.version;
                ELSE
                    RAISE EXCEPTION 'policy effective windows overlap' USING ERRCODE = '22023';
                END IF;
            END IF;
        END LOOP;

        -- This private marker exists only around the validated writes and never commits.
        INSERT INTO public.policy_publication_guard VALUES (target_document, target_version);
        IF version_to_close IS NOT NULL THEN
            INSERT INTO public.policy_version_closure
            VALUES (target_document, version_to_close, draft.effective_from);
        END IF;
        UPDATE public.policy_document_version SET status = 'published',
            published_at = statement_timestamp()
        WHERE (document_id, version) = (target_document, target_version);
        DELETE FROM public.policy_publication_guard
        WHERE (document_id, version) = (target_document, target_version);
    END;
    $$""",
    "REVOKE ALL ON FUNCTION public.policy_publish_version(text, bigint) FROM PUBLIC",
]

TRIGGERS = [
    """
    CREATE FUNCTION public.policy_guard_locale() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        RAISE EXCEPTION 'policy document locale is fixed' USING ERRCODE = '55000';
    END;
    $$""",
    """
    CREATE TRIGGER policy_document_fixed_locale BEFORE UPDATE OF locale ON public.policy_document
        FOR EACH ROW WHEN (OLD.locale IS DISTINCT FROM NEW.locale)
        EXECUTE FUNCTION public.policy_guard_locale()""",
    """
    CREATE FUNCTION public.policy_guard_version() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP <> 'INSERT' AND OLD.status = 'published' THEN
            RAISE EXCEPTION 'published policy version is immutable' USING ERRCODE = '55000';
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        IF NEW.status = 'published' AND (
            TG_OP = 'INSERT'
            OR NOT EXISTS (
                SELECT 1 FROM public.policy_publication_guard
                WHERE (document_id, version) = (NEW.document_id, NEW.version)
            )
        ) THEN
            RAISE EXCEPTION 'policy publication requires validation' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$""",
    "REVOKE ALL ON FUNCTION public.policy_guard_version() FROM PUBLIC",
    """
    CREATE TRIGGER policy_version_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON public.policy_document_version
        FOR EACH ROW EXECUTE FUNCTION public.policy_guard_version()""",
    """
    CREATE FUNCTION public.policy_guard_version_child() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        old_document text;
        old_version bigint;
        new_document text;
        new_version bigint;
        parent_key record;
        parent_status text;
    BEGIN
        IF TG_OP = 'INSERT' THEN
            old_document := NEW.document_id;
            old_version := NEW.version;
        ELSE
            old_document := OLD.document_id;
            old_version := OLD.version;
        END IF;
        IF TG_OP = 'DELETE' THEN
            new_document := OLD.document_id;
            new_version := OLD.version;
        ELSE
            new_document := NEW.document_id;
            new_version := NEW.version;
        END IF;

        -- Serialize draft child writes with the publication function's lock.
        -- A key-changing UPDATE must check both versions.
        FOR parent_key IN
            SELECT DISTINCT document_id, version
            FROM (VALUES (old_document, old_version), (new_document, new_version))
                AS parents (document_id, version)
            ORDER BY document_id, version
        LOOP
            SELECT status INTO parent_status FROM public.policy_document_version
            WHERE (document_id, version) = (parent_key.document_id, parent_key.version)
            FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'policy version is not visible for locking' USING ERRCODE = '55000';
            END IF;
            IF parent_status IS DISTINCT FROM 'draft' THEN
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
    CREATE TRIGGER policy_scope_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON public.policy_version_scope
        FOR EACH ROW EXECUTE FUNCTION public.policy_guard_version_child()""",
    """
    CREATE TRIGGER policy_chunk_immutable BEFORE INSERT OR UPDATE OR DELETE ON public.policy_chunk
        FOR EACH ROW EXECUTE FUNCTION public.policy_guard_version_child()""",
    """
    CREATE FUNCTION public.policy_guard_closure() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            RAISE EXCEPTION 'policy version closure is append-only' USING ERRCODE = '55000';
        END IF;
        -- Only the publication of a later version may close an earlier published version.
        IF NOT EXISTS (
            SELECT 1
            FROM public.policy_publication_guard AS guard
            JOIN public.policy_document_version AS later
                ON (later.document_id, later.version) = (guard.document_id, guard.version)
            JOIN public.policy_document_version AS closed
                ON (closed.document_id, closed.version) = (NEW.document_id, NEW.version)
            WHERE guard.document_id = NEW.document_id AND guard.version > NEW.version
                AND later.status = 'draft' AND later.effective_from = NEW.closed_from
                AND closed.status = 'published' AND closed.effective_to IS NULL
                AND closed.effective_from < NEW.closed_from
        ) THEN
            RAISE EXCEPTION 'policy version closure requires publication' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$""",
    "REVOKE ALL ON FUNCTION public.policy_guard_closure() FROM PUBLIC",
    """
    CREATE TRIGGER policy_closure_append_only
        BEFORE INSERT OR UPDATE OR DELETE ON public.policy_version_closure
        FOR EACH ROW EXECUTE FUNCTION public.policy_guard_closure()""",
    """
    CREATE FUNCTION public.policy_guard_truncate() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- A transaction snapshot can miss a publication committed before TRUNCATE.
        IF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
            RAISE EXCEPTION 'policy truncation requires a fresh snapshot' USING ERRCODE = '55000';
        END IF;
        IF EXISTS (SELECT 1 FROM public.policy_document_version WHERE status = 'published') THEN
            RAISE EXCEPTION 'published policy data cannot be truncated' USING ERRCODE = '55000';
        END IF;
        RETURN NULL;
    END;
    $$""",
]

POLICY_TABLES = (
    "policy_version_closure",
    "policy_chunk",
    "policy_version_scope",
    "policy_document_version",
    "policy_document",
)


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF pg_catalog.current_schema() IS DISTINCT FROM 'public' OR (
                SELECT count(*)
                FROM pg_catalog.pg_class AS relation
                JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'public' AND relation.relkind = 'r'
                    AND relation.relname IN (
                        'erp_location', 'erp_inventory', 'erp_daily_sales', 'erp_transfer_policy',
                        'erp_policy_region_pair', 'erp_current_policy', 'erp_route',
                        'erp_transfer_receipt', 'erp_transfer_receipt_line'
                    )
            ) <> 9 THEN
                RAISE EXCEPTION '0003_policy_documents requires the public schema to be active '
                    'and all 0002 ERP tables to be in public';
            END IF;
        END;
        $$"""
    )
    for statement in (*TABLES, *PUBLICATION, *TRIGGERS):
        op.execute(statement)
    for table in POLICY_TABLES:
        op.execute(
            f"CREATE TRIGGER policy_no_truncate BEFORE TRUNCATE ON public.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION public.policy_guard_truncate()"
        )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public.policy_publish_version(text, bigint)")
    for table in POLICY_TABLES:
        op.execute(f"DROP TABLE public.{table}")
    # Earlier, unreleased forms of this revision may lack these objects.
    op.execute("DROP TABLE IF EXISTS public.policy_publication_guard")
    op.execute("DROP FUNCTION IF EXISTS public.policy_guard_truncate()")
    for function in (
        "policy_guard_closure",
        "policy_guard_version_child",
        "policy_guard_version",
        "policy_guard_locale",
    ):
        op.execute(f"DROP FUNCTION public.{function}()")
