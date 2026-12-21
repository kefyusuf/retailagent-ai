# Owner decision log

O-01 to O-05 are the questions raised at M0, kept as originally written. O-06 records the current scope.

- O-01: approve MVP scope and stock-transfer-only flagship.
- O-02: approve baseline architecture for M1 and time-boxed experiments; ADRs stay Proposed until evidence.
- O-03: repository visibility and license (default suggestion: private until review, no license selected).
- O-04: live provider, budget, cloud spend and retention before external integration/deployment.
- O-05: accept M1-01 handoff to begin implementation.

## O-06: close feature development at M4-01
Status: Accepted by the owner, 2026-12-22.

- Decision: keep this repository as a completed backend component. M3-03, M4-02 and M5 to M12 are not planned here.
- Reason: the companion project [RetailOps](https://github.com/kefyusuf/retailops) already provides the end-to-end agent workflow, retrieval, approval, evaluation and web UI. Building them again here would mostly duplicate that work.
- Delivered: deterministic stockout risk and transfer planning, the atomic and idempotent ERP simulator, verified identity with scoped authorization, the provider-independent model contract with a scripted adapter, read-only tools, and versioned policy ingestion with scoped reads.
- Not delivered: MVP acceptance AC-01 to AC-11 was never run as a complete gate, so no MVP, production or model quality claim is made. ADRs stay Proposed.
- Closed as not planned: the live model adapter (issue #30, PR #31, unmerged) and database role separation (issue #35). Role separation is still required before any external deployment.
- Reopening the scope needs a new owner decision.
