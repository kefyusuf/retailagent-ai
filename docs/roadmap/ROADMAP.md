# Roadmap
Status: Closed at M4-01 by owner decision O-06 (see [decision log](DECISION-LOG.md)). M1 closed (owner accepted; main CI run 47326386021 passed at 1f7427c). M2 closed (owner accepted; M2-01..M2-04 and remediation #22 merged; main CI run 47360071289 passed at a5e0b41, see [M2 domain review](../engineering/M2-DOMAIN-REVIEW.md)). M3 closed without a live provider: M3-01 accepted and merged (PR #27, reviewed head 5d15380, main CI run 47419981389 passed at 180fdaa, tree 52a7532: 919 unit, 76 PostgreSQL integration); M3-02 merged (PR #29); M3-03 not planned (PR #31 closed unmerged). M4 closed after M4-01 (PR #34, main CI run 48515271364 passed at 47b0f36: 1127 unit, 117 PostgreSQL integration); M4-02 not planned. M5 to M12 not planned. The table and estimates below are the original plan, kept as a record.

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
