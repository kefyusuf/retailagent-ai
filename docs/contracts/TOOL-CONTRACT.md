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

## Implemented in M3-02 (component level, read-only)
`retailagent.tools` holds the naming rule, the static registry, the versioned v1 schemas, the catalogue and the single-call dispatcher. `retailagent.infrastructure.db.read_tools` is the PostgreSQL read backend. There is no endpoint, agent loop, retry, fallback, persistence or mutation tool. The choices below are project proposals for owner approval, not external standards.

- Registry: the only composition is `build_registry()`. It is immutable, has no runtime registration or discovery, and registers each logical name exactly once at one version (v1).
  - Only D0 and D1 can be registered. D2, D3 and unknown classes are rejected at composition.
  - Every tool declares `side_effect=False`, `retry="none"` and `idempotency="read_only"`, a timeout of at most 10 s, permissions, and strict input and output schemas. Both schemas must pass the M3-01 `ToolSpec`/`OutputSpec` subset checks.
- Names: logical dotted names map to wire names by replacing `.` with `__`.
  - Each segment fully matches `[a-z][a-z0-9]*(?:_[a-z0-9]+)*`, and a name needs at least two segments.
  - The wire name is at most 64 characters. The mapping round-trips exactly.
  - Collisions and duplicate names are rejected. Lookup is by exact wire name only.
- Tools and permissions. Every listed permission is required, both delegated by the token scope and granted by the server-side policy:

  | Tool (v1) | Class | Permissions | Location scope |
  |---|---|---|---|
  | inventory.get_positions | D0 | inventory:read | the requested location |
  | sales.get_velocity | D0 | sales:read | the requested location; reads sales only, no inventory |
  | inventory.simulate_transfer | D1 | inventory:read, sales:read, inventory:simulate | receiver must be granted; donors are the whole granted store set, at most 32 locations (more is denied, never truncated) |

  - `inventory.get_positions` keeps its plural name but reads one exact location and SKU in v1.
  - `inventory.simulate_transfer` recomputes the M2 plan in a READ ONLY transaction. It persists no proposal, receipt or reservation.
  - Deferred: `knowledge.search_policy` to M4; `inventory.create_proposal` and `inventory.execute_transfer` to M7.
- Offering a tool is not authorization. Tools are offered only when all their permissions are effective, and every dispatch authorizes again.
- Dispatch of one model `ToolCall`:
  1. Check the trusted context.
  2. Resolve the exact offered wire name (`unknown_tool`).
  3. Snapshot the arguments. The call needs an exact input model type and exact field names, with plain UTF-8 `str` values of at most 16 KiB. These are validated again in strict mode into a fresh instance, and the date window must not overflow (`invalid_arguments`). `model_construct`, `model_copy(update=...)`, direct attribute mutation, subclasses and other models are rejected.
  4. Authorize before any read (`denied`; a policy exception also denies).
  5. Check the remaining time.
  6. Run the handler once under the deadline (`timeout`, `not_found`, `dependency_failure`).
  7. Validate the output in strict mode against the output schema (at most 64 KiB), then check scope and invariants (`invalid_result`).
  8. Fetch the grant again; the result is withheld if the authorized scope changed (`denied`).
  9. Check the deadline again.

  Cancellation propagates. No hard CPU deadline is claimed.
- Data and invariants:
  - Quantities and money are exact ints. Velocity is a reduced fraction. Instants are UTC `...Z` strings and dates `YYYY-MM-DD`.
  - A missing record is `not_found`, never zero. An incomplete sales window is `insufficient_history` with unknown totals; explicit zero sales are a complete window with total 0.
  - Results are checked for the requested IDs and date, granted locations only, the receiver never a donor, line and total arithmetic, and capacity/transferable bounds.
- PostgreSQL: each call uses one SERIALIZABLE READ ONLY transaction on its own connection, with bound parameters and exact predicates on already-authorized IDs, under the existing lock and statement timeouts.
  - Integration tests observe `transaction_read_only=on` and a refused write (SQLSTATE 25006) inside every tool's transaction. They also find every ERP table unchanged.
  - The connection uses the database owner credential. READ ONLY is a transaction property for this trusted code path, not a least-privilege role or row-level security.
- Evidence: `ToolEvidence` holds only these fields: the server-assigned step ID, the logical tool and version, the status, whether the backend was invoked, the duration, a SHA-256 digest of the validated output (`retailagent-canonical-json-v1`: sorted keys, compact, UTF-8; not RFC 8785) and the source versions.
  - It never holds arguments, the model's call ID, SQL or exception text.
  - It is returned, not persisted. There is no evidence store and no L0-L5 completion claim.
- Tool results are untrusted data for any later model step.

### Review 6197113063 corrections
- Tool names: the wire name is checked to be an exact, canonical string of at most 64 characters before any set or registry lookup. A non-string, unhashable, oversized or non-canonical name is `unknown_tool`, and no backend is called. Argument lengths are checked before anything is encoded or serialized.
- Results: before validation, handler output must be bounded plain JSON data:
  - an exact `dict` with str keys, `list`, valid-UTF-8 `str`, `int`, `bool` or `None`;
  - no floats, tuples, model instances or other objects;
  - depth at most 8 and at most 4096 nodes, so cyclic and deep data is rejected.

  Validation, serialization (`allow_nan=False`) and result-check failures are all `invalid_result`. The final validated canonical output is at most 64 KiB.
- Semantic checks:
  - Dates must be exact `YYYY-MM-DD` calendar dates; compact and week forms are rejected.
  - Instants must be real UTC times in the exact `...Z` form.
  - Velocity must be exactly the reduced fraction total/14 (zero is 0/1), and the total is at most 14 BIGINT rows.
  - A simulation must satisfy the M2 outcome rules:
    - `insufficient_history`: no risk values and no allocation;
    - `no_need`: zero risk and no lines;
    - otherwise remaining = initial - total, with 0 <= total <= initial;
    - `full_allocation` when remaining is 0 and total > 0, `partial_allocation` when 0 < total < initial, and `no_feasible_allocation` when total is 0.

    Lines must also satisfy `lead_days <= MAX_LEAD_DAYS` and come in canonical `(unit_cost_minor, donor_location_id)` order. These rules are checked, not recomputed.
- Unknown SKU (accepted for the MVP in review 6197392143): there is no SKU catalogue table. `sales.get_velocity` treats a SKU as known at a location when that location has at least one sales row for it on any date. The check is an exact, scoped existence query in the same READ ONLY transaction, with no inventory read. An unknown SKU is `not_found`; a known SKU with no rows in the window is `insufficient_history`. `not_found` means the SKU was not observed in that location's sales source; it does not mean the SKU is globally nonexistent or was absent from a catalogue as of the date.
- Source versions in evidence contain scoped business IDs. `log_fields()` is redacted, not anonymous, so access to such logs must be restricted to the same scope.
- PostgreSQL timeout evidence covers three things: the client task ends at the deadline, no task leaks, and the pool serves the next call. It does not show that the server stopped the cancelled statement immediately.

### Review 6197392143 corrections (result resource bound)
- The preflight walks the handler output iteratively and stops at the first violation:
  - A `dict` or `list` is rejected before any child is enqueued when its width exceeds the remaining node allowance (4096 nodes in total).
  - Every key and string value is charged against one aggregate budget of 64 KiB of UTF-8, with quotes, brackets and separators; its character length is checked against the remaining budget before it is encoded. The budget is a conservative accounting heuristic that can reject some near-limit payloads. The exact canonical JSON check determines the authoritative serialized size.
  - Integers are at most 128 bits, so no huge integer is converted to text. The largest valid catalogue value, a velocity total of 14 BIGINT rows (67 bits), stays inside the bound.
- After the preflight, the raw canonical JSON (stdlib `json`, `allow_nan=False`) must be at most 64 KiB before Pydantic validation runs. The final validated canonical output keeps its own 64 KiB limit.
- Limit: this boundary only bounds the work the dispatcher does on the output. Memory the handler allocates and synchronous CPU work inside the handler happen before the boundary and cannot be preempted by it or by the deadline.
