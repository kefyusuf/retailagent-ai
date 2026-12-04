# Roadmap
Status: Proposed. M1 closed (owner accepted; main CI run 47326386021 passed at 1f7427c). M2 in progress (M2-01, M2-02 and M2-03 merged; M2-03 remediation #22 accepted and merged via PR #23, main CI run 47355710141; M2-04 in review; M2 milestone awaiting owner acceptance and merged-main CI); M3 and later not started.

| ID | Deliverable | Depends | Estimate (h) | Exit gate |
|---|---|---|---:|---|
| M0 | Foundation review and scope approval | — | 12 | accepted scope, decisions queued |
| M1 | Python/FastAPI/DB/identity/CI bootstrap | M0 | 24 | fake-only reproducible tests |
| M2 | Retail domain, fixture and simulator | M1 | 24 | invariants and transactional receipt tests |
| M3 | Model port, tools, one real provider | M1,M2 | 24 | contract and authorization tests |
| M4 | Scoped versioned RAG | M1,M3 | 30 | labeled retrieval baseline |
| M5 | Single-agent read-only PoC (non-durable) | M2–M4 | 24 | PoC demo and bounded state |
| M6 | Framework/agent comparison and durable checkpointing | M5 | 32 | measured tradeoff; safe restart |
| M7 | Approval, memory, verification/reconciliation | M6 | 28 | mutation and crash gates |
| M8 | Security and evaluation suite | M7 | 32 | MVP AC-01..11 |
| M9 | Observability and reliability | M8 | 24 | traces and load/recovery report |
| M10 | Vue operations console | M8,M9 | 30 | browser acceptance |
| M11 | Candidate deployment/runbooks | M9,M10 | 24 | local smoke; cloud optional |
| M12 | Benchmark, demo, release documentation | M11 | 16 | owner release decision |

Total baseline estimate: 324 hours; with 20% contingency ~389 hours (about 13 weeks at 30 h/week). Estimates are planning assumptions, not commitments or elapsed work. PoC M0–M5: 138h; MVP M0–M8: 230h; candidate through M11: 308h. Portfolio v1.0 through M12: 324h. Security, verification and tests start in M1/M2; M7/M8 integrate and harden, not first introduce controls. No mutations exposed before M7 approval. Apply for target role after honest PoC evidence; do not wait for optional cloud. Every work item requires the standards gate in docs/engineering/WORK-ITEM-STANDARD-GATE.md. Implement standards controls at the first relevant item, not just at M8. Stop at each milestone gate and re-estimate based on evidence.
