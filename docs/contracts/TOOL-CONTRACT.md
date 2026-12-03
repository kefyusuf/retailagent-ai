# Tool execution contract
Status: Proposed

Each registered versioned tool declares name, input/output JSON schema, permissions, risk class, side-effect flag, timeout, retry policy, idempotency semantics and evidence requirements. Registry is allowlisted; the model cannot register or modify tools. Actor identity, scope and approval are server-injected, never trusted from model arguments. Strict schema validation rejects extra fields and excessive sizes.

| Tool | Class | Effect |
|---|---|---|
| inventory.get_positions | D0 | scoped read |
| sales.get_velocity | D0 | scoped read/calculation |
| knowledge.search_policy | D0 | scoped retrieval |
| inventory.simulate_transfer | D1 | pure proposal calculation |
| inventory.create_proposal | D1 | non-operational draft record |
| inventory.execute_transfer | D2 | simulated operational mutation |
| admin.delete_records | D3 | not registered |

Execution pipeline: validate schema -> authenticate/scope -> classify risk -> enforce budget -> policy and approval -> validate snapshot -> dispatch -> validate result -> persist audit/evidence -> reconcile mutation. D2 uses stable action key bound to canonical payload digest, not a model-generated random identifier. Reuse with different payload returns conflict; duplicate same payload returns prior result. Use durable unique constraint and transaction in simulator. For external adapters, require provider idempotency or reconciliation before retry; unknown outcome blocks further execution.

Return typed result with status, result reference, error code, retryability, observation time and evidence IDs. Do not return secrets, raw SQL, unfiltered records or unbounded content. Tool output is untrusted data, never instructions.
