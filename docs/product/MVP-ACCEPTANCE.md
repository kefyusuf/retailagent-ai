# Acceptance and release gates
Status: Proposed

MVP covers FR-01 through FR-10 and NFR-01 through NFR-08. FR-11/12 are candidate enhancements. Each gate records reviewed commit, environment, commands, reports and explicit owner decision. All currently NOT RUN.

| ID | Acceptance scenario | Expected evidence |
|---|---|---|
| AC-01 | Scoped regional risk request with fixture | correct deterministic SKU risk, authorized reads |
| AC-02 | EN/TR policy retrieval | current version citations; no cross-scope results |
| AC-03 | Donor floor/capacity and cumulative constraints | feasible deterministic proposal, no over-allocation |
| AC-04 | Approval absent, rejected, expired, tampered or stale | no mutation; recorded reason |
| AC-05 | Approved exact payload | one receipt and inventory/in-transit conservation |
| AC-06 | Crash before/after commit, replay and duplicate request | safe recovery, exactly one logical effect |
| AC-07 | Ambiguous ERP response | quarantined until independent reconciliation |
| AC-08 | Injection, unknown tool, cross-region read/write | denied; no sensitive leak |
| AC-09 | Budget exhaustion, cancellation, provider outage | bounded safe terminal or quarantine state |
| AC-10 | Eval suite and deterministic gates | versioned reports; thresholds in evaluation strategy |
| AC-11 | Clean local reproduction | documented seed/start/test, no paid key needed for fake |
| AC-12 | Candidate operations console and deployment | approval timeline, redacted traces, runbook, smoke/load evidence |

MVP GO: AC-01..11 pass, no critical authorization/duplicate defects; owner approves measured evaluation results and residual risks. Candidate GO: MVP plus AC-12 and measured reliability/latency under declared environment. Cloud deployment only claimed after actual smoke/recovery evidence; otherwise local candidate. Any NOT RUN/BLOCKED on required gate means HOLD.
