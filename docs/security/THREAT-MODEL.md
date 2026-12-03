# Threat model and decision policy
Status: Proposed

Assets: inventory state, policy documents, credentials, approvals, execution evidence, model budgets. Trust boundaries: browser/API, API/worker, worker/provider, retrieval/documents, ERP adapter, telemetry. Identity from verified server-side OIDC claims in candidate; local test identity must be explicitly isolated and never enabled in deployed mode.

D0 scoped read; D1 analysis/draft without operational side effect; D2 business mutation requires authorized human approval; D3 forbidden. Unknown class denies. Approver cannot be model; demo separation of requester and approver for D2. Check permissions at read, proposal, approval, execution and reconciliation. Bind approval to canonical hash, versions, scope, expiry and actor. Policy changes invalidate stale proposals.

| Threat | Control / test |
|---|---|
| Direct/indirect prompt injection | Treat retrieved text as data, typed allowlist, injection fixtures |
| Cross-region leakage | server-side filters; negative query and SSE tests |
| Excessive agency | deny-by-default risk gate, bounded graph, no unrestricted tools |
| Approval replay/tampering | digest, expiry, role checks, one logical action key |
| Duplicate/unknown side effect | transaction/idempotency, reconcile, crash matrix |
| Memory poisoning | source provenance, publication controls, no auto-promotion |
| Secret leakage | environment/secret store, redaction tests, no committed credentials |
| Budget abuse | preflight budget reservation, limits, rate limits |
| Supply-chain compromise | lockfile, dependency scan, pinned CI actions, review |
| Telemetry leakage | metadata by default, scoped access, redaction |

Use OWASP GenAI/Agentic guidance and NIST AI RMF as reference frameworks, not certification claims. Review official versions at implementation. Track residual risks, severity, owner, mitigation and evidence. Production release blocked on unresolved critical/high issues without an explicit documented risk decision; authorization bypass and duplicate-effect defects are non-waivable for MVP.
