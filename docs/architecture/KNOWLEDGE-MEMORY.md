# Knowledge and memory architecture
Status: Proposed

Ingestion: trusted upload -> parse/normalize -> version and classification -> chunk with source offsets -> embed -> index -> publish only after validation. Document versions immutable; effective/expiry dates, scope, locale, source checksum, access labels and publication status recorded. Retrieval filters scope and effective version before ranking; combine full-text and vector retrieval (rank fusion), evaluate against lexical baseline. Cite document/version/chunk and source excerpt. If no authoritative policy or conflicting versions, abstain from execution and ask authorized policy owner. RAG is evidence, not authorization; enforce executable structured policies separately with version mapping.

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
