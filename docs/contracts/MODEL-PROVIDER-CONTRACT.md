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
  - output or context above the declared limits: `UNSUPPORTED_CAPABILITY`
  - an external-transfer adapter without explicit approval: `DATA_TRANSFER_NOT_APPROVED`
- Schemas: tool arguments and structured output must be Pydantic v2 models with `strict=True` and `extra="forbid"`. The JSON Schema offered to a model is generated from the same model that validates the data.
  - Model JSON is parsed by the standard library. Duplicate keys, NaN and Infinity are rejected; the size limit is 16 KiB and the depth limit is 16.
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
- Errors: every failure is `ModelError(code, retryable, metadata)` with a fixed message, raised `from None`. Prompts, model output and provider error text are never included. `retryable` is advisory: it is true only for `timeout`, `provider_timeout`, `rate_limited` and `transient`.
- Deadline: `deadline_seconds` must be finite and in (0, 120], with the range checked before conversion. One `asyncio.timeout_at` covers the adapter call.
  - Expiry is `TIMEOUT`.
  - A `TimeoutError` raised by the adapter is `PROVIDER_TIMEOUT`.
  - A response that arrives after the deadline is discarded as `TIMEOUT`.
  - Caller cancellation propagates.
- Budget: a per-call reservation is checked against `token_budget` before dispatch; it is denied without invocation (`BUDGET_DENIED`). The reservation is a synthetic estimate (UTF-8 bytes / 4 plus fixed overheads, plus `max_output_tokens`); it is not a tokenizer.
  - Reported usage is validated as exact non-negative ints, with both fields set or both unknown.
  - Output above `max_output_tokens`, or a total above the budget, is `BUDGET_EXCEEDED`. The usage is still recorded, because a local cap cannot prevent spend a provider has already incurred.
  - Unknown usage stays `None` with `usage_reconciled=False`.
  - Cost is `zero_offline` for offline adapters and `unknown` otherwise. There is no price catalogue and no shared ledger.
- Deferred to M3-03 (owner gate): a live provider adapter, a real tokenizer, provider limits and the cost policy.
