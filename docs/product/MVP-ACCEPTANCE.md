# Acceptance and release gates
Status: Proposed

MVP covers FR-01 through FR-10 and NFR-01 through NFR-08. FR-11/12 are candidate enhancements. Each gate records reviewed commit, environment, commands, reports and explicit owner decision. All currently NOT RUN.

| ID | Acceptance scenario | Expected evidence |
|---|---|---|
| AC-01 | Scoped regional risk request with fixture | correct deterministic SKU risk, valid access token, authorized reads; invalid and wrong-scope tokens denied |
| AC-02 | EN/TR policy retrieval | current version citations; no cross-scope results |
| AC-03 | Donor floor/capacity and cumulative constraints | feasible deterministic proposal, no over-allocation |
| AC-04 | Approval absent, rejected, expired, tampered or stale | no mutation; recorded reason |
| AC-05 | Approved exact payload | one receipt and inventory/in-transit conservation |
| AC-06 | Crash before/after commit, replay and duplicate request | safe recovery, exactly one logical effect |
| AC-07 | Ambiguous ERP response | quarantined until independent reconciliation |
| AC-08 | Injection, unknown tool, cross-region read/write | denied; no sensitive leak |
| AC-09 | Budget exhaustion, cancellation, provider outage | bounded safe terminal or quarantine state |
| AC-10 | Eval suite and deterministic gates | versioned reports; thresholds in evaluation strategy; one approved live adapter evaluated, no fake-only quality claim |
| AC-11 | Clean local reproduction | documented seed/start/test, no paid key needed for fake |
| AC-12 | Candidate operations console and deployment | approval timeline, redacted traces, runbook, smoke/load evidence |

Traceability: FR-01 -> AC-01/08; FR-02 -> AC-01; FR-03 -> AC-02/08; FR-04 -> AC-03; FR-05 -> AC-06/09; FR-06 -> AC-04; FR-07 -> AC-05/06/07; FR-08 -> AC-05/06/07/08/09; FR-09 -> AC-10/11; FR-10 -> AC-10; FR-11/12 -> AC-12 plus separate provider/cloud evidence when selected. NFR-01 -> AC-01/08; NFR-02 -> AC-05/06; NFR-03 -> AC-09; NFR-04 -> AC-05/09 (basic redacted correlation metadata; enhanced traces AC-12); NFR-05 -> AC-10/11; NFR-06 -> AC-06/07; NFR-07 -> AC-11 and work item checks; NFR-08 -> AC-08/10. Each link needs concrete test IDs at implementation, not merely a document reference.

MVP GO: AC-01..11 pass, no critical authorization/duplicate defects; owner approves measured evaluation results and residual risks. Candidate GO: MVP plus AC-12 and measured reliability/latency under declared environment. Cloud deployment only claimed after actual smoke/recovery evidence; otherwise local candidate. Any NOT RUN/BLOCKED on required gate means HOLD.
