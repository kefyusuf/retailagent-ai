# Knowledge and memory architecture
Status: Proposed

Ingestion: trusted upload -> parse/normalize -> version and classification -> chunk with source offsets -> embed -> index -> publish only after validation. Published content is immutable. Each version records effective/expiry dates, scope, locale, source checksum, access labels and publication status. Retrieval filters scope and effective version before ranking; combine full-text and vector retrieval (rank fusion), evaluate against lexical baseline. Cite document/version/chunk and source excerpt. If no authoritative policy or conflicting versions, abstain from execution and ask authorized policy owner. RAG is evidence, not authorization; enforce executable structured policies separately with version mapping.

Live stock uses typed operational reads, not embeddings. Treat documents and retrieved chunks as untrusted content (no instructions to agent). Evaluate English/Turkish queries separately. Avoid storing real personal data. Initial embedding dimension and model selected in experiment; index migration strategy required on model changes.

| Memory | Authority / storage |
|---|---|
| Working context | Graph state; ephemeral references |
| Conversation | Scoped PostgreSQL history; not authoritative |
| Operational state | Durable application state and checkpoints |
| Episodic history | Past runs/receipts; not permission |
| Semantic knowledge | Published scoped documents/pgvector |
| Procedural policy | Owner-approved versioned rules |
| Verification | Immutable evidence references |
| Learned guidance | Proposed only, isolated from policy |

No autonomous promotion of learned memory. Scope by actor/region, enforce retrieval ACL, provenance, TTL and deletion. Demo defaults: raw conversation 30 days, trace metadata 30 days, synthetic audit/evidence 90 days; owner must approve actual retention before external deployment. Never delete unresolved execution evidence automatically. No chain-of-thought storage.

## Implemented in M4-01

- Migration `0003_policy_documents` requires `public` to be the active schema and all `0002_erp_simulator` tables to be in `public`.
- Trusted ingestion in `PolicyStore` creates drafts and publishes them in a separate transaction after validating the version, location scope, contiguous offsets and SHA-256 checksums. Publication locks the document and its relevant version rows. Publishing a later version of the same document records the close of its open-ended predecessor in the append-only `policy_version_closure` table, in the same transaction; the predecessor's version row is never updated. The predecessor is effective through the day before the new version's `effective_from`, and the new version is effective from that boundary within its own window and scope. Publication rejects a start date at or before an earlier published version's start, at or after a later published version's start, and any other overlap, including identical windows, across the whole document.
- Published version rows, chunks and scopes are fully immutable in PostgreSQL. Closure rows can only be inserted by the trusted publication function and are never updated or deleted. A document ID has one fixed locale.
- `0003_policy_documents` is unreleased and was revised in place during review. A database that applied an earlier draft of this revision must be recreated; the supported path is a clean install. `PolicyStore` qualifies every policy table with `public`.
- Known limitation: the application and migrations connect with one owner role, so that role can still write the publication guard directly. Role separation (a migration owner and a least-privilege publisher and reader) is not planned (issue #35, owner decision O-06) and is required before any external deployment.
- Sources are strict UTF-8 normalized to LF and NFC with trailing spaces and tabs trimmed from each line. Chunks preserve paragraph separators and split long paragraphs at 1,024 Unicode code points. Citation offsets are zero-based, end-exclusive indices into the normalized text. Each citation includes the document ID, version, zero-based ordinal and chunk SHA-256.
- `current_policy_chunks` requires token delegation and a trusted grant for `policy:read` at the exact requested location before opening a read-only transaction. It filters by publication, location, locale and the half-open effective window. Overlapping effective versions for one document in the requested scope raise a conflict.
- The PostgreSQL tests ingest both synthetic transfer policy fixtures as version 1. They remain reference material for the structured ERP policy. Ranking and retrieval evaluation (M4-02) are not planned; see owner decision O-06.
