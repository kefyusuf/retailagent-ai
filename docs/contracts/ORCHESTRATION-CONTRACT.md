# Orchestration contract
Status: Proposed

Run states: RECEIVED -> PLANNING -> EXECUTING -> VERIFYING -> AWAITING_APPROVAL -> EXECUTING_ACTION -> RECONCILING -> COMPLETED. Read-only may transition VERIFYING -> COMPLETED. Replan only before mutation and within budget; rejected/expired approvals cannot execute. Terminal: FAILED, REJECTED, CANCELLED, TIMED_OUT, BUDGET_EXHAUSTED; UNKNOWN_OUTCOME is nonterminal quarantined until reconciliation/operator resolution. Cancellation after dispatch requests reconciliation, not rollback.

State contains run_id, actor/scope reference, request hash, workflow version, state version, step count, remaining budget, references to evidence, proposal and approval IDs. No credentials, hidden reasoning or raw personal data. Persist checkpoint after safe boundaries; use optimistic concurrency and lease/fencing for dispatch. A checkpoint replay must not repeat side effects. Transactional outbox commits state and dispatch intent together; duplicate events deduplicated by stable IDs.

Supervisor classifies requests and chooses allowed tasks from a bounded plan. Inventory and supply workers use typed tools; knowledge retrieval is a service unless benchmark justifies agent. Agents return structured observations, citations, proposed action and explicit uncertainty, not authorization. Parallelize independent reads only. Use deterministic merge/verification; no free-form inter-agent loops.

Initial demo bounds (proposed): max 12 graph steps, 20 tool calls, 2 replans, 60 seconds active execution (human wait excluded), explicit per-run token/cost cap set by operator. A missing price/cap blocks paid calls unless a separate explicit token-only policy is approved. Timeout/cancellation enforced outside model. Persist reason codes and budget usage. Retry transient reads with jitter and bounded attempts; never blindly retry ambiguous mutation. Reconcile by action key first.

Approval wait is durable, expires after configured TTL (demo 30 minutes). Approval binds actor, role/scope, proposal digest, policy versions, inventory snapshot and expiry. Execute only after rechecking authorization, policy and versions. Any material change invalidates approval. Record state transitions and evidence atomically where possible.
