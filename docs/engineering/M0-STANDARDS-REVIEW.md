# M0 standards and architecture review
Date: 2026-12-03 | Reviewed baseline: f3c83af204dc040686148df4b1a0e69bae38d764
Scope: documentation and selected official source comparison. Not implementation audit, certification, independent security assessment or exhaustive clause-by-clause compliance. Runtime tests NOT RUN. All ADRs remain Proposed.

## Disposition
HOLD for implementation pending owner review of this PR, MVP scope/architecture approval and M1-01 authorization. Core design is suitable for a production-oriented portfolio MVP: domain isolation, deterministic business invariants, constrained tools, human approvals, fake provider, versioned retrieval, durable state, evaluation and recovery. No evidence yet proves production behavior.

| Finding | Severity | Baseline gap | Proposed resolution and gate |
|---|---|---|---|
| F-01 | High | PRD requires authentication but threat model delays real token verification until candidate | M1-04 access-token verification and isolated fixtures; actual IdP before external deployment; AC-01/08 |
| F-02 | High | Multi-agent mandatory in FR-05 while ADR-0006 makes it evidence-dependent | make architecture choice conditional; M6 compares baseline; durable state mandatory |
| F-03 | High | M5 checkpoint wording conflicts with M6 persistence; replay can repeat side effects | M5 limited read-only PoC, M6 durable restart; M7 mutation safe boundary |
| F-04 | High | Concurrency checks not explicitly tied to atomic mutation/approval validation | transaction strategy and real PostgreSQL concurrent tests in M2-03/M7-02 |
| F-05 | Medium | API error, schema and SSE behavior underspecified | RFC 9457, supported OpenAPI, idempotency and stream authorization plan at M1-02/M5/M10 |
| F-06 | Medium | General style/CI guidance lacks per-item source/version/evidence gate | reference register + readiness/done gate in AGENTS and playbook |
| F-07 | Medium | FR/NFR acceptance links implicit; first live provider not explicit in MVP requirement | traceability, FR-09/AC-10 live approval and proof, clarify FR-12 |
| F-08 | Medium | Structured-output denominator and sample precision ambiguous | first-response metric, denominators/uncertainty, held-out evaluation |
| F-09 | Medium | Supply chain and security guidance insufficiently mapped | STD-06/07/13; select exact ASVS IDs at applicable item; release evidence not yet run |
| F-10 | Low | M1 commands could update lock; installed-package proof missing | locked commands, explicit build and isolated wheel import |
| F-11 | Medium | Digest and approval race semantics underdefined | define canonical bytes/version, golden vectors, transaction revalidation at M7 |

All findings above are addressed at planning level by the proposed diff or explicitly assigned to future implementation gates. Implementation status: NOT RUN. No ASVS level, SLSA level or legal conformity asserted.

## Remaining owner decisions
O-01 scope; O-02 architecture and time-boxed experiments; O-03 current public visibility/license; O-04 provider/budget/retention before external calls; O-05 M1-01 authorization. Do not mark M0 complete until owner acceptance. M1-01 only bootstraps Python package and checks; no FastAPI, database, agent or UI code.
