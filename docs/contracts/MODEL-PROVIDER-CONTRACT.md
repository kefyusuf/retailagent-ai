# Model provider contract
Status: Proposed

Provider port accepts typed messages, tool schemas, structured output schema, model config, deadline and budget context. Returns structured content/tool requests, provider/model version, finish status, usage (nullable if unavailable), latency, request ID and normalized error. Streaming is optional and never a commit signal. Explicit capabilities: tool calling, schema adherence, streaming, context limit, embedding (separate port), data residency approval. Reject unsupported required capabilities.

Implement scripted deterministic fake first; one real provider after owner configuration. Additional providers only after shared contract tests. Route by capability, privacy, configured budget, quality and latency. Fallback only to approved providers meeting same policy; never weaken data boundary or schema. Reserve budget before dispatch, reconcile actual usage; unknown cost remains unknown. Log metadata, not raw prompts by default. Retry transient failures with bounds; do not duplicate mutating tool calls. Provider-specific SDK types remain inside adapters.

Benchmark same versioned dataset, prompts, tool schemas, seed where supported, and scoring rubric. Record model/version/date/configuration, failures, repetitions, cost source and latency distribution. Compare LangGraph against OpenAI Agents SDK on a small isolated workflow; neither framework is accepted before evidence and owner decision.

## Implemented in M3-01 (component level, offline only)
`retailagent.models`: `contract` (types, version 1), `gateway.call_model` (single-call checks) and `scripted.ScriptedModel` (deterministic fake, explicitly injected). The module has no live provider, SDK, network, API key, tool execution, streaming, retry, fallback or routing. The fake is not a default runtime path.

- Port: `ModelAdapter` Protocol with a `capabilities` property and `async generate(ModelRequest) -> RawModelResponse`. Adapters normalize transport into `RawModelResponse`, which stays untrusted. The gateway validates everything.
- Capabilities: text, tool calling and structured output, plus the context limit, the output limit and the external-data-transfer flag. Streaming is rejected in v1, and embeddings stay a separate future port. A request is refused before dispatch for:
  - an unsupported mode or a wrong model ID: `UNSUPPORTED_CAPABILITY`
  - output above the declared limit, or a reservation (input estimate plus `max_output_tokens`) above `max_context_tokens`: `UNSUPPORTED_CAPABILITY`. The context window covers input and output together.
  - an external-transfer adapter without explicit approval: `DATA_TRANSFER_NOT_APPROVED`
- Schemas: tool arguments and structured output must fit a closed v1 subset, checked when the `ToolSpec` or `OutputSpec` is built (`INVALID_REQUEST` otherwise).
  - Every model in the tree, nested ones included, sets `strict=True` and `extra="forbid"` itself. Pydantic does not propagate config to nested models, so a loose nested model would silently drop unknown fields.
  - Models have no custom validators, serializers or computed fields.
  - Supported field types:
    - `str`, `int`, `float`, `bool`
    - a `Literal` of str values only. Pydantic strict mode still turns `true` and `1.0` into a numeric literal such as `Literal[1]`, so numeric and bool literals are rejected.
    - a nested model of the same subset, at most 8 levels deep
    - `list[T]` of a supported `T`
    - `T | None`

    Constraint metadata such as `pattern` or `ge` is allowed.
  - Field metadata is an allowlist: numeric and length constraints, `pattern`, `strict=True` and `allow_inf_nan=False`.
  - Rejected:
    - `Any`, mappings, other unions, sets and tuples
    - `json_schema_extra` and `default_factory`
    - any default on a model whose config does not set `validate_default=True`. Pydantic does not validate defaults otherwise, so `q: int = Field(-1, ge=0)` would yield -1 on missing input. Validated defaults, including `None` for `T | None` and nested model defaults, are supported.
    - classes that define custom schema or validation hooks: `__get_pydantic_core_schema__`, `__get_pydantic_json_schema__`, `model_post_init`, `model_validate*` and `model_json_schema`
    - any generated schema in which some object level does not forbid additional properties
    - field-level overrides: `strict=False`, `BeforeValidator`, `PlainValidator`, `SkipValidation`, `WithJsonSchema`, and any other metadata not on the allowlist
  - The offered JSON Schema is generated once, from the same model that validates the data. It is closed (`additionalProperties: false`) at every object level and is at most 8 KiB as canonical JSON. A generation failure is a safe `INVALID_REQUEST`.
  - Model JSON is parsed by the standard library. The parser rejects:
    - invalid UTF-8
    - unpaired surrogates in strings or keys, raw or escaped
    - duplicate keys
    - NaN, Infinity and numbers that overflow to infinity (`1e999`)

    The size limit is 16 KiB and the depth limit is 16.
  - A validated value stays untrusted input for any downstream authorization.
- Names: `ToolSpec.name` and `OutputSpec.name` are wire names that fully match `[a-z][a-z0-9_]{0,63}`, so a trailing newline is rejected. A naming rule is proposed here but not implemented, and it needs owner approval:
  - The dotted names in [TOOL-CONTRACT.md](TOOL-CONTRACT.md) (`inventory.get_positions`) remain the logical names.
  - The wire name replaces each `.` with `__`, so `inventory.get_positions` becomes `inventory__get_positions`.
  - Each logical segment is lowercase ASCII words of letters and digits joined by single underscores. A segment starts with a letter and has no leading, trailing or double underscore, so the mapping is deterministic and reversible.
  - The wire name is at most 64 characters, and registration rejects any collision.

  This rule was accepted in principle by review 6196240266, and the owner keeps final acceptance. M3-02 implements it in `retailagent.tools.naming` and the static registry; see [TOOL-CONTRACT.md](TOOL-CONTRACT.md).
- Request text: every string must be valid UTF-8, and the request is at most 256 KiB as UTF-8. That covers every transmitted field: roles, content, tool-call IDs, tool names, descriptions and schemas, and the output name and schema.
  - The parsed value is then validated in Pydantic strict Python mode, so there is no int/bool/str coercion.
  - This is not a general JSON Schema 2020-12 validator, and no provider dialect is claimed.
- Results: `TextResult`, `StructuredResult` or `ToolCallsResult`. Allowed combinations:

  | Finish reason | Result |
  |---|---|
  | `stop` | text only, or structured JSON only when an output schema was requested |
  | `tool_calls` | 1 to 8 calls, each with a unique bounded ID and an offered tool name, and no text |
  | `refusal` | `REFUSED` |
  | `length` | `TRUNCATED` |
  | `error` | `PROVIDER_FAILURE` |

  Tool calls under any other finish reason are `INVALID_RESPONSE`.
- Errors: every failure is `ModelError(code, retryable, metadata)` with a fixed message. It is raised outside the exception handler, so the provider exception is neither chained nor kept as `__context__`. Prompts, model output and provider error text are never included. This redaction claim covers the public error projection (`str`, `repr`, `metadata`, `ResponseMetadata.log_fields()`); tracebacks and frame locals must not be serialized. `retryable` is advisory: it is true only for `timeout`, `provider_timeout`, `rate_limited` and `transient`.
- Deadline: `deadline_seconds` must be finite and in (0, 120], with the range checked before conversion. The whole-call deadline starts at gateway entry.
  - If it has expired before dispatch, the adapter is not called (`TIMEOUT`).
  - One `asyncio.timeout_at` for the same deadline covers the adapter call; expiry is `TIMEOUT`.
  - A `TimeoutError` raised by the adapter is `PROVIDER_TIMEOUT`.
  - The deadline is checked again after normalization and schema validation. A result or error produced late is discarded as `TIMEOUT`; no successful result is returned after the deadline.
  - Caller cancellation propagates.
  - asyncio cannot interrupt synchronous work. Blocking code delays detection until it returns. The gateway bounds its own work, but there is no hard CPU deadline.
- Budget: a per-call reservation is checked against `token_budget` before dispatch; it is denied without invocation (`BUDGET_DENIED`). The reservation is a synthetic heuristic: UTF-8 bytes / 4 of every transmitted field, plus fixed overheads, plus `max_output_tokens`. It is neither a tokenizer nor a proven upper bound for any provider.
  - Reported usage is validated as exact non-negative ints, with both fields set or both unknown.
  - Output above `max_output_tokens`, or a total above the budget or the context window, is `BUDGET_EXCEEDED`. The usage is still recorded, because a local cap cannot prevent spend a provider has already incurred.
  - Unknown usage stays `None` with `usage_reconciled=False`; it is never treated as zero.
- Metadata: a failure before dispatch carries no metadata. After dispatch, every error carries:
  - the reservation
  - the time elapsed since gateway entry
  - the cost status
  - usage: `None` and unreconciled unless valid usage was reported (for example on an overrun or a malformed result)

  `provider_request_id` and `returned_model` are untrusted provider values. They appear only on successful results, are hidden from `repr` and are excluded from `log_fields()`.
  - Cost is `zero_offline` for offline adapters and `unknown` otherwise. There is no price catalogue and no shared ledger.
- Deferred to M3-03 (owner gate): a live provider adapter, a real tokenizer, provider limits and the cost policy.

## M3-03 OpenAI Responses

The offline-verified integration uses the OpenAI Python SDK 3.64.0 and the
snapshot `gpt-5.4-mini-2026-03-17`. The API/application composition still uses
its existing paths. The independent `ModelAdapter` port remains available
for scripted generation. `CountedModelAdapter` extends the provider boundary
with a prepared count-and-generate operation for real providers that offer an
input count. Provider-specific SDK types, schemas and rates stay in the
adapter. Future adapters need their own scope, policy and contract evidence.

- The same prepared input, tool/schema definitions, model, nonparallel tool
  setting, reasoning effort and truncation policy go to both endpoints.
  Create adds the output cap, default service tier, and
  `store=false`, `background=false` and `stream=false`. API credentials
  are injected explicitly. Composition fixes the endpoint, ignores ambient
  proxies and disables redirects, automatic retries and SDK request logging.
  An explicit request-level egress approval is required before token counting.
- One provider count precedes at most one inference attempt. Both phases and
  local validation share a cooperative absolute deadline. The gateway checks
  counted input, total token budget and reserved cost before inference. It
  reconciles reported usage after inference and records separate attempt flags.
  Unknown usage or a tier mismatch cannot produce a successful result.
- The smoke policy allows at most 4,000 counted input tokens, 512 output
  tokens and 30 seconds per logical call. At standard published rates of
  USD 0.75 input and USD 4.50 output per million tokens, the conservative
  per-call estimate is at most 5,304 microdollars. Cached input is priced at
  the full input rate. Usage-derived estimates are distinct from actual bills.
- Text, strict structured output and one ordinary function request are
  supported. The gateway checks returned JSON against the local schema and
  validates the offered name and call ID. The adapter checks the provider
  output shape, exact model and standard tier. The provider-side dialect
  rejects optional omitted fields and defaults. String `const` uses an
  equivalent one-value `enum`. For the two catalogue patterns whose ASCII
  patterns already encode their full length bounds, the wire schema omits
  the redundant length keywords. The local validation remains in force.
- Tool-result messages require a paired assistant function-call history that
  the v1 contract lacks. The adapter rejects them before egress. Resolve the
  stateless history contract before the M5 agent loop. No tool is executed by
  the adapter or the smoke command.
- The HTTP response reader caps accepted identity-encoded provider bodies at
  256 KiB. Count/call phases, validated token usage, and safe local correlation
  IDs may be logged. Content, provider errors, credentials and remote IDs are
  outside the telemetry projection. Process-level debug logging for the
  SDK request logger is disabled when the adapter is constructed. The cap
  bounds application parsing, with no claim about transport allocations.
- Use synthetic data only. `store=false` is distinct from Zero Data Retention.
  Standard OpenAI abuse-monitoring retention may apply. Live model access,
  wire compatibility with the service and account-tier behavior still need
  an explicitly authorized smoke.

After explicit owner authorization for a live session, recheck the published
model/tier rates and use a dedicated project credential supplied through
`RETAILAGENT_OPENAI_SMOKE_API_KEY` in the process environment. The following
command initiates one serial session with up to three count and inference
attempts. It stops at the first error or fixture mismatch. It emits redacted
metadata and has no automatic reruns.

```shell
uv run --locked python -m retailagent.models.providers.openai_smoke --approve-synthetic-egress-and-standard-retention --budget-microusd 100000
```

Official references checked 2026-12-05:
[SDK 3.64.0](https://pypi.org/project/openai/3.64.0/),
[snapshot and standard pricing](https://developers.openai.com/api/docs/models/gpt-5.4-mini),
[Responses create and service tier](https://developers.openai.com/api/reference/resources/responses/methods/create),
[input token count](https://developers.openai.com/api/reference/python/resources/responses/subresources/input_tokens/methods/count),
[strict schema dialect](https://developers.openai.com/api/docs/guides/structured-outputs#supported-schemas),
[function calling](https://developers.openai.com/api/docs/guides/function-calling),
and [provider data controls](https://developers.openai.com/api/docs/guides/your-data).
