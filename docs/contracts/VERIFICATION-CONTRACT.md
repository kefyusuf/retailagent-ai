# Verification and completion contract
Status: Proposed

A run is complete only when all applicable evidence gates pass: L0 execution observed; L1 schema/contract valid; L2 business invariant validated; L3 authorization and approval verified; L4 independent outcome observed; L5 original request and scope satisfied. Read-only runs require grounded result and no mutation; L4 for transfer requires querying simulated ERP by stable action key and matching receipt lines/digest/status. HTTP success or LLM assertion is insufficient. Transfer creation does not mean arrival at destination.

Evidence records: evidence_id, run_id, step_id, kind, source, observed_at, schema version, payload digest, redacted artifact reference and verification result. Retain immutable references to policy/source versions, approval and action payload. Audit events append-only at application level; no claim of cryptographic tamper-proof storage. Missing/invalid evidence blocks COMPLETED; unknown outcome goes to quarantine and reconciliation.

Development evidence: work item, base/head SHA, command, exit code, actual test counts, environment, artifact path, limitations and reviewer disposition. PASS/FAIL/NOT RUN/BLOCKED are explicit. All required gates must PASS at reviewed head; do not carry a stale PASS across relevant changes. No fabricated benchmark, CI or deployment evidence.
